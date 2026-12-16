import os
import subprocess
import psycopg
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BOOTSTRAP_SCRIPT = os.path.join(REPO_ROOT, "scripts", "bootstrap_db.sh")
REBUILD_SCRIPT = os.path.join(REPO_ROOT, "scripts", "rebuild_probe_db.sh")


def test_rebuild_probe_db_preserves_role_passwords_and_attributes():
    """T166: Rebuilding voting_probe must never alter existing cluster-wide passwords or attributes."""
    # Connect as superuser to query existing role passwords (encrypted verifiers) and attributes
    super_url = "postgresql://localhost:5432/postgres?host=/tmp"
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.rolname, a.rolpassword, r.rolsuper, r.rolbypassrls, r.rolreplication
                FROM pg_roles r
                JOIN pg_authid a ON a.rolname = r.rolname
                WHERE r.rolname IN ('schema_owner', 'voter_app', 'admin_app', 'reporting', 'close_role')
                ORDER BY r.rolname;
            """)
            initial_roles = cur.fetchall()

    assert len(initial_roles) == 5, f"Expected 5 cluster roles, found {len(initial_roles)}"

    # Run rebuild_probe_db.sh without role password environment variables
    proc = subprocess.run(
        [REBUILD_SCRIPT],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"rebuild_probe_db.sh failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "Rebuild of 'voting_probe' complete." in proc.stdout

    # Verify all role passwords and security attributes are 100% identical
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.rolname, a.rolpassword, r.rolsuper, r.rolbypassrls, r.rolreplication
                FROM pg_roles r
                JOIN pg_authid a ON a.rolname = r.rolname
                WHERE r.rolname IN ('schema_owner', 'voter_app', 'admin_app', 'reporting', 'close_role')
                ORDER BY r.rolname;
            """)
            post_rebuild_roles = cur.fetchall()

    assert post_rebuild_roles == initial_roles, (
        f"Cluster roles were modified during probe rebuild!\nBefore: {initial_roles}\nAfter: {post_rebuild_roles}"
    )


def test_bootstrap_db_refuses_reserved_production_names():
    """T166: bootstrap_db.sh must unconditionally refuse reserved production database names."""
    for prod_name in ("voting", "voting_prod", "voting_production", "postgres", "template0", "template1"):
        proc = subprocess.run(
            [BOOTSTRAP_SCRIPT, prod_name],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "reserved for production or PostgreSQL internals" in (proc.stdout + proc.stderr)


def test_rebuild_probe_db_refuses_non_probe_databases():
    """T166: rebuild_probe_db.sh must refuse any database other than voting_probe."""
    for invalid_db in ("voting_dev", "voting", "voting_prod", "test_db"):
        proc = subprocess.run(
            [REBUILD_SCRIPT, invalid_db],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        output = proc.stdout + proc.stderr
        assert (
            "only the approved test database 'voting_probe' may be rebuilt" in output
            or "reserved for production" in output
        )


def test_rebuild_and_bootstrap_refuse_production_urls():
    """T166: Environment URLs targeting production database names must be unconditionally refused."""
    for url_var in ("MIGRATE_DATABASE_URL", "PROBE_DATABASE_URL", "DATABASE_URL"):
        # For bootstrap_db.sh
        env_override = os.environ.copy()
        env_override[url_var] = "postgresql://schema_owner@localhost:5432/voting"
        proc = subprocess.run(
            [BOOTSTRAP_SCRIPT, "voting_test_check"],
            cwd=REPO_ROOT,
            env=env_override,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "points to reserved production database" in (proc.stdout + proc.stderr)

        # For rebuild_probe_db.sh
        proc2 = subprocess.run(
            [REBUILD_SCRIPT],
            cwd=REPO_ROOT,
            env=env_override,
            capture_output=True,
            text=True,
        )
        assert proc2.returncode != 0
        assert "points to reserved production database" in (proc2.stdout + proc2.stderr)


def _reporting_state(cur):
    cur.execute("""
        SELECT r.rolcanlogin, a.rolpassword IS NULL, r.rolsuper, r.rolbypassrls, r.rolreplication
        FROM pg_roles r JOIN pg_authid a ON a.oid = r.oid
        WHERE r.rolname = 'reporting';
    """)
    return cur.fetchone()


def test_t219_reporting_is_passwordless_nologin_and_bootstrap_needs_no_reporting_password():
    """T219: reporting is retained as a passwordless NOLOGIN role; no reporting password is required."""
    super_url = "postgresql://localhost:5432/postgres?host=/tmp"
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert _reporting_state(cur) == (False, True, False, False, False)

    # The creation SQL never asks for a reporting password and creates the role NOLOGIN.
    sql = open(os.path.join(REPO_ROOT, "db", "bootstrap", "0001_roles.sql")).read()
    assert "REPORTING_DB_PASSWORD" not in sql
    assert "CREATE ROLE reporting WITH NOLOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION;" in sql
    for script in ("bootstrap_db.sh", "rebuild_probe_db.sh", "rebuild_test_db.sh", "cloud_setup.sh"):
        assert "REPORTING_DB_PASSWORD" not in open(os.path.join(REPO_ROOT, "scripts", script)).read(), script


def test_t219_existing_reporting_login_is_only_retired_on_explicit_opt_in():
    """T219: bootstrap never alters an existing login-capable reporting role unless asked; with
    RETIRE_REPORTING_LOGIN=yes it only removes the login and password and nothing else."""
    super_url = "postgresql://localhost:5432/postgres?host=/tmp"
    scratch_db = "voting_t219_scratch"
    env = {k: v for k, v in os.environ.items() if not k.endswith("_DB_PASSWORD") and k != "RETIRE_REPORTING_LOGIN"}
    try:
        with psycopg.connect(super_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER ROLE reporting WITH LOGIN PASSWORD 'legacy-test-only'")
                assert _reporting_state(cur)[:2] == (True, False)

        # Default: warns and changes nothing.
        proc = subprocess.run([BOOTSTRAP_SCRIPT, scratch_db], cwd=REPO_ROOT, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "WARNING: existing role reporting still has LOGIN or a password" in proc.stdout
        with psycopg.connect(super_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                assert _reporting_state(cur)[:2] == (True, False)

        # Explicit opt-in: login and password removed, no other attribute touched.
        env["RETIRE_REPORTING_LOGIN"] = "yes"
        proc = subprocess.run([BOOTSTRAP_SCRIPT, scratch_db], cwd=REPO_ROOT, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "transitioned to NOLOGIN with no password" in proc.stdout
        with psycopg.connect(super_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                assert _reporting_state(cur) == (False, True, False, False, False)
    finally:
        with psycopg.connect(super_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER ROLE reporting WITH NOLOGIN PASSWORD NULL")
                cur.execute(f"DROP DATABASE IF EXISTS {scratch_db}")
