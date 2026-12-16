import pytest
import psycopg
from app.security import compute_code_hmac

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
HMAC_KEY = b"k" * 32

def test_sender_finish_batch_returns_expected_rejection_status():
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
            cur.execute("UPDATE election SET roster_frozen = true;")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            batch_id = cur.fetchone()[0]["batch_id"]

            # Passing an invalid status must return expected rejection status 'invalid_status', NOT raise an exception
            cur.execute("SELECT sender_finish_batch(%s, 'running', 'cannot finish as running');", (batch_id,))
            res = cur.fetchone()[0]
            assert res == "invalid_status", f"Expected 'invalid_status', got {res}"
