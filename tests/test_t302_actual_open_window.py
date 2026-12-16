import hashlib
import math
import os
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from tests.helpers import force_close_election, force_open_election


OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
CLOSE_URL = "postgresql://close_role@localhost:5432/voting_dev?host=/tmp"
MIGRATION = Path("db/migrations/0057_actual_open_window.sql")
LEGACY_MANIFEST_SHA256 = "efc48c498a6da87f96adc47b2927b0d35487c1eb559c5910e528e44cb76b6367"


def reset_election():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SET voting.purge_identifying_data = 'active';")
        cur.execute(
            """
            DELETE FROM reconciliation_addendum;
            TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                     security_event, admin_action, admin_session,
                     choice, position, voter;
            DELETE FROM election;
            """
        )
        cur.execute(Path("db/seed/test_election.sql").read_text(encoding="utf-8"))


def ready_admin():
    token = os.urandom(32)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT admin_start_session(%s);", (token,))
        assert cur.fetchone()[0]["status"] == "ok"
        cur.execute("SELECT admin_step_up(%s);", (token,))
        assert cur.fetchone()[0] == "ok"
        cur.execute("SELECT admin_freeze_roster(%s);", (token,))
        assert cur.fetchone()[0]["status"] == "ok"
        cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
        assert cur.fetchone()[0]["status"] == "ok"
    return token


@pytest.mark.parametrize("opening_delay_minutes", [0, 30])
def test_manual_open_always_starts_the_full_window(opening_delay_minutes):
    reset_election()
    token = ready_admin()
    window = 120

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE election SET scheduled_opens_at = clock_timestamp() - make_interval(mins => %s), "
            "window_minutes = %s RETURNING scheduled_opens_at;",
            (opening_delay_minutes, window),
        )
        scheduled = cur.fetchone()[0]
        cur.execute("SELECT status FROM election;")
        assert cur.fetchone()[0] == "draft"

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT admin_open_election(%s);", (token,))
        opened = cur.fetchone()[0]
    assert opened["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT opens_at, closes_at, published_closes_at, window_minutes, "
            "published_window_minutes FROM election;"
        )
        actual, closes, published_closes, stored_window, published_window = cur.fetchone()
        cur.execute("SELECT details->>'timing_rule' FROM admin_action WHERE action = 'open';")
        timing_rule = cur.fetchone()[0]

    assert datetime.fromisoformat(opened["opens_at"]) == actual
    assert datetime.fromisoformat(opened["closes_at"]) == closes
    assert actual >= scheduled
    assert closes == actual + timedelta(minutes=window)
    assert published_closes == closes
    assert (stored_window, published_window) == (window, window)
    assert timing_rule == "actual_open"
    if opening_delay_minutes == 0:
        assert actual - scheduled < timedelta(seconds=5)
    else:
        assert actual - scheduled >= timedelta(minutes=30)
        assert closes != scheduled + timedelta(minutes=window)


def test_late_open_extension_uses_actual_open_and_changes_no_ballot_or_fingerprint():
    reset_election()
    token = ready_admin()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '30 minutes', "
            "window_minutes = 120 RETURNING scheduled_opens_at;"
        )
        scheduled = cur.fetchone()[0]
        cur.execute(
            "SELECT ballot_hash, internal_ballot_hash(id), "
            "(SELECT jsonb_agg(to_jsonb(p) ORDER BY p.display_order, p.id) FROM position p), "
            "(SELECT jsonb_agg(to_jsonb(c) ORDER BY c.position_id, c.display_order, c.id) FROM choice c), "
            "(SELECT count(*) FROM selection), "
            "(SELECT jsonb_agg(jsonb_build_array(version, sha256) ORDER BY version) FROM schema_migrations) "
            "FROM election;"
        )
        integrity_before = cur.fetchone()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT admin_open_election(%s);", (token,))
        opened = cur.fetchone()[0]
        assert opened["status"] == "ok"
        actual = datetime.fromisoformat(opened["opens_at"])
        new_close = actual + timedelta(minutes=150, seconds=1)
        cur.execute(
            "SELECT admin_extend_election(%s, %s, %s);",
            (token, new_close, "T302 extension arithmetic"),
        )
        extended = cur.fetchone()[0]

    expected_window = math.ceil((new_close - actual).total_seconds() / 60)
    scheduled_window = math.ceil((new_close - scheduled).total_seconds() / 60)
    assert extended["status"] == "ok"
    assert expected_window == 151
    assert scheduled_window != expected_window
    assert extended["window_minutes"] == expected_window

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT opens_at, closes_at, published_closes_at, window_minutes, published_window_minutes, "
            "ballot_hash, internal_ballot_hash(id), "
            "(SELECT jsonb_agg(to_jsonb(p) ORDER BY p.display_order, p.id) FROM position p), "
            "(SELECT jsonb_agg(to_jsonb(c) ORDER BY c.position_id, c.display_order, c.id) FROM choice c), "
            "(SELECT count(*) FROM selection), "
            "(SELECT jsonb_agg(jsonb_build_array(version, sha256) ORDER BY version) FROM schema_migrations) "
            "FROM election;"
        )
        actual_after, close_after, published_after, window_after, published_window_after, *integrity_after = cur.fetchone()
        cur.execute("SELECT details->>'timing_rule' FROM admin_action WHERE action = 'extend';")
        extension_timing_rule = cur.fetchone()[0]
    assert actual_after == actual
    assert close_after == published_after == new_close
    assert window_after == published_window_after == expected_window
    assert extension_timing_rule == "actual_open"
    assert tuple(integrity_after) == integrity_before
    assert opened["hashes"]["ballot_hash"] == integrity_before[0]


