"""T272: PUBLIC and the application roles execute no pgcrypto (extension) function.

Covers the live test database, the sweep's own sensitivity (it must FAIL on a leak), the standalone
fixer and the bootstrap step on throwaway scratch databases, and the SECURITY DEFINER code that needs
pgcrypto. Scratch databases: voting_scratch_t272a (fixer) and voting_scratch_t272b (bootstrap path).
"""
import os
import subprocess

import psycopg
import pytest

from probes.lib import unauthorized_function_privileges
from probes.run_probes import (
    ADMIN_APP_ALLOWED,
    CLOSE_ROLE_ALLOWED,
    REPORTING_ALLOWED,
    VOTER_APP_ALLOWED,
)
from tests.helpers import OWNER_URL

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FIXER = os.path.join(REPO_ROOT, "scripts", "fix_extension_function_privileges.sh")
BOOTSTRAP = os.path.join(REPO_ROOT, "scripts", "bootstrap_db.sh")
SQL_FILE = os.path.join(REPO_ROOT, "db", "bootstrap", "0002_extension_function_privileges.sql")
SUPERUSER = os.environ.get("TEST_SUPERUSER", "postgres")
PGHOST = os.environ.get("TEST_PGHOST", "/tmp")
PGPORT = os.environ.get("TEST_PGPORT", "5432")
SCRATCH_A = "voting_scratch_t272a"
SCRATCH_B = "voting_scratch_t272b"
APP_ROLES = ("voter_app", "admin_app", "close_role", "reporting")

ALLOWED = {
    "voter_app": VOTER_APP_ALLOWED,
    "admin_app": ADMIN_APP_ALLOWED,
    "close_role": CLOSE_ROLE_ALLOWED,
    "reporting": REPORTING_ALLOWED,
}


def _url(database, role=None):
    return f"postgresql://{role or SUPERUSER}@localhost:{PGPORT}/{database}?host={PGHOST}"


def _fixer(*args):
    return subprocess.run([FIXER, *args], cwd=REPO_ROOT, capture_output=True, text=True)


