import pytest
import psycopg
from helpers import force_open_election, force_close_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


def reset_dev_db():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session, choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def test_retention_purge_expired_codes_24_hours():
    reset_dev_db()
    dummy_hmac = b"\x11" * 32
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            # Close at current time
            force_close_election(cur)
            cur.execute("SELECT id FROM election LIMIT 1;")
            election_id = cur.fetchone()[0]

            # Insert dummy code
            cur.execute("""
                INSERT INTO voting_code (voter_id, code_hmac, kind, state, issued_by)
                VALUES ((SELECT id FROM voter LIMIT 1), %s, 'email', 'active', 'sender');
            """, (dummy_hmac,))

            # 1. Closed less than 24 hours ago -> 0 deleted
            deleted = cur.execute("SELECT purge_expired_codes();").fetchone()[0]
            assert deleted == 0

    # Test with election closed 25 hours ago by setting closed_at on transition from open
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT clock_timestamp() - interval '25 hours';")
            past_time = cur.fetchone()[0]
            force_close_election(cur, closed_at=past_time)

            cur.execute("""
                INSERT INTO voting_code (voter_id, code_hmac, kind, state, issued_by)
                VALUES ((SELECT id FROM voter LIMIT 1), %s, 'email', 'active', 'sender');
            """, (dummy_hmac,))
            deleted = cur.execute("SELECT purge_expired_codes();").fetchone()[0]
            assert deleted >= 1
            assert cur.execute("SELECT count(*) FROM voting_code;").fetchone()[0] == 0


def test_purge_identifying_data_guards_and_execution():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Set dispute_window_days while still in draft!
            cur.execute("UPDATE election SET dispute_window_days = 7;")
            force_open_election(cur)
            cur.execute("SELECT clock_timestamp() - interval '10 days';")
            past_time = cur.fetchone()[0]
            force_close_election(cur, closed_at=past_time)
            cur.execute("SELECT id FROM election LIMIT 1;")
            election_id = cur.fetchone()[0]

            # 1. Refuse if snapshots incomplete
            res = cur.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
            assert res["status"] == "incomplete_snapshots"

            # 2. Insert certified snapshots
            valid_hash_t = "c" * 64
            valid_hash_r = "d" * 64

            # Inside an isolated transaction to test purge without permanently trapping test cleanup
            conn.autocommit = False
            cur.execute("""
                INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{"status": "ok", "registered": 50, "positions": []}'::jsonb, %s, 'chairman');
            """, (election_id, valid_hash_t))
            cur.execute("""
                INSERT INTO reconciliation_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{"status": "ok", "registered": 50}'::jsonb, %s, 'chairman');
            """, (election_id, valid_hash_r))

            # 3. Test dispute window elapsed (10 days elapsed >= 7 days dispute window) -> ok!
            res = cur.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
            assert res["status"] == "ok"
            assert res["voter_deleted"] == 50

            # Verify identifying rows are gone
            assert cur.execute("SELECT count(*) FROM voter;").fetchone()[0] == 0
            assert cur.execute("SELECT count(*) FROM selection;").fetchone()[0] == 0

            # Verify snapshots survive intact
            assert cur.execute("SELECT count(*) FROM tally_snapshot;").fetchone()[0] == 1
            assert cur.execute("SELECT count(*) FROM reconciliation_snapshot;").fetchone()[0] == 1

            # Rollback to avoid leaving snapshots blocking election deletes
            conn.rollback()

    # 4. Verify refusal when dispute window has NOT elapsed (e.g. 5 days elapsed < 7 days dispute window)
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET dispute_window_days = 7;")
            force_open_election(cur)
            cur.execute("SELECT clock_timestamp() - interval '5 days';")
            past_time = cur.fetchone()[0]
            force_close_election(cur, closed_at=past_time)
            cur.execute("SELECT id FROM election LIMIT 1;")
            election_id = cur.fetchone()[0]

            conn.autocommit = False
            cur.execute("""
                INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{"status": "ok", "registered": 50, "positions": []}'::jsonb, %s, 'chairman');
            """, (election_id, valid_hash_t))
            cur.execute("""
                INSERT INTO reconciliation_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{"status": "ok", "registered": 50}'::jsonb, %s, 'chairman');
            """, (election_id, valid_hash_r))

            res = cur.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
            assert res["status"] == "dispute_window_not_elapsed"
            conn.rollback()


def test_purge_identifying_data_refuses_non_owner():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM election LIMIT 1;")
            election_id = cur.fetchone()[0]

    # voter_app and admin_app have no EXECUTE on purge_identifying_data
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT purge_identifying_data(%s);", (election_id,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT purge_identifying_data(%s);", (election_id,))