def test_0057_preserves_exact_function_security_contract():
    expected = {
        "trg_election_state_guard()": set(),
        "admin_set_schedule(bytea,timestamp with time zone,integer)": {"admin_app"},
        "admin_open_election(bytea)": {"admin_app"},
        "admin_extend_election(bytea,timestamp with time zone,text)": {"admin_app"},
        "public_election_info()": {"voter_app", "admin_app"},
        "admin_status(bytea)": {"admin_app"},
        "admin_get_settings(bytea)": {"admin_app"},
        "internal_compute_reconciliation(uuid)": set(),
    }
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        for signature, allowed in expected.items():
            cur.execute(
                "SELECT r.rolname, p.prosecdef, p.proconfig "
                "FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner "
                "WHERE p.oid = to_regprocedure(%s);",
                (signature,),
            )
            assert cur.fetchone() == (
                "schema_owner", True, ["search_path=pg_catalog, public, pg_temp"]
            )
            for role in ("public", "voter_app", "admin_app", "reporting", "close_role"):
                cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (role, signature))
                assert cur.fetchone()[0] is (role in allowed), (signature, role)


@pytest.mark.parametrize("status", ["open", "closed"])
def test_reapplying_0057_does_not_rewrite_existing_election_values(status):
    reset_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        force_open_election(cur, window_minutes=73, opened_minutes_ago=12)
        # Model a pre-0057 late-open row: its persisted close was based on the
        # scheduled opening, not actual opens_at. The forward migration must not
        # backfill even this distinguishable legacy value.
        cur.execute("SET voting.setting_write = 'extend';")
        cur.execute(
            "UPDATE election SET closes_at = scheduled_opens_at + make_interval(mins => window_minutes), "
            "published_closes_at = scheduled_opens_at + make_interval(mins => window_minutes);"
        )
        cur.execute(
            "SELECT closes_at = scheduled_opens_at + make_interval(mins => window_minutes), "
            "closes_at <> opens_at + make_interval(mins => window_minutes) FROM election;"
        )
        assert cur.fetchone() == (True, True)
        if status == "closed":
            force_close_election(cur)
        cur.execute("SELECT to_jsonb(election) FROM election;")
        before = cur.fetchone()[0]

    with psycopg.connect(OWNER_URL) as conn, conn.cursor() as cur:
        cur.execute(MIGRATION.read_text(encoding="utf-8"), prepare=False)
        cur.execute("SELECT to_jsonb(election) FROM election;")
        assert cur.fetchone()[0] == before
        conn.rollback()


