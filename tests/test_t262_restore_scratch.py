"""T262: scripts/restore_scratch.sh, the scratch restore test of an encrypted backup.

The cloud pg_dump is major version 16 and the server is 18, so no real dump can be made here.
These tests restore a SYNTHETIC dump (a few hand-written tables and a stand-in get_tally()) that
was encrypted with a SYNTHETIC passphrase. They drive the script through a pseudo-terminal, the
only way it accepts a passphrase. The comparison SQL is separately proved against the real
schema and the real get_tally() on a closed, certified test election. The one test that needs a
real pg_dump -> gpg -> restore round trip skips with a NOT VERIFIED reason when the client and
server majors differ; the VM run is the proof of that path.

Every name, matric number and label below is a sentinel; no test output may contain one.
"""
import hashlib
import os
import pty
import re
import select
import signal
import subprocess
import time

import psycopg
import pytest

from helpers import OWNER_URL, force_open_election

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "restore_scratch.sh")
COMPARE_SQL = os.path.join(REPO_ROOT, "scripts", "restore_compare.sql")
SUPERUSER = os.environ.get("TEST_SUPERUSER", "postgres")
PASSPHRASE = "synthetic-pass-phrase-for-t262-tests"
SCRATCH = "voting_restore_scratch_t262"
SENTINELS = ("SENTINEL/MATRIC/0001", "SENTINEL VOTER NAME", "SENTINEL CANDIDATE LABEL",
             "SENTINEL POSITION TITLE")


def _url(role, database):
    return f"postgresql://{role}@localhost:5432/{database}?host=/tmp"


def _db_exists(name):
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        return conn.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,)).fetchone()[0] == 1


def _drop(name):
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(autouse=True)
def _no_leftover_scratch():
    _drop(SCRATCH)
    yield
    _drop(SCRATCH)
    _drop(SCRATCH + "_pre")


# --- synthetic backup ---------------------------------------------------------------------------

def _webp(tmp_path, label):
    """A stand-in picture file named by the SHA-256 of its bytes. Returns (path stored, digest)."""
    data = f"synthetic picture bytes {label}".encode()
    digest = hashlib.sha256(data).hexdigest()
    static = tmp_path / "static" / "candidates"
    static.mkdir(parents=True, exist_ok=True)
    (static / f"{digest}.webp").write_bytes(data)
    return f"candidates/{digest}.webp", digest


def _synthetic_sql(pictures, status="closed", snapshot_votes=(3, 1), live_votes=(3, 1), snapshot=True, snapshot_label="SENTINEL CANDIDATE LABEL"):
    """A tiny stand-in for a plain pg_dump: only what restore_compare.sql reads, with sentinel data."""
    def payload(votes, label="SENTINEL CANDIDATE LABEL"):
        if not votes:
            return '{"status": "ok", "positions": []}'
        choices = ",".join(
            f'{{"label": "{label} {i}", "votes": {v}}}' for i, v in enumerate(votes))
        return '{"status": "ok", "positions": [{"title": "SENTINEL POSITION TITLE", "choices": [%s]}]}' % choices
    pics = "".join(
        f"INSERT INTO choice VALUES ('SENTINEL CANDIDATE LABEL {i}', '{path}', '{digest}');\n"
        for i, (path, digest) in enumerate(pictures))
    snap = (f"INSERT INTO tally_snapshot VALUES ($j${payload(snapshot_votes, snapshot_label)}$j$::jsonb);\n" if snapshot else "")
    return f"""
SET client_min_messages = warning;
CREATE TABLE election (status text);
CREATE TABLE tally_snapshot (payload jsonb);
CREATE TABLE voter (matric_number text, name text, has_voted boolean);
CREATE TABLE selection (choice_label text);
CREATE TABLE choice (label text, image_path text, image_sha256 text);
CREATE FUNCTION get_tally() RETURNS jsonb LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
AS $f$ SELECT $j${payload(live_votes)}$j$::jsonb $f$;
REVOKE ALL ON FUNCTION get_tally() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_tally() TO admin_app;
INSERT INTO election VALUES ('{status}');
INSERT INTO voter VALUES ('SENTINEL/MATRIC/0001', 'SENTINEL VOTER NAME', true);
INSERT INTO selection VALUES ('SENTINEL CANDIDATE LABEL 0');
{pics}{snap}
"""


