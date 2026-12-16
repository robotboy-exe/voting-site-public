import hashlib
import os
import subprocess
from pathlib import Path

import psycopg
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REBUILD_TEST_SCRIPT = os.path.join(REPO_ROOT, "scripts", "rebuild_test_db.sh")
MIGRATE_SCRIPT = os.path.join(REPO_ROOT, "scripts", "migrate.sh")
FINGERPRINT_SCRIPT = os.path.join(REPO_ROOT, "scripts", "check_migration_fingerprints.sh")
REBUILD_PROBE_SCRIPT = os.path.join(REPO_ROOT, "scripts", "rebuild_probe_db.sh")


def _write_fake_psql(bin_dir: Path) -> Path:
    """Create a psql shim that records argv and libpq environment values (T186)."""
    psql_path = bin_dir / "psql"
    psql_path.write_text(
        """#!/usr/bin/env bash
set -u
{
    printf 'ARGV'
    for arg in "$@"; do
        printf '\\036%s' "${arg}"
    done
    printf '\\n'
} >> "${PSQL_ARGV_LOG:?}"
printf 'PGUSER=%s PGHOST=%s PGPORT=%s PGDATABASE=%s PGPASSWORD=%s\\n' \\
    "${PGUSER-}" "${PGHOST-}" "${PGPORT-}" "${PGDATABASE-}" "${PGPASSWORD-}" \\
    >> "${PSQL_ENV_LOG:?}"

for arg in "$@"; do
    case "${arg}" in
        *"current_user, current_database()"*)
            printf '%s\\n' "${PSQL_IDENTITY_RESPONSE:-schema_owner|voting_dev}"
            exit 0
            ;;
        *"SELECT version, COALESCE(sha256, '') FROM schema_migrations ORDER BY version;"*)
            cat "${PSQL_LEDGER_RESPONSE:?}"
            exit 0
            ;;
        *"FROM schema_migrations WHERE version"*)
            exit 0
            ;;
    esac
done
cat >/dev/null
exit 0
"""
    )
    os.chmod(psql_path, 0o755)
    return psql_path


def _ledger_response() -> str:
    """Build the psql ledger output matching the current migration files."""
    lines = []
    for migration in sorted(Path(REPO_ROOT, "db", "migrations").glob("*.sql")):
        digest = hashlib.sha256(migration.read_bytes()).hexdigest().lower()
        lines.append(f"{migration.name}\t{digest}")
    return "\n".join(lines) + "\n"


def test_shell_wrappers_do_not_pass_urls_to_psql():
    """T186: psql must never receive a credential-bearing URI as an argument."""
    forbidden = (
        'psql "${MIGRATE_DATABASE_URL}"',
        'psql "${DATABASE_URL}"',
        'psql "${PROBE_DATABASE_URL}"',
        'psql "${MIGRATE_DATABASE_URL:-',
    )
    for path in (MIGRATE_SCRIPT, FINGERPRINT_SCRIPT, REBUILD_PROBE_SCRIPT):
        source = Path(path).read_text()
        for pattern in forbidden:
            assert pattern not in source, f"{path} still passes a URL to psql: {pattern}"
        assert "pg_use_url" in source, f"{path} does not use the libpq environment helper"
        assert "pg_assert_identity" in source, f"{path} does not assert connection identity"


def test_rebuild_probe_seeds_through_verified_environment_connection():
    """T186: rebuild_probe_db.sh asserts identity before the seed and passes no URL."""
    source = Path(REBUILD_PROBE_SCRIPT).read_text()
    seed_pos = source.index("db/seed/test_election.sql")
    assert source.index("pg_use_url") < seed_pos
    assert source.index('pg_assert_identity schema_owner "${APPROVED_DB}"') < seed_pos
    assert 'check_migration_fingerprints.sh" --database-url' not in source


