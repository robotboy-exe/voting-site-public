"""T333: Root-execution hardening and fail-fast checks for rebuild_test_db.sh.

Tests:
(1) Unbound SUPERUSER fix: superuser assigned before su_cmd, su_cmd guarded with ${SUPERUSER:-},
    failed probe outputs clear message without swallowed stderr.
(2) Non-traversable repo path fail-fast: before calling runuser on bootstrap_db.sh, verify
    superuser can execute it; refuse with clear message naming path and user.
(3) Missing MIGRATE_DATABASE_URL and migrate.env fail-fast: refuse before migration stage
    if MIGRATE_DATABASE_URL is unset and migrate.env is missing or unreadable; no password prompt
    is ever reached.
(4) Root-path end-to-end reset: real reset executed as root via sudo against a throwaway
    PostgreSQL 18 cluster in /tmp (port != 5432), proving full reset, 51 migrations, and
    singleton draft election zero proof 1|1|0|0.
"""

import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import psycopg
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REBUILD_TEST_SCRIPT = os.path.join(REPO_ROOT, "scripts", "rebuild_test_db.sh")


def _find_pg_bin():
    candidates = [
        os.environ.get("T333_PG_BIN"),
        os.environ.get("T331_PG_BIN"),
        "/usr/lib/postgresql/18/bin",
        "/opt/pg18/bin",
    ]
    for candidate in candidates:
        if candidate and os.path.exists(os.path.join(candidate, "initdb")):
            return candidate
    return None


def _can_sudo_root():
    if os.getuid() == 0:
        return True
    try:
        proc = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5)
        return proc.returncode == 0
    except Exception:
        return False


def test_t333_static_script_structure():
    """Verify (1), (2), and (3) script invariants statically."""
    content = Path(REBUILD_TEST_SCRIPT).read_text(encoding="utf-8")

    # (1) DEFAULT_SUPER and SUPERUSER defined before su_cmd
    default_super_pos = content.index('DEFAULT_SUPER="postgres"')
    superuser_init_pos = content.index('SUPERUSER="${TEST_SUPERUSER:-${DEFAULT_SUPER}}"')
    su_cmd_pos = content.index("su_cmd() {")
    assert default_super_pos < su_cmd_pos, "DEFAULT_SUPER must be initialized before su_cmd definition"
    assert superuser_init_pos < su_cmd_pos, "SUPERUSER must be initialized before su_cmd definition"

    # (1) su_cmd guards ${SUPERUSER:-}
    assert '[[ -n "${SUPERUSER:-}" ]]' in content, "su_cmd must guard ${SUPERUSER:-}"

    # (1) No superuser probe swallowing stderr with >/dev/null 2>&1
    probe_lines = [line for line in content.splitlines() if 'psql' in line and '-U "${SUPERUSER}"' in line and '-c ""' in line]
    assert probe_lines, "must have at least one superuser probe"
    for line in probe_lines:
        assert ">/dev/null 2>&1" not in line, f"superuser probe must not swallow stderr with >/dev/null 2>&1: {line}"
        assert "</dev/null" in line, f"superuser probe must close stdin: {line}"

    # (2) Traversability / execution check before runuser on bootstrap_db.sh
    assert "test -x" in content, "must check execute permission with test -x before running bootstrap_db.sh"
    assert "superuser '${SUPERUSER}' cannot execute" in content, "must name superuser and script on refusal"

    # (3) Fail fast when MIGRATE_DATABASE_URL is unset and migrate.env is missing
    assert 'refuse "MIGRATE_DATABASE_URL is unset and ${MIGRATE_ENV_FILE} is missing' in content
    # Passwordless fallback url must not be present
    assert 'postgresql://schema_owner@localhost:${PGPORT}/${APPROVED_DB}?host=' not in content


