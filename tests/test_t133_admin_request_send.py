import psycopg
import pytest

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


def test_admin_request_send_is_dormant_for_admin_app():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_function_privilege('admin_app', 'admin_request_send(bytea)', 'EXECUTE');")
            assert cur.fetchone()[0] is False
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'send_requested';")
            assert cur.fetchone()[0] == 0

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT admin_request_send(%s);", (b"x" * 32,))
            conn.rollback()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'send_requested';")
            assert cur.fetchone()[0] == 0
