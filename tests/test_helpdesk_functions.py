import psycopg
import pytest

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


def test_helpdesk_functions_are_dormant_for_admin_app():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for signature in (
                "admin_issue_helpdesk_code(bytea, text, bytea)",
                "admin_void_code(bytea, uuid, text)",
            ):
                cur.execute("SELECT has_function_privilege('admin_app', %s, 'EXECUTE');", (signature,))
                assert cur.fetchone()[0] is False
                cur.execute("SELECT has_function_privilege('voter_app', %s, 'EXECUTE');", (signature,))
                assert cur.fetchone()[0] is False
                cur.execute("SELECT proname FROM pg_proc WHERE oid = %s::regprocedure;", (signature,))
                assert cur.fetchone()[0] in ("admin_issue_helpdesk_code", "admin_void_code")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "SELECT admin_issue_helpdesk_code(%s, 'RUN/2026/0001', %s);",
                    (b"x" * 32, b"y" * 32),
                )
            conn.rollback()

            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "SELECT admin_void_code(%s, %s, 'reason');",
                    (b"x" * 32, "00000000-0000-0000-0000-000000000000"),
                )
            conn.rollback()


def test_helpdesk_tables_remain_for_schema_continuity():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.voting_code');")
            assert cur.fetchone()[0] == "voting_code"
            cur.execute("SELECT to_regclass('public.send_batch');")
            assert cur.fetchone()[0] == "send_batch"
            cur.execute("SELECT to_regclass('public.send_record');")
            assert cur.fetchone()[0] == "send_record"