def _encrypt(tmp_path, sql, passphrase=PASSPHRASE, name="20260101T000000Z.sql.gpg"):
    out = tmp_path / name
    plain = tmp_path / "plain.sql"
    plain.write_text(sql)
    done = subprocess.run(
        ["bash", "-c",
         'gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-fd 3 --symmetric '
         '--cipher-algo AES256 --output "$1" "$2" 3< <(printf %s "$3")', "_", str(out), str(plain), passphrase],
        capture_output=True, env={"PATH": os.environ["PATH"], "GNUPGHOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    plain.unlink()
    return out


# --- driving the script through a pseudo-terminal -----------------------------------------------

def _env(tmp_path, **extra):
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmpdir),
        "RESTORE_SUPERUSER": SUPERUSER, "RESTORE_PGHOST": "/tmp", "RESTORE_PGPORT": "5432",
        "TERM": "dumb",
    }
    env.update(extra)
    return env


def _run_tty(tmp_path, args, passphrase=PASSPHRASE, env=None, on_output=None, timeout=60):
    """Run the script on a pty, typing `passphrase` when it asks. Returns (exit code, all terminal output)."""
    env = env or _env(tmp_path)
    pid, fd = pty.fork()
    if pid == 0:  # child: the script's controlling terminal is the pty
        os.execve("/bin/bash", ["bash", SCRIPT, *args], env)
    out = b""
    typed = False
    deadline = time.time() + timeout
    while True:
        if time.time() > deadline:
            os.killpg(pid, signal.SIGKILL)
            raise AssertionError("script did not finish: " + out.decode(errors="replace"))
        ready, _, _ = select.select([fd], [], [], 0.2)
        if on_output:
            on_output(pid, out)
        if ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            if not typed and b"not shown): " in out:
                typed = True
                if passphrase is not None:
                    os.write(fd, passphrase.encode() + b"\n")
    _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    return code, out.decode(errors="replace")


def _clean_after(tmp_path, output):
    assert PASSPHRASE not in output
    for sentinel in SENTINELS:
        assert sentinel not in output
    assert list((tmp_path / "tmp").iterdir()) == [], "temporary files were left behind"
    assert not _db_exists(SCRATCH), "scratch database was left behind"


def _args(backup, tmp_path, *extra):
    return ["--scratch-db", SCRATCH, "--static-dir", str(tmp_path / "static"), *extra, str(backup)]


# --- the happy path -----------------------------------------------------------------------------

def test_good_backup_passes_every_comparison_and_cleans_up(tmp_path):
    pics = [_webp(tmp_path, "a"), _webp(tmp_path, "b")]
    backup = _encrypt(tmp_path, _synthetic_sql(pics))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 0, out
    assert "decrypt: ok" in out and "restore: ok" in out
    assert "PASS  restored get_tally() equals the certified snapshot: 2 per-position counts, 4 votes, 0 differences" in out
    assert "PASS  pictures: 2 of 2 stored digests equal the SHA-256 of their files" in out
    assert "cleanup: scratch database dropped, temporary files removed" in out
    assert out.strip().endswith("RESULT: PASS")
    _clean_after(tmp_path, out)


def test_output_has_counts_and_words_only_no_names_or_paths(tmp_path):
    pics = [_webp(tmp_path, "a")]
    backup = _encrypt(tmp_path, _synthetic_sql(pics))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 0, out
    assert pics[0][1] not in out and "candidates/" not in out  # picture digests/paths are not printed either
    assert "restored rows: voters=1 voted=1 ballot_rows=1" in out
    _clean_after(tmp_path, out)