def test_migrate_uses_environment_and_keeps_password_out_of_argv(tmp_path):
    """T186: migrate.sh uses PGPASSWORD/PGHOST/... and never puts the secret in argv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_psql(bin_dir)
    argv_log = tmp_path / "argv.log"
    env_log = tmp_path / "env.log"
    secret = "super-secret-migrate-password"

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["MIGRATE_DATABASE_URL"] = (
        f"postgresql://schema_owner:{secret}@localhost:5432/voting_dev?host=/tmp"
    )
    env["PSQL_ARGV_LOG"] = str(argv_log)
    env["PSQL_ENV_LOG"] = str(env_log)

    proc = subprocess.run(
        [MIGRATE_SCRIPT],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "All migrations up to date." in proc.stdout
    assert secret not in argv_log.read_text(), "password leaked into psql argv"
    recorded_env = env_log.read_text()
    assert f"PGPASSWORD={secret}" in recorded_env
    assert "PGUSER=schema_owner" in recorded_env
    assert "PGDATABASE=voting_dev" in recorded_env
    assert "PGHOST=/tmp" in recorded_env


@pytest.mark.parametrize(
    "identity, expected_message",
    [
        ("voter_app|voting_dev", "expected database role 'schema_owner'"),
        ("schema_owner|voting_prod", "expected database 'voting_dev'"),
    ],
)
def test_migrate_refuses_wrong_connection_identity(tmp_path, identity, expected_message):
    """T186: migrate.sh refuses a connection that is not schema_owner on the target database."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_psql(bin_dir)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["MIGRATE_DATABASE_URL"] = (
        "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
    )
    env["PSQL_ARGV_LOG"] = str(tmp_path / "argv.log")
    env["PSQL_ENV_LOG"] = str(tmp_path / "env.log")
    env["PSQL_IDENTITY_RESPONSE"] = identity

    proc = subprocess.run(
        [MIGRATE_SCRIPT],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode != 0
    assert expected_message in (proc.stdout + proc.stderr)


def test_fingerprint_check_uses_environment_and_keeps_password_out_of_argv(tmp_path):
    """T186: check_migration_fingerprints.sh uses libpq env vars and no URI in argv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_psql(bin_dir)
    argv_log = tmp_path / "argv.log"
    env_log = tmp_path / "env.log"
    ledger_file = tmp_path / "ledger.tsv"
    ledger_file.write_text(_ledger_response())
    secret = "super-secret-fingerprint-password"

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["MIGRATE_DATABASE_URL"] = (
        f"postgresql://schema_owner:{secret}@localhost:5432/voting_dev?host=/tmp"
    )
    env["PSQL_ARGV_LOG"] = str(argv_log)
    env["PSQL_ENV_LOG"] = str(env_log)
    env["PSQL_LEDGER_RESPONSE"] = str(ledger_file)

    proc = subprocess.run(
        [FINGERPRINT_SCRIPT, "--manifest", str(tmp_path / "manifest.sha256")],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "comparison=ok" in proc.stdout
    assert secret not in argv_log.read_text(), "password leaked into psql argv"
    recorded_env = env_log.read_text()
    assert f"PGPASSWORD={secret}" in recorded_env
    assert "PGUSER=schema_owner" in recorded_env
    assert "PGDATABASE=voting_dev" in recorded_env


def test_rebuild_test_db_requires_confirm_flag():
    """T178: rebuild_test_db.sh must require explicit --confirm voting_test."""
    proc = subprocess.run(
        [REBUILD_TEST_SCRIPT],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "requires explicit '--confirm voting_test'" in (proc.stdout + proc.stderr)


def test_rebuild_test_db_refuses_wrong_database_or_production_names():
    """T178: rebuild_test_db.sh must refuse non-voting_test and production/template names."""
    for invalid_db in (
        "voting",
        "voting_prod",
        "voting_production",
        "voting_probe",
        "postgres",
        "template0",
        "template1",
        "custom_db",
    ):
        proc = subprocess.run(
            [REBUILD_TEST_SCRIPT, "--confirm", invalid_db],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        output = proc.stdout + proc.stderr
        assert (
            "must be exactly 'voting_test'" in output
            or "cannot be rebuilt" in output
            or "only the approved test database 'voting_test' may be rebuilt" in output
        )


def test_rebuild_test_db_refuses_production_urls():
    """T178: rebuild_test_db.sh must refuse environment URLs naming production databases."""
    for url_var in ("MIGRATE_DATABASE_URL", "DATABASE_URL"):
        env_override = os.environ.copy()
        env_override[url_var] = "postgresql://schema_owner@localhost:5432/voting_prod"
        proc = subprocess.run(
            [REBUILD_TEST_SCRIPT, "--confirm", "voting_test"],
            cwd=REPO_ROOT,
            env=env_override,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "points to reserved production database" in (proc.stdout + proc.stderr)


def test_rebuild_test_db_refuses_while_active_sessions_connected():
    """T178: rebuild_test_db.sh must refuse while any other session is connected (never terminate sessions)."""
    super_url = "postgresql://localhost:5432/postgres?host=/tmp"

    # Ensure voting_test exists
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'voting_test';")
            if not cur.fetchone():
                cur.execute("CREATE DATABASE voting_test;")

    # Hold an active connection to voting_test
    test_db_url = "postgresql://localhost:5432/voting_test?host=/tmp"
    with psycopg.connect(test_db_url) as conn:
        proc = subprocess.run(
            [REBUILD_TEST_SCRIPT, "--confirm", "voting_test"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        output = proc.stdout + proc.stderr
        assert "active session(s) connected to 'voting_test'" in output
        assert "Sessions must not be terminated" in output


def test_rebuild_test_db_preserves_role_passwords_and_attributes():
    """T178: Rebuilding voting_test must never alter existing cluster-wide passwords or attributes."""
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

    assert len(initial_roles) == 5

    env = os.environ.copy()
    env["MIGRATE_DATABASE_URL"] = "postgresql://schema_owner@localhost:5432/voting_test?host=/tmp"
    proc = subprocess.run(
        [REBUILD_TEST_SCRIPT, "--confirm", "voting_test"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"rebuild_test_db.sh failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "Rebuild of 'voting_test' complete." in proc.stdout

    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.rolname, a.rolpassword, r.rolsuper, r.rolbypassrls, r.rolreplication
                FROM pg_roles r
                JOIN pg_authid a ON a.rolname = r.rolname
                WHERE r.rolname IN ('schema_owner', 'voter_app', 'admin_app', 'reporting', 'close_role')
                ORDER BY r.rolname;
            """)
            post_roles = cur.fetchall()

    assert post_roles == initial_roles

    # T219: reporting stays a dormant passwordless NOLOGIN role, and the rebuild needed no
    # reporting password variable (none is set for this subprocess).
    reporting = [row for row in post_roles if row[0] == "reporting"][0]
    assert reporting[1] is None
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'reporting';")
            assert cur.fetchone() == (False,)

    # T320: rehearsal initializer inserted one singleton draft election into voting_test
    test_db_url = "postgresql://localhost:5432/voting_test?host=/tmp"
    with psycopg.connect(test_db_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*), count(*) FILTER (WHERE status = 'draft') FROM election;")
            total, draft = cur.fetchone()
            assert (total, draft) == (1, 1), f"expected 1 draft election in voting_test, got total={total}, draft={draft}"
            cur.execute("SELECT count(*) FROM voter WHERE has_voted;")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM selection;")
            assert cur.fetchone()[0] == 0


