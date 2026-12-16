import os
import psycopg
import pytest
from tests.helpers import force_open_election, assert_reporting_dormant

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"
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


def test_public_election_info_state_dependent_fields():
    reset_election()
    token = start_admin(step_up=True)

    # 1. Draft, unfrozen
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["status"] == "draft"
            assert info["roster_frozen"] is False
            assert info["ballot_frozen"] is False
            # Omitted before roster freeze
            assert "roster_hash" not in info
            assert "initial_voter_count" not in info
            assert "voter_count" not in info
            assert "post_freeze_additions_count" not in info
            # Omitted while draft
            assert "closes_at" not in info
            assert "published_closes_at" not in info
            assert "published_window_minutes" not in info
            assert "published_at" not in info
            assert "ballot_hash" not in info
            # Omitted until close
            assert "roster_additions_hash" not in info
            # Turnout never exposed
            assert "turnout" not in info
            assert "voted" not in info
            assert "registered" not in info

    # 2. Draft, roster frozen
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["roster_frozen"] is True
            assert info["roster_hash"] is not None
            assert info["initial_voter_count"] == 50
            assert info["voter_count"] == 50
            assert info["post_freeze_additions_count"] == 0
            # Still omitted while draft
            assert "ballot_hash" not in info
            assert "closes_at" not in info
            assert "roster_additions_hash" not in info

    # 3. Post-freeze addition
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD123', 'add123@example.edu', 'Reg/2026/01');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["initial_voter_count"] == 50
            assert info["voter_count"] == 51
            assert info["post_freeze_additions_count"] == 1
            assert "ballot_hash" not in info

    # 4. Open election
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["status"] == "open"
            assert info["ballot_hash"] is not None
            assert info["closes_at"] is not None
            assert info["published_closes_at"] is not None
            assert info["published_window_minutes"] is not None
            assert info["published_at"] is not None
            assert info["post_freeze_additions_count"] == 1
            assert "roster_additions_hash" not in info

    # 5. Closed election
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE election
                SET status = 'closed',
                    closed_at = clock_timestamp(),
                    roster_additions_hash = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855';
            """)

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["status"] == "closed"
            assert info["roster_additions_hash"] == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
            assert "turnout" not in info


def test_admin_status_and_auth():
    reset_election()
    token = start_admin(step_up=False)

    # Invalid session
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_status(%s);", (b"x" * 32,))
            res = cur.fetchone()[0]
            assert res["status"] == "invalid_session"

    # Valid session
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_status(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["election_status"] == "draft"
            assert res["registered"] == 50
            assert res["voted"] == 0
            assert float(res["turnout_percent"]) == 0.0
            assert res["cap"] == 300
            assert res["remaining"] == 300
            assert res["sent_last_24h"] == 0
            assert res["server_time"] is not None


def test_admin_turnout_and_list_actions():
    reset_election()
    token = start_admin(step_up=True)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Test admin_turnout invalid and valid
            cur.execute("SELECT admin_turnout(%s);", (b"y" * 32,))
            assert cur.fetchone()[0]["status"] == "invalid_session"

            cur.execute("SELECT admin_turnout(%s);", (token,))
            turnout = cur.fetchone()[0]
            assert turnout["status"] == "ok"
            assert turnout["registered"] == 50
            assert turnout["voted"] == 0
            assert float(turnout["turnout_percent"]) == 0.0

            # Test admin_list_actions invalid and valid
            cur.execute("SELECT admin_list_actions(%s, 10);", (b"z" * 32,))
            assert cur.fetchone()[0]["status"] == "invalid_session"

            cur.execute("SELECT admin_list_actions(%s, 10);", (token,))
            actions = cur.fetchone()[0]
            assert actions["status"] == "ok"
            assert isinstance(actions["actions"], list)
            assert len(actions["actions"]) > 0
            # Latest action should be login
            assert actions["actions"][0]["action"] == "login"


def test_admin_live_tally_validates_session_without_session_or_audit_writes():
    reset_election()
    token = start_admin(step_up=False)

    with psycopg.connect(ADMIN_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (b"x" * 32,))
            assert cur.fetchone()[0]["status"] == "invalid_session"
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_open"
            cur.execute("SELECT pg_current_xact_id_if_assigned();")
            assert cur.fetchone()[0] is None
        conn.rollback()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT has_function_privilege('admin_app', 'admin_live_tally(bytea)', 'EXECUTE'),
                       has_function_privilege('voter_app', 'admin_live_tally(bytea)', 'EXECUTE'),
                       has_function_privilege('reporting', 'admin_live_tally(bytea)', 'EXECUTE'),
                       has_function_privilege('close_role', 'admin_live_tally(bytea)', 'EXECUTE'),
                       has_function_privilege('public', 'admin_live_tally(bytea)', 'EXECUTE');
                """
            )
            assert cur.fetchone() == (True, False, False, False, False)
            cur.execute("SELECT count(*) FROM admin_action;")
            action_count = cur.fetchone()[0]
            force_open_election(cur)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    for url in (VOTER_URL, CLOSE_URL):
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("SELECT admin_live_tally(%s);", (token,))
    # reporting is dormant (T219): it cannot log in, so its denial is a catalog fact.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert_reporting_dormant(cur, [("function", "admin_live_tally(bytea)", "EXECUTE")])

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE admin_session
                SET last_seen_at = clock_timestamp() - interval '20 minutes'
                WHERE token_hash = %s;
                """,
                (token,),
            )

    with psycopg.connect(ADMIN_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_session"
            cur.execute("SELECT pg_current_xact_id_if_assigned();")
            assert cur.fetchone()[0] is None
        conn.rollback()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (token,))
            assert cur.fetchone()[0] == "active"
            cur.execute("SELECT count(*) FROM admin_action;")
            assert cur.fetchone()[0] == action_count


def test_public_and_admin_read_models_do_not_guess_a_close_before_open():
    """T302: duration is configured in draft, but absolute closing times start at Open."""
    reset_election()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '2 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 90);", (token, opens))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("""SELECT admin_set_settings(%s, '{"session_minutes": 12}'::jsonb);""", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    for url, sql, args in (
        (VOTER_URL, "SELECT public_election_info();", ()),
        (ADMIN_URL, "SELECT public_election_info();", ()),
        (ADMIN_URL, "SELECT admin_status(%s);", (token,)),
    ):
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, args)
                info = cur.fetchone()[0]
                assert info["window_minutes"] == 90
                assert info["session_minutes"] == 12 and info["grace_minutes"] == 12
                assert "scheduled_closes_at" not in info
                assert info.get("closes_at") is None
                assert info.get("automatic_close_at") is None
                assert not any(key.startswith("official_") for key in info)


def test_t169_list_actions_strips_identifying_keys_from_any_row():
    """T169: matric, email and name keys never leave admin_list_actions."""
    reset_election()
    token = start_admin(step_up=True)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO admin_action (actor, action, details)
                VALUES ('chairman', 'add_voter',
                        '{"matric_number": "X/1", "email": "x@example.edu", "name": "Ada X",
                          "authorization_reference": "ref"}'::jsonb);
            """)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_list_actions(%s, 10);", (token,))
            listing = cur.fetchone()[0]
    row = next(a for a in listing["actions"] if a["action"] == "add_voter")
    assert row["details"] == {"authorization_reference": "ref"}
    assert "X/1" not in str(listing) and "x@example.edu" not in str(listing) and "Ada X" not in str(listing)
