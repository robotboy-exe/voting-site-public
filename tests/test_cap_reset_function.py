import psycopg
import pytest
from helpers import force_open_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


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


def test_daily_cap_reset_has_no_active_admin_grant():
    reset_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_function_privilege('admin_app', 'admin_reset_daily_cap(bytea, integer)', 'EXECUTE');")
            assert cur.fetchone()[0] is False
            cur.execute("SELECT has_function_privilege('voter_app', 'admin_reset_daily_cap(bytea, integer)', 'EXECUTE');")
            assert cur.fetchone()[0] is False

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT admin_reset_daily_cap(%s, 250);", (b"x" * 32,))
            conn.rollback()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT daily_send_cap FROM election;")
            assert cur.fetchone()[0] == 300
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'cap_reset';")
            assert cur.fetchone()[0] == 0


def test_daily_send_cap_guard_still_blocks_after_open():
    reset_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            with pytest.raises(psycopg.errors.RaiseException, match="admin_reset_daily_cap"):
                cur.execute("UPDATE election SET daily_send_cap = 100;")
