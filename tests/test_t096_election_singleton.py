import pytest
import psycopg

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"

def test_election_singleton_rejects_second_row():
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

    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM election;")
            count = cur.fetchone()[0]
            assert count == 1

            # 1. Inserting with singleton_guard = false is rejected by check constraint
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("""
                    INSERT INTO election (
                        singleton_guard, name, scheduled_opens_at
                    ) VALUES (
                        false, 'Illegal Second Election 1', clock_timestamp()
                    );
                """)
            conn.rollback()

            # 2. Inserting with singleton_guard = true (default) is rejected by unique constraint
            with pytest.raises(psycopg.errors.UniqueViolation):
                cur.execute("""
                    INSERT INTO election (
                        singleton_guard, name, scheduled_opens_at
                    ) VALUES (
                        true, 'Illegal Second Election 2', clock_timestamp()
                    );
                """)
            conn.rollback()