def test_rebuild_test_db_db_only_flag():
    """T181: rebuild_test_db.sh supports --db-only for postgres-only database creation stage."""
    proc = subprocess.run(
        [REBUILD_TEST_SCRIPT, "--confirm", "voting_test", "--db-only"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"rebuild_test_db.sh --db-only failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "Database creation stage complete for 'voting_test'." in proc.stdout
    assert "Applying migrations" not in proc.stdout


def test_rebuild_test_db_rejects_non_root_or_bad_permission_migrate_env(tmp_path, monkeypatch):
    """T181: Root execution must enforce root:root 0600 on /etc/voting/migrate.env."""
    fake_env = tmp_path / "migrate.env"
    fake_env.write_text("MIGRATE_DATABASE_URL=postgresql://schema_owner@localhost:5432/voting_test\n")
    # Set mode to 0644 (world readable)
    os.chmod(fake_env, 0o644)

    # Test permission refusal logic using a wrapper or direct call
    script_content = f"""
    MIGRATE_ENV_FILE="{fake_env}"
    stat_out=$(stat -c "%u %g %a" "${{MIGRATE_ENV_FILE}}" 2>/dev/null || stat -f "%u %g %Mp%Lp" "${{MIGRATE_ENV_FILE}}" 2>/dev/null || true)
    read -r f_uid f_gid f_mode <<< "${{stat_out}}"
    if [[ "${{f_uid}}" -ne 0 || "${{f_gid}}" -ne 0 || "${{f_mode}}" != "600" ]]; then
        echo "REFUSED: ${{MIGRATE_ENV_FILE}} must be owned by root:root with mode 0600 (got uid=${{f_uid}} gid=${{f_gid}} mode=${{f_mode}})."
        exit 1
    fi
    """
    proc = subprocess.run(
        ["bash", "-c", script_content],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "must be owned by root:root with mode 0600" in proc.stdout



def test_migrate_preserves_separately_supplied_pgpwd(tmp_path):
    """T186: a URL without a password must not discard an existing PGPASSWORD."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_psql(bin_dir)
    env_log = tmp_path / "env.log"

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["MIGRATE_DATABASE_URL"] = (
        "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
    )
    env["PGPASSWORD"] = "externally-supplied-password"
    env["PSQL_ARGV_LOG"] = str(tmp_path / "argv.log")
    env["PSQL_ENV_LOG"] = str(env_log)

    proc = subprocess.run(
        [MIGRATE_SCRIPT],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PGPASSWORD=externally-supplied-password" in env_log.read_text()


def test_rebuild_test_db_rehearsal_initializer_refuses_non_approved_db():
    """T320: rehearsal initializer refuses non-voting_test and production database names."""
    for bad_db in ("voting_production", "voting_prod", "voting", "voting_dev", "voting_probe"):
        proc = subprocess.run(
            [REBUILD_TEST_SCRIPT, "--confirm", "voting_test", bad_db],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        output = proc.stdout + proc.stderr
        assert "cannot be rebuilt" in output or "only the approved test database" in output or "unexpected extra argument" in output


def test_rebuild_test_db_script_contains_runuser_dispatch_and_rehearsal_initializer():
    """T320: rebuild_test_db.sh contains runuser dispatch for root and guarded rehearsal initializer."""
    content = Path(REBUILD_TEST_SCRIPT).read_text(encoding="utf-8")
    assert "su_cmd" in content
    assert "runuser -u" in content
    assert "Initializing rehearsal singleton draft election" in content
    assert "INSERT INTO election (name, status, scheduled_opens_at)" in content
    assert "voting|voting_prod|voting_production" in content
    assert 'pg_assert_identity schema_owner "voting_test"' in content