# ---------------------------------------------------------------------------------------------
# T229: active dispute-window retention. The code/send portions of the earlier retention tests
# are dormant (the two tests above keep covering the dormant purge_expired_codes function and the
# existing purge); the tests below cover the active election: matric-only voters, result and
# voting sessions, audit data, the temporary addendum, selections and identifying dump files.
# ---------------------------------------------------------------------------------------------
import os
import stat
import subprocess
import textwrap

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RETENTION_SCRIPT = os.path.join(REPO_ROOT, "scripts", "retention.sh")
SUPERUSER = os.environ.get("TEST_SUPERUSER", "postgres")
SCRATCH = "voting_scratch_retention"

# Tables that hold or reference identifying voter data (everything except the election
# definition and the two permanent snapshot tables).
IDENTIFYING_TABLES = [
    "voter", "voter_session", "selection", "reconciliation_addendum", "admin_action",
    "admin_session", "security_event", "voting_code", "send_record", "send_batch",
]
PERMANENT_TABLES = ["tally_snapshot", "reconciliation_snapshot"]
SNAPSHOT_TALLY = "c" * 64
SNAPSHOT_RECON = "d" * 64


def _url(role, database):
    return f"postgresql://{role}@localhost:5432/{database}?host=/tmp"


def _count(cur, table):
    return cur.execute(f"SELECT count(*) FROM {table};").fetchone()[0]


def _populate_identifying_rows(cur, election_id):
    """Rows in every identifying table so a purge has something to remove."""
    cur.execute("""
        INSERT INTO selection (election_id, position_id, choice_id)
        SELECT p.election_id, p.id, (SELECT c.id FROM choice c WHERE c.position_id = p.id LIMIT 1)
        FROM position p;
    """)
    cur.execute("UPDATE voter SET has_voted = true WHERE id = (SELECT id FROM voter LIMIT 1);")
    cur.execute("""
        INSERT INTO voter_session (voter_id, token_hash, expires_at, mode)
        SELECT id, decode(repeat('ab', 32), 'hex'), clock_timestamp() + interval '1 hour', 'voting'
        FROM voter LIMIT 1;
    """)
    cur.execute("""
        INSERT INTO voter_session (voter_id, token_hash, expires_at, mode)
        SELECT id, decode(repeat('cd', 32), 'hex'), clock_timestamp() + interval '1 hour', 'results'
        FROM voter OFFSET 1 LIMIT 1;
    """)
    cur.execute("""
        INSERT INTO admin_action (actor, action, subject_id, details)
        SELECT 'chairman', 'add_voter', id, '{"matric": "x"}'::jsonb FROM voter LIMIT 1;
    """)
    cur.execute("INSERT INTO admin_session (token_hash) VALUES (decode(repeat('ef', 32), 'hex'));")
    cur.execute("""
        INSERT INTO security_event (event_type, voter_id)
        SELECT 'login_failed', id FROM voter LIMIT 1;
    """)
    cur.execute("""
        INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
        VALUES (%s, '{"additions": []}'::jsonb, repeat('0', 64));
    """, (election_id,))


def _certify_fake(cur, election_id):
    cur.execute("""
        INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
        VALUES (%s, '{"status": "ok", "registered": 50, "positions": []}'::jsonb, %s, 'chairman');
    """, (election_id, SNAPSHOT_TALLY))
    cur.execute("""
        INSERT INTO reconciliation_snapshot (election_id, payload, payload_hash, certified_by)
        VALUES (%s, '{"status": "ok", "registered": 50}'::jsonb, %s, 'chairman');
    """, (election_id, SNAPSHOT_RECON))


def _closed_election(cur, days_ago, window_days):
    cur.execute("UPDATE election SET dispute_window_days = %s;", (window_days,))
    force_open_election(cur)
    cur.execute("SELECT clock_timestamp() - %s * interval '1 day';", (days_ago,))
    force_close_election(cur, closed_at=cur.fetchone()[0])
    return cur.execute("SELECT id FROM election LIMIT 1;").fetchone()[0]


def test_purge_removes_every_identifying_table_and_keeps_permanent_snapshots():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Non-default window: 3 days, closed 4 days ago.
            election_id = _closed_election(cur, days_ago=4, window_days=3)
            conn.autocommit = False
            _populate_identifying_rows(cur, election_id)
            _certify_fake(cur, election_id)
            for table in ("voter", "voter_session", "selection", "reconciliation_addendum",
                          "admin_action", "admin_session", "security_event"):
                assert _count(cur, table) > 0, table
            before_positions = _count(cur, "position")
            before_choices = _count(cur, "choice")

            res = cur.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
            assert res["status"] == "ok"

            for table in IDENTIFYING_TABLES:
                assert _count(cur, table) == 0, table
            for table in PERMANENT_TABLES:
                assert _count(cur, table) == 1, table
            assert _count(cur, "position") == before_positions
            assert _count(cur, "choice") == before_choices
            row = cur.execute(
                "SELECT payload_hash FROM tally_snapshot;").fetchone()[0]
            assert row == SNAPSHOT_TALLY
            conn.rollback()


