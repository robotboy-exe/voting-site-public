import psycopg
import pytest
from app.security import generate_session_token
from tests.helpers import force_open_election, force_close_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"

HMAC_KEY = b"test_voting_code_hmac_secret_key_32b"


def reset_test_election():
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
    raw_token, token_hash = generate_session_token()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (token_hash,))
            assert cur.fetchone()[0]["status"] == "ok"
            if step_up:
                cur.execute("SELECT admin_step_up(%s);", (token_hash,))
                assert cur.fetchone()[0] == "ok"
    return token_hash


def test_visibility_audiences_settings_and_freeze():
    reset_test_election()
    admin_token_hash = start_admin(step_up=True)

    # 1. Check default values on election row
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT turnout_audience, results_audience FROM election LIMIT 1;")
            row = cur.fetchone()
            assert row == ("logged_in_voters", "voters")

    # 2. turnout_audience is dormant and cannot be changed by the app role.
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute(
                "SELECT admin_set_settings(%s, %s);",
                (admin_token_hash, psycopg.types.json.Jsonb({"turnout_audience": "public"}))
            ).fetchone()[0]
            assert res["status"] == "invalid_settings"

            # results_audience remains an active draft setting.
            res = cur.execute(
                "SELECT admin_set_settings(%s, %s);",
                (admin_token_hash, psycopg.types.json.Jsonb({"results_audience": "admin_only"}))
            ).fetchone()[0]
            assert res["status"] == "ok"
            assert "turnout_audience" not in res["settings"]
            assert res["settings"]["results_audience"] == "admin_only"

    # Verify action log recorded old and new
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT details FROM admin_action WHERE action = 'settings' ORDER BY created_at DESC LIMIT 1;")
            details = cur.fetchone()[0]
            assert "turnout_audience" not in details["old"]
            assert "turnout_audience" not in details["new"]
            assert details["old"]["results_audience"] == "voters"
            assert details["new"]["results_audience"] == "admin_only"
            cur.execute("SELECT turnout_audience FROM election;")
            assert cur.fetchone()[0] == "logged_in_voters"

    # 3. Reject invalid active audience values.
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute(
                "SELECT admin_set_settings(%s, %s);",
                (admin_token_hash, psycopg.types.json.Jsonb({"results_audience": "everyone"}))
            ).fetchone()[0]
            assert res["status"] == "invalid_settings"

    # 4. Open election and verify audiences freeze
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    # 5. admin_set_settings remains rejected after open before payload evaluation.
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute(
                "SELECT admin_set_settings(%s, %s);",
                (admin_token_hash, psycopg.types.json.Jsonb({"turnout_audience": "logged_in_voters"}))
            ).fetchone()[0]
            assert res["status"] == "not_draft"

    # 6. Direct UPDATE on the dormant column after open is still rejected by the guard.
    with psycopg.connect(OWNER_URL) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.Error, match="Election settings cannot be modified after leaving draft"):
                cur.execute("UPDATE election SET turnout_audience = 'public';")
        conn.rollback()


def test_voter_public_turnout_dormant_admin_turnout_preserved():
    reset_test_election()
    admin_token_hash = start_admin(step_up=True)

    for role_url in (VOTER_URL, ADMIN_URL):
        with psycopg.connect(role_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("SELECT public_turnout();")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("SELECT get_turnout_for_session(%s);", (b"x" * 32,))

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for fn in ("public_turnout()", "get_turnout_for_session(bytea)", "reporting_turnout()"):
                assert cur.execute(
                    "SELECT has_function_privilege('reporting', %s, 'EXECUTE');", (fn,)
                ).fetchone()[0] is False, fn

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            turnout = cur.execute("SELECT admin_turnout(%s);", (admin_token_hash,)).fetchone()[0]
            assert turnout["status"] == "ok"
            assert turnout["registered"] == 50
            assert turnout["voted"] == 0
            assert turnout["turnout_percent"] == 0.0

            frozen = cur.execute("SELECT admin_freeze_roster(%s);", (admin_token_hash,)).fetchone()[0]
            assert frozen["status"] == "ok"

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            info = cur.execute("SELECT public_election_info();").fetchone()[0]
            assert info["initial_voter_count"] == 50
            assert info["voter_count"] == 50
            assert info["post_freeze_additions_count"] == 0
            assert "registered" not in info
            assert "voted" not in info
            assert "turnout" not in info
            assert "turnout_percent" not in info


def test_results_audience_enforcement_and_pre_close_refusal():
    reset_test_election()
    admin_token_hash = start_admin(step_up=True)

    # 1. Pre-close: get_tally() refuses for admin_app; voter_app and the dormant reporting
    #    role hold no get_tally privilege (T218). reporting_results() still refuses as owner.
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute("SELECT get_tally();").fetchone()[0]
            assert res["status"] == "not_closed"

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT get_tally();")

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute("SELECT reporting_results();").fetchone()[0]
            assert res["status"] == "not_closed"

    # Set results_audience to 'admin_only' in draft
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute(
                "SELECT admin_set_settings(%s, %s);",
                (admin_token_hash, psycopg.types.json.Jsonb({"results_audience": "admin_only"}))
            ).fetchone()[0]
            assert res["status"] == "ok"

    # Open election: only the valid admin session has a pre-close tally path.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute("SELECT admin_live_tally(%s);", (admin_token_hash,)).fetchone()[0]
            assert res["status"] == "ok"
            assert "positions" in res
            assert cur.execute("SELECT get_tally();").fetchone()[0]["status"] == "not_closed"

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT admin_live_tally(%s);", (admin_token_hash,))
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert cur.execute(
                "SELECT has_function_privilege('reporting', 'admin_live_tally(bytea)', 'EXECUTE');"
            ).fetchone()[0] is False

    # Close election for the audience checks below.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur)

    # With admin_only, voter_app and reporting hold no get_tally privilege (T218), so
    # neither can reach the tally. reporting_results() keeps working only as owner.
    for role_url in (VOTER_URL,):
        with psycopg.connect(role_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("SELECT get_tally();")

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for role in ("voter_app", "reporting"):
                assert cur.execute(
                    "SELECT has_function_privilege(%s, 'get_tally()', 'EXECUTE');", (role,)
                ).fetchone()[0] is False, role
            res_rep = cur.execute("SELECT reporting_results();").fetchone()[0]
            assert res_rep["status"] == "ok"
            assert "tally" in res_rep

    # admin_app calling get_tally() succeeds
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute("SELECT get_tally();").fetchone()[0]
            assert res["status"] == "ok"
