import pytest
import psycopg
from helpers import force_open_election
from app.security import generate_session_token

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def reset_dev_db():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def test_voter_confirmation_is_count_free_and_turnout_function_is_dormant():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 2;")
            v1, v2 = cur.fetchall()
            cur.execute("SELECT name FROM voter WHERE id = %s;", (v1[0],))
            v1_name = cur.fetchone()[0]

    token1, token1_hash = generate_session_token()
    token2, token2_hash = generate_session_token()
    unknown_token, unknown_hash = generate_session_token()

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (v1[1], token1_hash))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT voter_login(%s, NULL, %s);", (v2[1], token2_hash))
            assert cur.fetchone()[0]["status"] == "ok"

    # The former voter turnout function has no active voter_app grant.
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT get_turnout_for_session(%s);", (unknown_hash,))

    # 1. Unknown session -> invalid_session
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_confirmation(%s);", (unknown_hash,))
            assert cur.fetchone()[0]["status"] == "invalid_session"

    # 2. Active session before voting is not a confirmation session.
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_confirmation(%s);", (token1_hash,))
            assert cur.fetchone()[0]["status"] == "invalid_session"

    # 3. Simulate vote complete: session state complete, voter has_voted = true
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter SET has_voted = true WHERE id = %s;", (v1[0],))
            cur.execute("UPDATE voter_session SET state = 'complete' WHERE token_hash = %s;", (token1_hash,))

    # 4. Complete session -> confirmation status and no voting-period counts.
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_confirmation(%s);", (token1_hash,))
            conf1 = cur.fetchone()[0]
            # T238: the voter's own name, and still no count of any kind.
            assert conf1 == {"status": "ok", "voter_name": v1_name}

    # 5. An active session does not become confirmation-capable from has_voted alone.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter SET has_voted = true WHERE id = %s;", (v2[0],))
            # keep token2 session as 'active'

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_confirmation(%s);", (token2_hash,))
            assert cur.fetchone()[0] == {"status": "invalid_session"}


def _keep_only_voters(cur, keep):
    cur.execute(
        """
        DELETE FROM voter
        WHERE id NOT IN (SELECT id FROM voter ORDER BY matric_number LIMIT %s);
        """,
        (keep,),
    )


def test_turnout_percent_matches_independent_literal_values():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM voter;")
            cur.execute("SELECT internal_turnout();")
            empty = cur.fetchone()[0]
            assert empty["registered"] == 0
            assert empty["voted"] == 0
            assert empty["turnout_percent"] == 0.0

    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _keep_only_voters(cur, 3)
            force_open_election(cur)

            cur.execute("SELECT internal_turnout();")
            turnout = cur.fetchone()[0]
            assert (turnout["registered"], turnout["voted"], turnout["turnout_percent"]) == (3, 0, 0.0)

            cur.execute(
                "UPDATE voter SET has_voted = true "
                "WHERE id = (SELECT id FROM voter ORDER BY matric_number LIMIT 1);"
            )
            cur.execute("SELECT internal_turnout();")
            one_of_three = cur.fetchone()[0]
            assert one_of_three["registered"] == 3
            assert one_of_three["voted"] == 1
            assert one_of_three["turnout_percent"] == 33.3

            cur.execute(
                "UPDATE voter SET has_voted = true "
                "WHERE id = (SELECT id FROM voter ORDER BY matric_number OFFSET 1 LIMIT 1);"
            )
            cur.execute("SELECT internal_turnout();")
            two_of_three = cur.fetchone()[0]
            assert two_of_three["registered"] == 3
            assert two_of_three["voted"] == 2
            assert two_of_three["turnout_percent"] == 66.7