def test_t238_purge_removes_every_trace_of_voter_names():
    """T238: the purge deletes whole voter rows, so the name column goes with them; prove it by
    scanning every table for a seeded name and for the addendum copy before and after."""
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            election_id = _closed_election(cur, days_ago=4, window_days=3)
            conn.autocommit = False
            _populate_identifying_rows(cur, election_id)
            _certify_fake(cur, election_id)
            seeded_name = cur.execute("SELECT name FROM voter ORDER BY matric_number LIMIT 1;").fetchone()[0]
            assert seeded_name == "Synthetic Voter 0001"
            tables = [r[0] for r in cur.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1;").fetchall()]

            def holders():
                found = []
                for t in tables:
                    n = cur.execute(
                        f'SELECT count(*) FROM "{t}" x WHERE to_jsonb(x)::text LIKE %s;',
                        (f"%{seeded_name}%",)).fetchone()[0]
                    if n:
                        found.append(t)
                return found

            assert holders() == ["voter"]

            res = cur.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
            assert res["status"] == "ok"
            assert holders() == []
            assert _count(cur, "voter") == 0
            conn.rollback()


def test_purge_window_boundary_follows_the_configured_days_not_a_constant():
    for days_ago, window, expected in ((2, 3, "dispute_window_not_elapsed"), (4, 3, "ok"),
                                       (13, 14, "dispute_window_not_elapsed"), (15, 14, "ok")):
        reset_dev_db()
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                election_id = _closed_election(cur, days_ago=days_ago, window_days=window)
                conn.autocommit = False
                _certify_fake(cur, election_id)
                res = cur.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
                assert res["status"] == expected, (days_ago, window, res)
                conn.rollback()


def test_owner_cannot_delete_permanent_snapshots_even_during_the_purge_setting():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            election_id = _closed_election(cur, days_ago=4, window_days=3)
            conn.autocommit = False
            _certify_fake(cur, election_id)
            cur.execute("SET LOCAL voting.purge_identifying_data = 'active';")
            for table in PERMANENT_TABLES:
                with pytest.raises(psycopg.Error):
                    with conn.transaction():
                        cur.execute(f"DELETE FROM {table};")
                assert _count(cur, table) == 1
            conn.rollback()


# --- scripts/retention.sh against a throwaway database copy --------------------------------


@pytest.fixture
def scratch_db():
    assert SCRATCH not in ("voting", "voting_dev", "voting_probe")
    from app.db import close_db_pools
    close_db_pools()
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {SCRATCH} TEMPLATE voting_dev")
    try:
        with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session,
                             choice, position, voter;
                    DELETE FROM election;
                """)
                with open(os.path.join(REPO_ROOT, "db/seed/test_election.sql")) as f:
                    cur.execute(f.read())
        yield SCRATCH
    finally:
        with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")


def _scratch_counts(db, tables):
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t};").fetchone()[0] for t in tables}


def _prepare_closed(db, days_ago, window_days, certify=True):
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        with conn.cursor() as cur:
            election_id = _closed_election(cur, days_ago, window_days)
            _populate_identifying_rows(cur, election_id)
            if certify:
                _certify_fake(cur, election_id)


def _run_script(tmp_path, db, role="schema_owner", go_ahead=None, go_ahead_mode=0o600):
    backups = tmp_path / "backups"
    backups.mkdir(exist_ok=True)
    env_file = tmp_path / "retention.env"
    env_file.write_text(f"MIGRATE_DATABASE_URL={_url(role, db)}\n")
    go_file = tmp_path / "retention-go-ahead"
    if go_ahead:
        go_file.write_text("go\n")
        go_file.chmod(go_ahead_mode)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "RETENTION_ENV_FILE": str(env_file),
        "RETENTION_GO_AHEAD_FILE": str(go_file),
        "BACKUP_DIR": str(backups),
    }
    for k in ("PGUSER", "PGHOST"):
        env.pop(k, None)
    return subprocess.run(["bash", RETENTION_SCRIPT], env=env, capture_output=True, text=True), backups


def _dump(backups, name):
    path = backups / name
    path.write_bytes(b"encrypted")
    return path


def test_script_does_nothing_before_close(tmp_path, scratch_db):
    with psycopg.connect(_url("schema_owner", scratch_db), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET dispute_window_days = 3;")
            force_open_election(cur)
    backups = tmp_path / "backups"
    backups.mkdir()
    dump = _dump(backups, "pre.sql.gpg")
    before = _scratch_counts(scratch_db, IDENTIFYING_TABLES)
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=True)
    assert result.returncode == 0, result.stderr
    assert "not closed" in result.stderr
    assert dump.exists()
    assert _scratch_counts(scratch_db, IDENTIFYING_TABLES) == before


def test_script_does_nothing_inside_the_window_even_with_go_ahead(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=2, window_days=3)
    before = _scratch_counts(scratch_db, IDENTIFYING_TABLES)
    backups = tmp_path / "backups"
    backups.mkdir()
    dump = _dump(backups, "nightly.sql.gpg")
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=True)
    assert result.returncode == 0, result.stderr
    assert "has not elapsed" in result.stderr
    assert dump.exists()
    assert _scratch_counts(scratch_db, IDENTIFYING_TABLES) == before


def test_script_refuses_purge_without_go_ahead_but_deletes_expired_dumps(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=4, window_days=3)
    before = _scratch_counts(scratch_db, IDENTIFYING_TABLES)
    backups = tmp_path / "backups"
    backups.mkdir()
    keep = _dump(backups, "notes.txt")
    gone = [_dump(backups, "pre-election.sql.gpg"), _dump(backups, "late.sql.gpg"),
            _dump(backups, "partial.sql.gpg.tmp")]
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=False)
    assert result.returncode == 0, result.stderr
    assert "refused" in result.stderr and "go-ahead" in result.stderr
    assert _scratch_counts(scratch_db, IDENTIFYING_TABLES) == before
    assert all(not p.exists() for p in gone)
    assert keep.exists()


@pytest.mark.parametrize("mode", [0o666, 0o620])
def test_script_refuses_go_ahead_file_that_others_can_write(tmp_path, scratch_db, mode):
    _prepare_closed(scratch_db, days_ago=4, window_days=3)
    before = _scratch_counts(scratch_db, IDENTIFYING_TABLES)
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=True, go_ahead_mode=mode)
    assert result.returncode == 0, result.stderr
    assert "refused" in result.stderr
    assert _scratch_counts(scratch_db, IDENTIFYING_TABLES) == before


def test_script_purges_with_go_ahead_and_keeps_permanent_snapshots(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=4, window_days=3)
    backups = tmp_path / "backups"
    backups.mkdir()
    dump = _dump(backups, "nightly.sql.gpg")
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=True)
    assert result.returncode == 0, result.stderr
    assert "identifying data purged" in result.stderr
    assert not dump.exists()
    assert all(v == 0 for v in _scratch_counts(scratch_db, IDENTIFYING_TABLES).values())
    assert _scratch_counts(scratch_db, PERMANENT_TABLES) == {t: 1 for t in PERMANENT_TABLES}
    # Idempotent: a second run is a clean no-op.
    again, _ = _run_script(tmp_path, scratch_db, go_ahead=True)
    assert again.returncode == 0, again.stderr


def test_script_fails_loudly_when_snapshots_are_incomplete_after_the_window(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=4, window_days=3, certify=False)
    before = _scratch_counts(scratch_db, IDENTIFYING_TABLES)
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=True)
    assert result.returncode == 1
    assert "incomplete" in result.stderr
    assert _scratch_counts(scratch_db, IDENTIFYING_TABLES) == before


def test_script_refuses_a_non_owner_role(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=4, window_days=3)
    before = _scratch_counts(scratch_db, IDENTIFYING_TABLES)
    result, _ = _run_script(tmp_path, scratch_db, role="voter_app", go_ahead=True)
    assert result.returncode == 1
    assert "schema_owner" in result.stderr
    assert _scratch_counts(scratch_db, IDENTIFYING_TABLES) == before


def test_script_logs_no_voter_data_or_connection_string(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=4, window_days=3)
    result, _ = _run_script(tmp_path, scratch_db, go_ahead=True)
    text = result.stdout + result.stderr
    assert "RUN/2026" not in text and "postgresql://" not in text and "@localhost" not in text


def test_script_and_units_carry_no_fixed_window_constant_and_wire_the_timer():
    script = open(RETENTION_SCRIPT).read()
    assert "dispute_window_days" in script and "clock_timestamp()" in script
    assert "14" not in [t for t in script.replace("(", " ").split() if t.isdigit()]
    assert "interval '14" not in script and "14 days" not in script
    assert subprocess.run(["bash", "-n", RETENTION_SCRIPT]).returncode == 0
    assert os.access(RETENTION_SCRIPT, os.X_OK)
    unit_dir = os.path.join(REPO_ROOT, "deploy", "systemd")
    service = open(os.path.join(unit_dir, "voting-retention.service")).read()
    timer = open(os.path.join(unit_dir, "voting-retention.timer")).read()
    assert "ExecStart=/opt/voting/scripts/retention.sh" in service
    assert "Type=oneshot" in service and "User=root" in service
    assert "Unit=voting-retention.service" in timer and "OnCalendar=" in timer
    for text in (service, timer):
        assert "14" not in text
