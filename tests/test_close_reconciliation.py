import hashlib
import os
import psycopg
import pytest

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
CLOSE_URL = "postgresql://close_role@localhost:5432/voting_dev?host=/tmp"


def reset_election():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session,
                         choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def start_admin(step_up=True):
    token = os.urandom(32)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            if step_up:
                cur.execute("SELECT admin_step_up(%s);", (token,))
                assert cur.fetchone()[0] == "ok"
    return token


def field(s: str) -> str:
    b = s.encode("utf-8")
    return f"{len(b)}:{s}"


def force_past_open(window_minutes=1, opened_minutes_ago=30):
    """Open a frozen test election with a full historical actual-open window."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE election SET scheduled_opens_at = "
                "clock_timestamp() - make_interval(mins => %s) - interval '1 minute', "
                "window_minutes = %s;",
                (opened_minutes_ago, window_minutes),
            )
            cur.execute(
                """
                WITH t AS (
                    SELECT scheduled_opens_at + interval '1 minute' AS opened_at
                    FROM election
                )
                UPDATE election
                SET status = 'open',
                    opens_at = t.opened_at,
                    closes_at = t.opened_at + make_interval(mins => election.window_minutes),
                    published_at = t.opened_at,
                    published_closes_at = t.opened_at + make_interval(mins => election.window_minutes),
                    published_window_minutes = election.window_minutes
                FROM t;
                """
            )


def test_close_with_zero_additions():
    reset_election()
    token = start_admin(step_up=True)

    # 1. Freeze roster and ballot
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    force_past_open()

    # Close as scheduler via close_role
    with psycopg.connect(CLOSE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            # SHA-256 of empty bytes
            expected_empty_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
            assert res["roster_additions_hash"] == expected_empty_hash

            # Idempotent second close
            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "already_closed"

    # Addendum was created with empty additions
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation_addendum(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["payload"]["additions"] == []

    # The closed reconciliation reports the derived-grace timing assertions.
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            recon = cur.fetchone()[0]
            assert recon["status"] == "ok"
            assert recon["derived_grace_equals_session_window"] is True
            assert recon["closed_at_or_after_t_plus_session"] is True
            assert recon["published_closes_at_equals_close"] is True
            assert recon["published_window_equals_close"] is True
            # T225: a canonical close carries no discrepancy and no retired surface values.
            assert recon["discrepancy_count"] == 0 and recon["discrepancies"] == []
            assert recon["additions_count_matches_actions"] is True
            assert recon["additions_hash_matches_recomputed"] is True
            assert recon["post_freeze_additions_count"] == 0
            assert recon["roster_additions_hash"] == expected_empty_hash
            assert not any(k.startswith(("codes_", "send_records_")) for k in recon)
            assert "review_attestation" not in recon


def test_close_with_post_freeze_additions():
    reset_election()
    token = start_admin(step_up=True)

    # Freeze roster first
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    # Add two post-freeze voters
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD/002', 'Synthetic Beta', 'Reg/Auth/02');
            """, (token,))
            res_b = cur.fetchone()[0]
            assert res_b["status"] == "ok"

            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD/001', 'Synthetic Alpha', 'Reg/Auth/01');
            """, (token,))
            res_a = cur.fetchone()[0]
            assert res_a["status"] == "ok"

    # Freeze ballot
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    force_past_open()

    # Close election via admin recovery path
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_close_election(%s, 'Scheduled close reached');", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            actual_additions_hash = res["roster_additions_hash"]

    # Verify action IDs and compute canonical expected additions hash
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.id::text, v.matric_number, v.name, a.details->>'authorization_reference'
                FROM admin_action a
                JOIN voter v ON v.id = a.subject_id
                WHERE a.action = 'add_voter'
                ORDER BY v.matric_number;
            """)
            rows = cur.fetchall()
            # Order by matric: ADD/001 first, then ADD/002
            rec1 = field("ADD/001") + field("Synthetic Alpha") + field("Reg/Auth/01") + field(rows[0][0])
            rec2 = field("ADD/002") + field("Synthetic Beta") + field("Reg/Auth/02") + field(rows[1][0])
            expected_hash = hashlib.sha256((rec1 + rec2).encode("utf-8")).hexdigest()
            assert actual_additions_hash == expected_hash

    # Verify get_reconciliation returns the additions hash and count, without voter details
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            recon = cur.fetchone()[0]
            assert recon["status"] == "ok"
            assert recon["post_freeze_additions_count"] == 2
            assert recon["roster_additions_hash"] == expected_hash
            # T225: additions count and hash are re-derived from the audited actions.
            assert recon["additions_count_matches_actions"] is True
            assert recon["additions_hash_matches_recomputed"] is True
            assert recon["discrepancy_count"] == 0
            assert recon["admin_access"]["actions_by_type"]["add_voter"] == 2
            assert "Reg/Auth" not in str(recon)
            assert "ADD/001" not in str(recon)
            assert "Synthetic" not in str(recon)

    # Verify get_reconciliation_addendum has the identifying detail for admin_app
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation_addendum(%s);", (token,))
            addendum = cur.fetchone()[0]
            assert addendum["status"] == "ok"
            additions = addendum["payload"]["additions"]
            assert len(additions) == 2
            assert additions[0]["matric_number"] == "ADD/001"
            assert additions[1]["matric_number"] == "ADD/002"
            # T238: the temporary addendum carries the name (not an email) with the
            # authorization reference and action ID; nothing else identifying.
            assert additions[0]["name"] == "Synthetic Alpha"
            assert additions[1]["name"] == "Synthetic Beta"
            assert all("email" not in a for a in additions)
            assert set(additions[0]) == {
                "matric_number", "name", "authorization_reference", "action_id", "action_at", "voter_id",
            }
            # The closing admin_action and the action listing stay nameless.
            cur.execute("SELECT admin_list_actions(%s, 100);", (token,))
            assert "Synthetic" not in str(cur.fetchone()[0])