def test_t333_superuser_probe_failure_prints_clear_error():
    """(1) When superuser probe fails (e.g. unreachable cluster), prints clear error and exits non-zero."""
    env = os.environ.copy()
    env["TEST_PGPORT"] = "65432"  # unreachable port
    env["TEST_PGHOST"] = "127.0.0.1"

    proc = subprocess.run(
        [REBUILD_TEST_SCRIPT, "--confirm", "voting_test"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    err = proc.stderr + proc.stdout
    assert "cannot connect to PostgreSQL as" in err or "cannot connect to cluster" in err
    assert "65432" in err


def test_t333_non_traversable_repo_path_fail_fast():
    """(2) When run as root and superuser cannot traverse REPO_ROOT, fails fast with path and user."""
    if not _can_sudo_root():
        pytest.skip("sudo -n root access required to test runuser traversability check")
    if shutil.which("runuser") is None:
        pytest.skip("runuser required to test root traversability check")

    # When executed from /home/robotboy/projects/voting as root:
    # User postgres cannot traverse /home/robotboy (mode 0750).
    env = os.environ.copy()
    env["TEST_SUPERUSER"] = "postgres"

    proc = subprocess.run(
        ["sudo", "-n", "TEST_SUPERUSER=postgres", REBUILD_TEST_SCRIPT, "--confirm", "voting_test", "--db-only"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    err = proc.stderr + proc.stdout
    assert "superuser 'postgres' cannot execute" in err
    assert "bootstrap_db.sh" in err


def test_t333_missing_migrate_database_url_and_env_fail_fast(tmp_path):
    """(3) Refuses before migration stage when MIGRATE_DATABASE_URL is unset and migrate.env is missing."""
    nonexistent_env = tmp_path / "nonexistent" / "migrate.env"
    env = os.environ.copy()
    env.pop("MIGRATE_DATABASE_URL", None)
    env["MIGRATE_ENV_FILE"] = str(nonexistent_env)

    proc = subprocess.run(
        [REBUILD_TEST_SCRIPT, "--confirm", "voting_test"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    err = proc.stderr + proc.stdout
    assert "MIGRATE_DATABASE_URL is unset and" in err
    assert "is missing" in err


def test_t333_root_path_end_to_end_reset():
    """(4) Full real reset executed as root via sudo against a throwaway PostgreSQL 18 cluster in /tmp."""
    if not _can_sudo_root():
        pytest.skip("sudo -n root access required for root-path reset test")
    if shutil.which("runuser") is None:
        pytest.skip("runuser required for root-path reset test")

    pg_bin = _find_pg_bin()
    if not pg_bin:
        pytest.skip("PostgreSQL 18 server binaries not found in expected paths")

    # 1. Allocate ephemeral port
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert port != 5432, "Throwaway port must never be 5432 (.pgdata dev cluster)"

    base_dir = tempfile.mkdtemp(prefix="t333_root_test_")
    os.chmod(base_dir, 0o777)

    pw_file = os.path.join(base_dir, "pw")
    with open(pw_file, "w") as f:
        f.write("postgres_test_pw\n")
    os.chmod(pw_file, 0o644)

    data_dir = os.path.join(base_dir, "data")
    os.makedirs(data_dir, mode=0o700)
    subprocess.run(["sudo", "-n", "chown", "-R", "postgres:postgres", data_dir], check=True)

    run_postgres = ["sudo", "-n", "runuser", "-u", "postgres", "--"]

    try:
        # Initialize cluster with scram-sha-256
        subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "initdb"),
                "-D", data_dir,
                "-A", "scram-sha-256",
                f"--pwfile={pw_file}",
                "-U", "postgres",
            ],
            check=True,
            capture_output=True,
        )
        os.unlink(pw_file)

        # Configure postgresql.conf and pg_hba.conf
        conf_extra = f"\nport = {port}\nlisten_addresses = 'localhost'\nunix_socket_directories = '/tmp'\n"
        subprocess.run(["sudo", "-n", "tee", "-a", os.path.join(data_dir, "postgresql.conf")],
                       input=conf_extra, text=True, check=True, capture_output=True)

        hba_content = (
            "local   all             postgres                                peer\n"
            "local   all             all                                     scram-sha-256\n"
            "host    all             all             127.0.0.1/32            scram-sha-256\n"
            "host    all             all             ::1/128                 scram-sha-256\n"
        )
        subprocess.run(["sudo", "-n", "tee", os.path.join(data_dir, "pg_hba.conf")],
                       input=hba_content, text=True, check=True, capture_output=True)

        # Start throwaway cluster
        subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "pg_ctl"),
                "-D", data_dir,
                "-l", os.path.join(base_dir, "pg.log"),
                "-w",
                "start",
            ],
            check=True,
            capture_output=True,
        )

        # Pre-create roles
        roles_sql = """
            CREATE ROLE schema_owner WITH LOGIN CREATEDB NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'schema_owner_pw';
            CREATE ROLE voter_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'voter_app_pw';
            CREATE ROLE admin_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'admin_app_pw';
            CREATE ROLE reporting WITH NOLOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION;
            CREATE ROLE close_role WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'close_role_pw';
        """
        res = subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "psql"),
                "-h", "/tmp",
                "-p", str(port),
                "-U", "postgres",
                "-d", "postgres",
                "-c", roles_sql,
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"create roles failed:\n{res.stderr}\n{res.stdout}"

        res_db = subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "psql"),
                "-h", "/tmp",
                "-p", str(port),
                "-U", "postgres",
                "-d", "postgres",
                "-c", "CREATE DATABASE voting_test OWNER schema_owner;",
            ],
            capture_output=True,
            text=True,
        )
        assert res_db.returncode == 0, f"create database failed:\n{res_db.stderr}\n{res_db.stdout}"

        # 2. Stage repo into world-readable path under /tmp
        stage_dir = os.path.join(base_dir, "stage")
        os.makedirs(stage_dir, mode=0o755)
        for item in ("scripts", "db", "migration-fingerprints.sha256"):
            src = os.path.join(REPO_ROOT, item)
            dst = os.path.join(stage_dir, item)
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        subprocess.run(["chmod", "-R", "a+rX", stage_dir], check=True)

        # 3. Create mode-0600 root:root migrate.env
        etc_voting = os.path.join(base_dir, "etc_voting")
        os.makedirs(etc_voting, mode=0o755)
        migrate_env = os.path.join(etc_voting, "migrate.env")
        with open(migrate_env, "w") as f:
            f.write(f'MIGRATE_DATABASE_URL="postgresql://schema_owner:schema_owner_pw@localhost:{port}/voting_test?host=/tmp"\n')
        subprocess.run(["sudo", "-n", "chown", "root:root", migrate_env], check=True)
        subprocess.run(["sudo", "-n", "chmod", "600", migrate_env], check=True)

        # 4. Run rebuild_test_db.sh as root via sudo
        cmd = [
            "sudo", "-n",
            f"TEST_PGPORT={port}",
            "TEST_PGHOST=/tmp",
            f"MIGRATE_ENV_FILE={migrate_env}",
            os.path.join(stage_dir, "scripts", "rebuild_test_db.sh"),
            "--confirm", "voting_test",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"reset failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "Rebuild of 'voting_test' complete." in proc.stdout
        assert "Initializing rehearsal singleton draft election" in proc.stdout

        # 5. Verify database state
        verify_sql = """
            SELECT (SELECT count(*) FROM election WHERE status = 'draft')::text || '|' ||
                   (SELECT count(*) FROM election)::text || '|' ||
                   (SELECT count(*) FROM voter WHERE has_voted)::text || '|' ||
                   (SELECT count(*) FROM selection)::text;
            SELECT count(*) FROM schema_migrations;
        """
        query_proc = subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "psql"),
                "-h", "/tmp",
                "-p", str(port),
                "-U", "postgres",
                "-d", "voting_test",
                "-t", "-A",
                "-c", verify_sql,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        lines = [line.strip() for line in query_proc.stdout.strip().splitlines() if line.strip()]
        assert lines[0] == "1|1|0|0", f"zero proof must be 1|1|0|0, got {lines[0]}"
        assert lines[1] == "51", f"must have 51 applied migrations, got {lines[1]}"

    finally:
        # Stop throwaway cluster
        subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "pg_ctl"),
                "-D", data_dir,
                "-m", "immediate",
                "-w", "stop",
            ],
            capture_output=True,
        )
        subprocess.run(["sudo", "-n", "rm", "-rf", base_dir], capture_output=True)