# --- comparisons must be able to fail -----------------------------------------------------------

def test_a_tally_that_differs_from_the_certified_snapshot_fails_with_exit_2(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([], snapshot_votes=(3, 1), live_votes=(3, 2)))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 2, out
    assert "FAIL  restored get_tally() differs from the certified snapshot" in out
    assert "differing counts 1" in out and "RESULT: FAIL" in out
    _clean_after(tmp_path, out)


def test_a_tally_with_a_different_candidate_label_also_fails(tmp_path):
    sql = _synthetic_sql([], snapshot_label="SENTINEL CANDIDATE LABEL X")
    code, out = _run_tty(tmp_path, _args(_encrypt(tmp_path, sql), tmp_path))
    assert code == 2 and "differing counts 4" in out, out
    _clean_after(tmp_path, out)


def test_an_empty_tally_fails_rather_than_passing_vacuously(tmp_path):
    sql = _synthetic_sql([], snapshot_votes=(), live_votes=())
    code, out = _run_tty(tmp_path, _args(_encrypt(tmp_path, sql), tmp_path))
    assert code == 2 and "no per-position counts" in out, out
    _clean_after(tmp_path, out)


def test_a_changed_picture_byte_fails(tmp_path):
    pics = [_webp(tmp_path, "a"), _webp(tmp_path, "b")]
    backup = _encrypt(tmp_path, _synthetic_sql(pics))
    victim = tmp_path / "static" / pics[0][0]
    victim.write_bytes(victim.read_bytes() + b"\x00")
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 2, out
    assert "FAIL  pictures: 1 of 2 verified; missing files 0, wrong bytes 1, malformed references 0" in out
    _clean_after(tmp_path, out)


def test_a_missing_picture_file_fails(tmp_path):
    pics = [_webp(tmp_path, "a"), _webp(tmp_path, "b")]
    backup = _encrypt(tmp_path, _synthetic_sql(pics))
    (tmp_path / "static" / pics[1][0]).unlink()
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 2 and "missing files 1, wrong bytes 0" in out, out
    _clean_after(tmp_path, out)


def test_a_picture_reference_outside_the_digest_pattern_fails(tmp_path):
    path, digest = _webp(tmp_path, "a")
    sql = _synthetic_sql([("../../etc/passwd", digest)])
    code, out = _run_tty(tmp_path, _args(_encrypt(tmp_path, sql), tmp_path))
    assert code == 2 and "malformed references 1" in out, out
    _clean_after(tmp_path, out)


def test_open_election_is_not_applicable_not_a_pass_for_the_tally(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([], status="open"))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 0, out
    assert "N/A   tally vs certified snapshot: election status is open" in out
    assert "RESULT: PASS (1 check(s) not applicable to this backup, see N/A above)" in out
    _clean_after(tmp_path, out)


def test_closed_but_uncertified_is_not_applicable(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([], snapshot=False))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path))
    assert code == 0 and "closed but not certified" in out, out
    _clean_after(tmp_path, out)


# --- failure paths clean up and leak nothing ----------------------------------------------------

def test_wrong_passphrase_fails_before_any_database_is_created(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path), passphrase="not-the-right-passphrase-at-all")
    assert code == 1 and "decryption failed" in out, out
    assert "not-the-right-passphrase-at-all" not in out
    _clean_after(tmp_path, out)