def test_pre_0057_late_open_closes_after_cutover_without_a_discrepancy():
    reset_election()
    with psycopg.connect(OWNER_URL) as conn, conn.cursor() as cur:
        cur.execute("SELECT applied_at FROM schema_migrations WHERE version = %s;", (MIGRATION.name,))
        cutover = cur.fetchone()[0]
        assert cutover is not None

        # Historical fixture: Open happened 30 minutes after its schedule, when
        # the stored close was still schedule + window. The trigger is disabled
        # only while constructing that pre-migration row shape.
        cur.execute("ALTER TABLE election DISABLE TRIGGER trg_election_state;")
        cur.execute(
            """
            WITH timing AS (
                SELECT %s::timestamptz - interval '3 hours' AS scheduled_opens_at
            )
            UPDATE election e
            SET status = 'open',
                scheduled_opens_at = t.scheduled_opens_at,
                opens_at = t.scheduled_opens_at + interval '30 minutes',
                window_minutes = 120,
                closes_at = t.scheduled_opens_at + interval '120 minutes',
                published_at = t.scheduled_opens_at + interval '30 minutes',
                published_closes_at = t.scheduled_opens_at + interval '120 minutes',
                published_window_minutes = 120,
                roster_frozen = true,
                frozen_at = t.scheduled_opens_at - interval '1 minute',
                initial_voter_count = (SELECT count(*) FROM voter),
                voter_count = (SELECT count(*) FROM voter),
                roster_hash = internal_roster_hash(),
                ballot_frozen = true,
                frozen_ballot_at = t.scheduled_opens_at + interval '29 minutes',
                ballot_hash = internal_ballot_hash(e.id)
            FROM timing t;
            """,
            (cutover,),
        )
        cur.execute(
            """
            INSERT INTO admin_action (actor, action, details, created_at)
            SELECT 'chairman', 'open', jsonb_build_object(
                       'opens_at', opens_at,
                       'closes_at', closes_at,
                       'window_minutes', window_minutes
                   ), opens_at
            FROM election;
            """
        )
        cur.execute("ALTER TABLE election ENABLE TRIGGER trg_election_state;")
        conn.commit()

    with psycopg.connect(CLOSE_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT close_election('scheduler');")
        assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT to_jsonb(e),
                   opens_at - scheduled_opens_at,
                   closes_at = scheduled_opens_at + make_interval(mins => window_minutes),
                   closes_at = opens_at + make_interval(mins => window_minutes),
                   closed_at >= %s
            FROM election e;
            """,
            (cutover,),
        )
        before, opened_late_by, old_rule, new_rule, closed_after_cutover = cur.fetchone()
        assert opened_late_by == timedelta(minutes=30)
        assert (old_rule, new_rule, closed_after_cutover) == (True, False, True)

        cur.execute("SELECT internal_compute_reconciliation(id) FROM election;")
        reconciliation = cur.fetchone()[0]
        assert reconciliation["published_window_equals_close"] is True
        assert reconciliation["discrepancy_count"] == 0
        assert reconciliation["discrepancies"] == []
        cur.execute("SELECT details ? 'timing_rule' FROM admin_action WHERE action = 'open';")
        assert cur.fetchone()[0] is False

        cur.execute("SELECT to_jsonb(election) FROM election;")
        assert cur.fetchone()[0] == before

        # Once the new extension path has committed, the same scheduled-based
        # relation is no longer accepted for this legacy opening.
        cur.execute(
            """
            INSERT INTO admin_action (actor, action, details)
            VALUES ('chairman', 'extend', '{"timing_rule":"actual_open"}'::jsonb);
            """
        )
        cur.execute("SELECT internal_compute_reconciliation(id) FROM election;")
        after_new_extension = cur.fetchone()[0]
        assert after_new_extension["published_window_equals_close"] is False
        assert after_new_extension["discrepancies"] == ["published_window_equals_close"]


@pytest.mark.parametrize("wrong_value", ["window", "scheduled_closing_time"])
def test_post_0057_open_reports_a_wrong_window_or_scheduled_closing_time(wrong_value):
    reset_election()
    token = ready_admin()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '30 minutes';")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT admin_open_election(%s);", (token,))
        assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT e.opens_at >= m.applied_at,
                   e.opens_at - e.scheduled_opens_at
            FROM election e
            JOIN schema_migrations m ON m.version = %s;
            """,
            (MIGRATION.name,),
        )
        opened_after_cutover, opened_late_by = cur.fetchone()
        assert opened_after_cutover is True
        assert opened_late_by >= timedelta(minutes=30)
        cur.execute("SELECT details->>'timing_rule' FROM admin_action WHERE action = 'open';")
        assert cur.fetchone()[0] == "actual_open"
        cur.execute("SET voting.setting_write = 'extend';")
        if wrong_value == "window":
            cur.execute(
                """
                UPDATE election
                SET window_minutes = window_minutes + 1,
                    published_window_minutes = published_window_minutes + 1;
                """
            )
        else:
            cur.execute(
                """
                UPDATE election
                SET closes_at = scheduled_opens_at + make_interval(mins => window_minutes),
                    published_closes_at = scheduled_opens_at + make_interval(mins => window_minutes);
                """
            )
            cur.execute(
                """
                SELECT closes_at = scheduled_opens_at + make_interval(mins => window_minutes),
                       closes_at = opens_at + make_interval(mins => window_minutes)
                FROM election;
                """
            )
            assert cur.fetchone() == (True, False)
        cur.execute(
            """
            UPDATE election
            SET status = 'closed',
                closed_at = closes_at + make_interval(mins => session_minutes),
                roster_additions_hash = internal_roster_additions_hash();
            """
        )
        cur.execute("SELECT to_jsonb(election) FROM election;")
        before = cur.fetchone()[0]
        cur.execute("SELECT internal_compute_reconciliation(id) FROM election;")
        reconciliation = cur.fetchone()[0]
        assert reconciliation["published_window_equals_close"] is False, (
            "marked post-0057 scheduled-based close was accepted"
        )
        assert reconciliation["discrepancy_count"] == 1
        assert reconciliation["discrepancies"] == ["published_window_equals_close"]
        cur.execute("SELECT to_jsonb(election) FROM election;")
        assert cur.fetchone()[0] == before


def test_0057_appends_one_fingerprint_without_changing_legacy_migrations():
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.as_posix()}"
        for path in sorted(Path("db/migrations").glob("*.sql"))
    ]
    assert len(lines) == 51
    legacy_bytes = ("\n".join(lines[:50]) + "\n").encode("ascii")
    assert hashlib.sha256(legacy_bytes).hexdigest() == LEGACY_MANIFEST_SHA256
    assert lines[-1].endswith("  db/migrations/0057_actual_open_window.sql")

    migration_digest = hashlib.sha256(MIGRATION.read_bytes()).hexdigest()
    assert lines[-1].split()[0] == migration_digest
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT sha256 FROM schema_migrations WHERE version = '0057_actual_open_window.sql';"
        )
        assert cur.fetchone()[0] == migration_digest
