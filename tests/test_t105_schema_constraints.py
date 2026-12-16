import pytest
import psycopg

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"

def test_t105_constraints():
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
            cur.execute("SELECT id FROM voter LIMIT 1;")
            voter_id = cur.fetchone()[0]

    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # 1. code_hmac must be exactly 32 bytes (octet_length = 32)
            # Try 16 bytes:
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("""
                    INSERT INTO voting_code (voter_id, code_hmac, kind, issued_by)
                    VALUES (%s, %s, 'email', 'sender');
                """, (voter_id, b"too_short"))
            conn.rollback()

            # 2. token_hash must be exactly 32 bytes (octet_length = 32)
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("""
                    INSERT INTO voter_session (voter_id, token_hash, expires_at)
                    VALUES (%s, %s, clock_timestamp() + interval '20 minutes');
                """, (voter_id, b"short_hash"))
            conn.rollback()

            # 3. issued_by must be in ('sender', 'chairman')
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("""
                    INSERT INTO voting_code (voter_id, code_hmac, kind, issued_by)
                    VALUES (%s, %s, 'email', 'batch_sender');
                """, (voter_id, b"0" * 32))
            conn.rollback()
