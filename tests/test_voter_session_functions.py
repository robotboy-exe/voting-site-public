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


def test_voter_logout_voids_active_session_and_preserves_complete():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 2;")
            v1, v2 = cur.fetchall()

    _, token1_hash = generate_session_token()
    _, token2_hash = generate_session_token()

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res1 = cur.execute("SELECT voter_login(%s, NULL, %s);", (v1[1], token1_hash)).fetchone()[0]
            assert res1["status"] == "ok"
            res2 = cur.execute("SELECT voter_login(%s, NULL, %s);", (v2[1], token2_hash)).fetchone()[0]
            assert res2["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter_session SET state = 'complete' WHERE token_hash = %s;", (token2_hash,))

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_logout(%s);", (token1_hash,))
            cur.execute("SELECT voter_logout(%s);", (token2_hash,))

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM voter_session WHERE token_hash = %s;", (token1_hash,))
            assert cur.fetchone()[0] == "void"
            cur.execute("SELECT state FROM voter_session WHERE token_hash = %s;", (token2_hash,))
            assert cur.fetchone()[0] == "complete"
