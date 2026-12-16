import psycopg
import threading
from helpers import force_open_election
from app.security import generate_session_token

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def reset_test_election():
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
            force_open_election(cur)


def test_login_ignores_code_argument_and_creates_no_code_row():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]

    _, tok_hash = generate_session_token()
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            res = cur.execute(
                "SELECT voter_login(%s, %s, %s);",
                (matric, b"x" * 32, tok_hash),
            ).fetchone()[0]
            assert res["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voting_code;")
            assert cur.fetchone()[0] == 0


def test_concurrent_successful_logins_replace_session_without_exception():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    results = []
    barrier = threading.Barrier(2)
    def successful_login():
        _, tok_hash = generate_session_token()
        with psycopg.connect(VOTER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
                results.append(cur.fetchone()[0]["status"])

    t1 = threading.Thread(target=successful_login)
    t2 = threading.Thread(target=successful_login)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert results == ["ok", "ok"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter_session WHERE voter_id = %s AND state = 'active';", (voter_id,))
            active_count = cur.fetchone()[0]
            assert active_count == 1