def _drop(name):
    with psycopg.connect(_url("postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture
def scratch_a():
    """A database that looks like the reported one: pgcrypto created by the superuser, nothing else done."""
    _drop(SCRATCH_A)
    with psycopg.connect(_url("postgres"), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {SCRATCH_A}")
    with psycopg.connect(_url(SCRATCH_A), autocommit=True) as conn:
        conn.execute("CREATE EXTENSION pgcrypto WITH SCHEMA public")
        conn.execute("GRANT USAGE ON SCHEMA public TO voter_app, admin_app, close_role, reporting")
    yield SCRATCH_A
    _drop(SCRATCH_A)


def _count_extension_leaks(cur):
    return len(unauthorized_function_privileges(cur, ALLOWED))


def test_live_database_has_no_unnamed_function_execute():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert unauthorized_function_privileges(cur, ALLOWED) == []
            cur.execute("""
                SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname = 'public';
            """)
            assert cur.fetchone()[0] == 37, "pgcrypto function count changed; review the sweep"


@pytest.mark.parametrize("grantee", ["PUBLIC", "voter_app", "admin_app", "close_role", "reporting"])
def test_sweep_fails_when_an_extension_function_leaks(grantee):
    """The sweep must report a leak (a grant that is rolled back, so nothing persists)."""
    with psycopg.connect(_url("voting_dev"), autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(f"GRANT EXECUTE ON FUNCTION digest(text, text) TO {grantee}")
                leaks = unauthorized_function_privileges(cur, ALLOWED)
                assert any("digest(text,text)" in leak and "[extension]" in leak for leak in leaks), leaks
                assert any(leak.startswith(("PUBLIC:", f"{grantee}:")) for leak in leaks)
        finally:
            conn.rollback()


def test_sweep_fails_when_an_app_role_gets_an_unnamed_application_function():
    with psycopg.connect(_url("voting_dev"), autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("GRANT EXECUTE ON FUNCTION admin_status(bytea) TO voter_app")
                assert "voter_app: public.admin_status(bytea)" in unauthorized_function_privileges(cur, ALLOWED)
                cur.execute("REVOKE EXECUTE ON FUNCTION admin_status(bytea) FROM voter_app")
                cur.execute("GRANT EXECUTE ON FUNCTION admin_status(bytea) TO PUBLIC")
                leaks = unauthorized_function_privileges(cur, ALLOWED)
                assert "PUBLIC: public.admin_status(bytea)" in leaks
        finally:
            conn.rollback()


def test_sweep_fails_on_a_function_in_another_schema():
    with psycopg.connect(_url("voting_dev"), autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE SCHEMA t272_other")
                cur.execute("CREATE FUNCTION t272_other.f() RETURNS int LANGUAGE sql AS 'select 1'")
                cur.execute("GRANT EXECUTE ON FUNCTION t272_other.f() TO PUBLIC")
                assert "PUBLIC: t272_other.f()" in unauthorized_function_privileges(cur, ALLOWED)
        finally:
            conn.rollback()


@pytest.mark.parametrize("role", ["voter_app", "admin_app", "close_role"])
@pytest.mark.parametrize("call", [
    "SELECT digest('x'::text, 'sha256'::text)",
    "SELECT hmac('x'::text, 'k'::text, 'sha256'::text)",
    "SELECT gen_random_bytes(8)",
    "SELECT crypt('x'::text, 'ab'::text)",
])
def test_app_roles_cannot_call_pgcrypto(role, call):
    with psycopg.connect(_url("voting_dev", role), autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(call)


def test_security_definer_functions_that_use_pgcrypto_still_work():
    """generate_voting_code() (owner schema_owner, SECURITY DEFINER) calls gen_random_bytes()."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        code = conn.execute("SELECT generate_voting_code()").fetchone()[0]
        assert len(code) == 12
        assert conn.execute("SELECT length(gen_random_bytes(8))").fetchone()[0] == 8
        # cast_vote's gen_random_uuid() is the pg_catalog built-in, which stays open to everyone.
        assert conn.execute("SELECT pronamespace::regnamespace::text FROM pg_proc WHERE oid = 'gen_random_uuid'::regproc").fetchone()[0] == "pg_catalog"


def test_fixer_repairs_a_reported_database_and_is_idempotent(scratch_a):
    # Reproduce: 37 extension functions executable by PUBLIC and by every application role.
    with psycopg.connect(_url(scratch_a), autocommit=True) as conn:
        with conn.cursor() as cur:
            assert _count_extension_leaks(cur) == 37 * 5
    # An explicit grant to an app role is removed as well.
    with psycopg.connect(_url(scratch_a), autocommit=True) as conn:
        conn.execute("GRANT EXECUTE ON FUNCTION digest(text, text) TO admin_app")

    checked = _fixer("--check", scratch_a, SUPERUSER, PGPORT, PGHOST)
    assert checked.returncode == 2, checked.stdout + checked.stderr
    assert "FAIL" in checked.stderr

    applied = _fixer(scratch_a, SUPERUSER, PGPORT, PGHOST)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "after: 0" in applied.stdout
    assert "revoked from PUBLIC: 37, revoked from app roles: 1, granted to schema_owner: 37" in applied.stderr

    again = _fixer(scratch_a, SUPERUSER, PGPORT, PGHOST)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "revoked from PUBLIC: 0, revoked from app roles: 0, granted to schema_owner: 0" in again.stderr
    assert "WARNING" not in again.stderr

    clean = _fixer("--check", scratch_a, SUPERUSER, PGPORT, PGHOST)
    assert clean.returncode == 0 and "PASS" in clean.stdout

    with psycopg.connect(_url(scratch_a), autocommit=True) as conn:
        with conn.cursor() as cur:
            assert _count_extension_leaks(cur) == 0
            # Nobody but schema_owner (and the owning superuser) holds EXECUTE.
            for fn_role in APP_ROLES:
                cur.execute("SELECT has_function_privilege(%s, 'digest(text,text)', 'EXECUTE')", (fn_role,))
                assert cur.fetchone()[0] is False
            cur.execute("SELECT has_function_privilege('schema_owner', 'gen_random_bytes(integer)', 'EXECUTE')")
            assert cur.fetchone()[0] is True
            # Default privileges: a function the superuser creates later has no PUBLIC EXECUTE.
            cur.execute("CREATE FUNCTION t272_future() RETURNS int LANGUAGE sql AS 'select 1'")
            cur.execute("SELECT has_function_privilege('public', 't272_future()', 'EXECUTE'), "
                        "has_function_privilege('schema_owner', 't272_future()', 'EXECUTE'), "
                        "has_function_privilege('voter_app', 't272_future()', 'EXECUTE')")
            assert cur.fetchone() == (False, True, False)


def test_fixer_changes_no_table_data_role_or_migration_ledger(scratch_a):
    with psycopg.connect(_url(scratch_a), autocommit=True) as conn:
        conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, sha256 text)")
        conn.execute("INSERT INTO schema_migrations VALUES ('0001_x.sql', 'abc')")
        before_roles = conn.execute(
            "SELECT string_agg(rolname || rolcanlogin::text || coalesce(rolpassword, ''), ',' ORDER BY rolname) "
            "FROM pg_authid WHERE rolname IN ('schema_owner','voter_app','admin_app','close_role','reporting')"
        ).fetchone()[0]
    assert _fixer(scratch_a, SUPERUSER, PGPORT, PGHOST).returncode == 0
    with psycopg.connect(_url(scratch_a), autocommit=True) as conn:
        assert conn.execute("SELECT version, sha256 FROM schema_migrations").fetchall() == [("0001_x.sql", "abc")]
        after_roles = conn.execute(
            "SELECT string_agg(rolname || rolcanlogin::text || coalesce(rolpassword, ''), ',' ORDER BY rolname) "
            "FROM pg_authid WHERE rolname IN ('schema_owner','voter_app','admin_app','close_role','reporting')"
        ).fetchone()[0]
    assert before_roles == after_roles


@pytest.mark.parametrize("args, message", [
    ([], "usage"),
    (["postgres"], "internal database"),
    (["template1"], "internal database"),
    (["Bad-Name"], "lowercase"),
    (["voting_scratch_t272_missing", SUPERUSER, PGPORT, PGHOST], "does not exist"),
])
def test_fixer_refuses_bad_input(args, message):
    result = _fixer(*args)
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stderr


def test_fixer_refuses_a_non_superuser():
    result = _fixer("voting_dev", "voter_app", PGPORT, PGHOST)
    assert result.returncode == 1
    assert "not a superuser" in result.stderr


def test_bootstrap_alone_closes_pgcrypto():
    """A database built by bootstrap_db.sh has no PUBLIC or app-role pgcrypto EXECUTE, before any migration."""
    _drop(SCRATCH_B)
    try:
        proc = subprocess.run([BOOTSTRAP, SCRATCH_B, SUPERUSER, PGPORT, PGHOST], cwd=REPO_ROOT, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        with psycopg.connect(_url(SCRATCH_B), autocommit=True) as conn:
            with conn.cursor() as cur:
                assert _count_extension_leaks(cur) == 0
                cur.execute("SELECT has_function_privilege('schema_owner', 'digest(text,text)', 'EXECUTE')")
                assert cur.fetchone()[0] is True
        # Re-running bootstrap on an existing database keeps schema_owner's access (the 0001 blanket revoke comes first).
        again = subprocess.run([BOOTSTRAP, SCRATCH_B, SUPERUSER, PGPORT, PGHOST], cwd=REPO_ROOT, capture_output=True, text=True)
        assert again.returncode == 0, again.stdout + again.stderr
        with psycopg.connect(_url(SCRATCH_B), autocommit=True) as conn:
            with conn.cursor() as cur:
                assert _count_extension_leaks(cur) == 0
                cur.execute("SELECT has_function_privilege('schema_owner', 'gen_random_bytes(integer)', 'EXECUTE')")
                assert cur.fetchone()[0] is True
    finally:
        _drop(SCRATCH_B)


def test_bootstrap_runs_the_extension_step_after_roles_and_the_sql_is_idempotent_text():
    script = open(BOOTSTRAP).read()
    assert script.index("0001_roles.sql") < script.index("0002_extension_function_privileges.sql") < script.index("ALTER DATABASE")
    sql = open(SQL_FILE).read()
    assert "REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC" in sql
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE :\"fix_super\" REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC" in sql