def test_empty_passphrase_is_refused(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    code, out = _run_tty(tmp_path, _args(backup, tmp_path), passphrase="")
    assert code == 1 and "no passphrase entered" in out, out
    _clean_after(tmp_path, out)


def test_a_dump_that_fails_to_restore_is_reported_without_quoting_it_and_cleans_up(tmp_path):
    sql = _synthetic_sql([]) + "INSERT INTO table_that_does_not_exist VALUES ('SENTINEL VOTER NAME');\n"
    code, out = _run_tty(tmp_path, _args(_encrypt(tmp_path, sql), tmp_path))
    assert code == 1 and "restore failed" in out, out
    assert "table_that_does_not_exist" not in out
    _clean_after(tmp_path, out)


def test_a_restore_missing_the_expected_tables_fails_and_cleans_up(tmp_path):
    code, out = _run_tty(tmp_path, _args(_encrypt(tmp_path, "CREATE TABLE unrelated (x int);\n"), tmp_path))
    assert code == 1 and "comparison queries could not run" in out, out
    _clean_after(tmp_path, out)


def test_interrupt_during_restore_still_drops_the_scratch_database_and_temp_files(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    marker = tmp_path / "second-gpg-call"
    counter = tmp_path / "gpg-calls"
    shim = tmp_path / "gpg_shim"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f"n=$(cat '{counter}' 2>/dev/null || echo 0); echo $((n+1)) > '{counter}'\n"
        f"if [[ $n -ge 1 ]]; then touch '{marker}'; sleep 30; exit 1; fi\n"
        "exec gpg \"$@\"\n")
    shim.chmod(0o700)
    killed = []

    def on_output(pid, _out):
        if marker.exists() and not killed:
            killed.append(True)
            assert _db_exists(SCRATCH), "scratch database should exist at the restore stage"
            os.killpg(pid, signal.SIGTERM)

    code, out = _run_tty(tmp_path, _args(backup, tmp_path), env=_env(tmp_path, GPG=str(shim)), on_output=on_output)
    assert killed, out
    assert code != 0
    _clean_after(tmp_path, out)


# --- refusals: nothing is created, nothing is asked ---------------------------------------------

@pytest.mark.parametrize("name", ["voting", "voting_test", "voting_dev", "voting_probe", "voting_prod",
                                  "voting_production", "postgres", "template0", "template1"])
def test_production_test_dev_and_probe_names_are_refused_before_the_passphrase_prompt(tmp_path, name):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    before = _db_exists(name)
    code, out = _run_tty(tmp_path, ["--scratch-db", name, str(backup)])
    assert code == 1 and "never a restore target" in out, out
    assert "not shown" not in out
    assert _db_exists(name) == before


@pytest.mark.parametrize("name", ["scratch", "voting_restore", "voting_restore_scratch-x", "voting_restore_scratch" + "a" * 25,
                                  'voting_restore_scratch"; DROP DATABASE voting_dev; --'])
def test_names_outside_the_allowed_pattern_are_refused(tmp_path, name):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    code, out = _run_tty(tmp_path, ["--scratch-db", name, str(backup)])
    assert code == 1 and "scratch database name must be" in out, out
    assert _db_exists("voting_dev")


def test_an_existing_database_is_never_overwritten_or_dropped(tmp_path):
    existing = SCRATCH + "_pre"
    _drop(existing)
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{existing}"')
    with psycopg.connect(_url(SUPERUSER, existing), autocommit=True) as conn:
        conn.execute("CREATE TABLE keep_me (x int)")
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    code, out = _run_tty(tmp_path, ["--scratch-db", existing, str(backup)])
    assert code == 1 and "already exists" in out, out
    with psycopg.connect(_url(SUPERUSER, existing), autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM keep_me").fetchone()[0] == 0  # table still there


def test_no_terminal_means_no_run(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    done = subprocess.run(["bash", SCRIPT, *_args(backup, tmp_path)], env=_env(tmp_path), input=PASSPHRASE + "\n",
                          capture_output=True, text=True, start_new_session=True)
    assert done.returncode == 1 and "needs a terminal" in done.stderr
    assert PASSPHRASE not in done.stdout + done.stderr
    assert not _db_exists(SCRATCH)


@pytest.mark.parametrize("args,message", [
    ([], "name the backup file"),
    (["--bogus", "x"], "unknown option"),
    (["a", "b"], "only one backup file"),
    (["--scratch-db"], "needs a name"),
])
def test_usage_errors(tmp_path, args, message):
    done = subprocess.run(["bash", SCRIPT, *args], env=_env(tmp_path), capture_output=True, text=True)
    assert done.returncode == 1 and message in done.stderr


def test_missing_and_empty_backup_files_are_refused(tmp_path):
    empty = tmp_path / "empty.sql.gpg"
    empty.write_bytes(b"")
    for target, message in ((tmp_path / "nope.sql.gpg", "missing"), (empty, "empty")):
        code, out = _run_tty(tmp_path, ["--scratch-db", SCRATCH, str(target)])
        assert code == 1 and message in out, out


# --- the passphrase stays out of arguments, environment, files and history ----------------------

def test_passphrase_is_not_in_gpg_arguments_environment_or_any_file(tmp_path):
    backup = _encrypt(tmp_path, _synthetic_sql([]))
    log = tmp_path / "gpg-seen"
    shim = tmp_path / "gpg_shim"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f"{{ printf 'ARG:%s\\n' \"$@\"; env; }} >> '{log}'\n"
        "exec gpg \"$@\"\n")
    shim.chmod(0o700)
    code, out = _run_tty(tmp_path, _args(backup, tmp_path), env=_env(tmp_path, GPG=str(shim)))
    assert code == 0, out
    seen = log.read_text()
    assert "--passphrase-fd" in seen and PASSPHRASE not in seen
    assert "ARG:3" in seen  # the descriptor number, never the value
    for path in tmp_path.rglob("*"):
        if path.is_file() and path != backup:
            assert PASSPHRASE.encode() not in path.read_bytes(), path
    assert not (tmp_path / ".bash_history").exists()
    _clean_after(tmp_path, out)


def test_script_text_has_no_passphrase_argument_environment_or_history_path():
    text = open(SCRIPT).read()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert subprocess.run(["bash", "-n", SCRIPT]).returncode == 0
    assert os.access(SCRIPT, os.X_OK)
    assert "--passphrase-fd 3" in code
    assert not re.search(r"--passphrase(?!-fd)", code)
    assert "BACKUP_PASSPHRASE" not in code
    assert not re.search(r"export\s+PASS\b", code)
    assert "set -x" not in code and "xtrace" not in code
    assert "read -r -s" in code and "</dev/tty" in code
    assert "history" not in code
    assert "trap cleanup EXIT" in code
    # The dump is streamed, never written out.
    assert "> *dump" not in code and "plain.sql" not in code


def test_the_help_text_is_the_script_header():
    done = subprocess.run(["bash", SCRIPT, "--help"], capture_output=True, text=True)
    assert done.returncode == 0 and "Usage:" in done.stdout and "passphrase" in done.stdout


# --- the comparison SQL against the REAL schema and the REAL get_tally() ------------------------

REAL = "voting_scratch_t262real"


def _real_certified_db():
    from app.db import close_db_pools
    close_db_pools()  # an earlier test's pool may still hold voting_dev, which blocks TEMPLATE copies
    _drop(REAL)
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {REAL} TEMPLATE voting_dev")
    with psycopg.connect(_url("schema_owner", REAL), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session, choice, position, voter;
                DELETE FROM election;
            """)
            with open(os.path.join(REPO_ROOT, "db/seed/test_election.sql")) as f:
                cur.execute(f.read())
            cur.execute("UPDATE election SET dispute_window_days = 3, results_audience = 'voters';")
            force_open_election(cur)
            for offset in (0, 1):
                cur.execute("""
                    INSERT INTO selection (election_id, position_id, choice_id)
                    SELECT p.election_id, p.id,
                           (SELECT c.id FROM choice c WHERE c.position_id = p.id
                            ORDER BY c.display_order OFFSET %s LIMIT 1)
                    FROM position p;
                """, (offset,))
            cur.execute("UPDATE voter SET has_voted = true WHERE matric_number IN ('RUN/2026/0002', 'RUN/2026/0005');")
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
    admin = os.urandom(32)
    with psycopg.connect(_url("admin_app", REAL), autocommit=True) as conn:
        conn.execute("SELECT admin_start_session(%s);", (admin,))
        conn.execute("SELECT admin_step_up(%s);", (admin,))
        assert conn.execute("SELECT certify_results(%s);", (admin,)).fetchone()[0]["status"] == "ok"


def _compare(db):
    from app.db import close_db_pools
    close_db_pools()
    done = subprocess.run(["psql", "-X", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-h", "/tmp", "-U", SUPERUSER,
                           "-d", db, "-f", COMPARE_SQL], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def test_compare_sql_agrees_with_the_real_get_tally_and_certified_snapshot():
    try:
        _real_certified_db()
        facts = _compare(REAL)
        assert facts["election_status"] == "closed" and facts["tally_status"] == "ok"
        assert facts["snapshot_rows"] == "1"
        assert int(facts["tally_counts"]) > 0 and facts["tally_counts"] == facts["snapshot_counts"]
        assert facts["tally_votes"] == facts["snapshot_votes"] and facts["tally_mismatches"] == "0"
    finally:
        _drop(REAL)


def test_compare_sql_detects_a_real_tally_that_no_longer_matches_its_snapshot():
    try:
        _real_certified_db()
        with psycopg.connect(_url("schema_owner", REAL), autocommit=True) as conn:
            conn.execute("""
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id, p.id, (SELECT c.id FROM choice c WHERE c.position_id = p.id
                                             ORDER BY c.display_order LIMIT 1)
                FROM position p ORDER BY p.display_order LIMIT 1;
            """)
        facts = _compare(REAL)
        assert facts["tally_mismatches"] != "0", facts
        assert facts["tally_votes"] != facts["snapshot_votes"]
    finally:
        _drop(REAL)


def test_compare_sql_prints_only_keys_and_counts():
    try:
        _real_certified_db()
        from app.db import close_db_pools
        close_db_pools()
        done = subprocess.run(["psql", "-X", "-q", "-t", "-A", "-h", "/tmp", "-U", SUPERUSER, "-d", REAL, "-f", COMPARE_SQL],
                              capture_output=True, text=True)
        for line in done.stdout.splitlines():
            assert re.fullmatch(r"[a-z_]+=[a-z0-9_]+", line), line
    finally:
        _drop(REAL)


# --- real pg_dump round trip: needs matching client and server majors ---------------------------

def _server_major():
    with psycopg.connect(OWNER_URL) as conn:
        return int(conn.execute("SHOW server_version_num;").fetchone()[0]) // 10000


def _client_major():
    out = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout
    match = re.search(r"PostgreSQL\)\s+(\d+)", out)
    return int(match.group(1)) if match else -1


@pytest.mark.skipif(_client_major() != _server_major(),
                    reason="NOT VERIFIED: pg_dump major version differs from the server's (cloud: 16 vs 18); "
                           "the real pg_dump -> gpg -> restore_scratch.sh round trip is proved on the VM")
def test_real_backup_script_dump_restores_and_passes_every_comparison(tmp_path):
    _real_certified_db()
    try:
        backups = tmp_path / "backups"
        (tmp_path / "backup.env").write_text(f"BACKUP_PASSPHRASE='{PASSPHRASE}'\n")
        (tmp_path / "migrate.env").write_text(f"MIGRATE_DATABASE_URL={_url('schema_owner', REAL)}\n")
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PGHOST": "/tmp",
               "BACKUP_ENV_FILE": str(tmp_path / "backup.env"), "BACKUP_DB_ENV_FILE": str(tmp_path / "migrate.env"),
               "BACKUP_DIR": str(backups)}
        done = subprocess.run(["bash", os.path.join(REPO_ROOT, "scripts", "backup.sh")], env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        dump = sorted(backups.glob("*.sql.gpg"))[0]
        (tmp_path / "static" / "candidates").mkdir(parents=True)
        code, out = _run_tty(tmp_path, _args(dump, tmp_path))
        assert code == 0, out
        assert "PASS  restored get_tally() equals the certified snapshot" in out
        _clean_after(tmp_path, out)
    finally:
        _drop(REAL)
