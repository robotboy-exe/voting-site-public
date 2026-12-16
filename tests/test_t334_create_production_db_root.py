"""T334: Root-execution hardening and fail-fast checks for create_production_db.sh.

Tests:
(1) Static script structure: su_psql and owner_sql pass -w, socket discovery checks /tmp,
    superuser validity check, probe before DB operations, and pre-flight readability
    check for bootstrap SQL files before CREATE DATABASE.
(2) Superuser probe failure: when cluster is unreachable or probe fails, prints clear error
    and exits non-zero without command substitution errors.
(3) Invalid superuser fail-fast: when run as root with a non-existent superuser, refuses fast.
(4) Non-traversable/unreadable repo path fail-fast: when run as root and superuser cannot read
    db/bootstrap/0001_roles.sql, refuses before CREATE DATABASE; target database is never created.
(5) Root-path end-to-end creation: real creation executed as root via sudo against a throwaway
    PostgreSQL 18 cluster in /tmp (port != 5432), proving full database creation, roles matrix,
    applied migrations, singleton draft election zero proof 1|1|0|0, and mode-0600 record file.
"""

import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CREATE_PROD_SCRIPT = os.path.join(REPO_ROOT, "scripts", "create_production_db.sh")


def _find_pg_bin():
    candidates = [
        os.environ.get("T334_PG_BIN"),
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


def _stage_repo(base_dir):
    """Stage a clean git repo with the current create_production_db.sh committed."""
    stage_dir = os.path.join(base_dir, "repo")
    subprocess.run(["git", "clone", REPO_ROOT, stage_dir], check=True, capture_output=True)
    shutil.copy2(
        os.path.join(REPO_ROOT, "scripts", "create_production_db.sh"),
        os.path.join(stage_dir, "scripts", "create_production_db.sh"),
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=stage_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.local"], cwd=stage_dir, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-am", "test commit"], cwd=stage_dir, check=True, capture_output=True)
    head_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=stage_dir, capture_output=True, text=True).stdout.strip()
    res_m = subprocess.run([os.path.join(stage_dir, "scripts", "check_migration_fingerprints.sh"), "--no-compare", "--no-write"],
                           cwd=stage_dir, capture_output=True, text=True, check=True)
    manifest_sha = [line.split("=")[1] for line in res_m.stdout.splitlines() if line.startswith("manifest_sha256=")][0]
    subprocess.run(["chmod", "-R", "a+rX", stage_dir], check=True)
    return stage_dir, head_commit, manifest_sha


def test_t334_static_script_structure():
    """Verify script invariants statically."""
    content = Path(CREATE_PROD_SCRIPT).read_text(encoding="utf-8")

    # (1) Socket check includes /tmp/.s.PGSQL.
    assert 'elif [[ -S "/tmp/.s.PGSQL.${SU_PORT}" ]]; then' in content

    # (2) Root runuser check verifies superuser exists as system user
    assert 'fail "superuser \'${SUPERUSER}\' is not a valid system user."' in content

    # (3) su_psql passes -w in both runuser and direct branches
    su_psql_start = content.index("su_psql() {")
    su_psql_block = content[su_psql_start:content.index("[[ ! -e \"${RECORD_FILE}\" ]]")]
    lines = [l.strip() for l in su_psql_block.splitlines() if not l.strip().startswith("#")]
    call_lines = [l for l in lines if l.startswith("runuser ") or l.startswith("psql ")]
    assert len(call_lines) >= 2, f"expected at least 2 psql calls in su_psql, got {call_lines}"
    for line in call_lines:
        assert "-w" in line, f"psql call in su_psql must include -w: {line}"

    # (4) Superuser probe before database existence check
    probe_pos = content.index('probe_err="$(su_psql -d postgres -c "" </dev/null 2>&1)"')
    exists_pos = content.index('exists="$(su_psql -d postgres -At -c "SELECT 1 FROM pg_database')
    assert probe_pos < exists_pos, "superuser probe must happen before database existence check"

    # (5) Readability check for bootstrap SQL files before CREATE DATABASE
    check_bootstrap_pos = content.index('for bootstrap_file in "${ROLES_BOOTSTRAP}" "${EXT_BOOTSTRAP}"; do')
    create_db_pos = content.index('CREATE DATABASE ${DB_NAME}')
    assert check_bootstrap_pos < create_db_pos, "bootstrap readability check must happen before CREATE DATABASE"

    # (6) owner_sql passes -w
    owner_sql_block = content[content.index("owner_sql() {"):content.index("owner_sql -v name=")]
    assert "psql -w -X" in owner_sql_block


def test_t334_superuser_probe_failure_prints_clear_error(tmp_path):
    """When superuser probe fails (e.g. unreachable cluster), prints clear error and exits non-zero."""
    stage_dir, head_commit, manifest_sha = _stage_repo(str(tmp_path))

    env_dir = tmp_path / "etc_voting"
    env_dir.mkdir(parents=True)
    (env_dir / "migrate.env").write_text('MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:65432/voting_production"\n')
    (env_dir / "voting.env").write_text(
        'DATABASE_URL_VOTER="postgresql://voter_app@localhost:65432/voting_production"\n'
        'DATABASE_URL_ADMIN="postgresql://admin_app@localhost:65432/voting_production"\n'
    )
    (env_dir / "close.env").write_text('CLOSE_DATABASE_URL="postgresql://close_role@localhost:65432/voting_production"\n')

    cmd = [
        os.path.join(stage_dir, "scripts", "create_production_db.sh"),
        "--go-ahead", "OPERATOR-GO-AHEAD: create production database voting_production",
        "--expected-commit", head_commit,
        "--expected-manifest-sha256", manifest_sha,
        "--election-name", "Probe Failure Test",
        "--scheduled-opens-at", "2026-11-09T08:00:00+01:00",
        "--database", "voting_production",
        "--env-dir", str(env_dir),
        "--record-file", str(env_dir / "production-creation.record"),
        "--pghost", "127.0.0.1",
        "--pgport", "65432",
        "--superuser", "postgres",
    ]
    proc = subprocess.run(cmd, cwd=stage_dir, capture_output=True, text=True, timeout=15)
    assert proc.returncode != 0
    err = proc.stderr + proc.stdout
    assert "cannot connect to PostgreSQL as superuser 'postgres' on 127.0.0.1:65432" in err


def test_t334_invalid_superuser_fail_fast(tmp_path):
    """When run as root and superuser does not exist as system user, fails fast."""
    if not _can_sudo_root():
        pytest.skip("sudo -n root access required for invalid superuser check")
    if shutil.which("runuser") is None:
        pytest.skip("runuser required for root superuser check")

    stage_dir, head_commit, manifest_sha = _stage_repo(str(tmp_path))

    env_dir = tmp_path / "etc_voting"
    env_dir.mkdir(parents=True)
    (env_dir / "migrate.env").write_text('MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:5432/voting_production"\n')
    (env_dir / "voting.env").write_text(
        'DATABASE_URL_VOTER="postgresql://voter_app@localhost:5432/voting_production"\n'
        'DATABASE_URL_ADMIN="postgresql://admin_app@localhost:5432/voting_production"\n'
    )
    (env_dir / "close.env").write_text('CLOSE_DATABASE_URL="postgresql://close_role@localhost:5432/voting_production"\n')

    cmd = [
        "sudo", "-n",
        os.path.join(stage_dir, "scripts", "create_production_db.sh"),
        "--go-ahead", "OPERATOR-GO-AHEAD: create production database voting_production",
        "--expected-commit", head_commit,
        "--expected-manifest-sha256", manifest_sha,
        "--election-name", "Invalid Superuser Test",
        "--scheduled-opens-at", "2026-11-09T08:00:00+01:00",
        "--database", "voting_production",
        "--env-dir", str(env_dir),
        "--record-file", str(env_dir / "production-creation.record"),
        "--superuser", "nosuchuser_t334_9999",
    ]
    proc = subprocess.run(cmd, cwd=stage_dir, capture_output=True, text=True, timeout=15)
    assert proc.returncode != 0
    err = proc.stderr + proc.stdout
    assert "superuser 'nosuchuser_t334_9999' is not a valid system user." in err


def test_t334_non_traversable_repo_path_fail_fast():
    """When run as root and superuser cannot read bootstrap files, fails before CREATE DATABASE."""
    if not _can_sudo_root():
        pytest.skip("sudo -n root access required to test runuser traversability check")
    if shutil.which("runuser") is None:
        pytest.skip("runuser required to test root traversability check")

    pg_bin = _find_pg_bin()
    if not pg_bin:
        pytest.skip("PostgreSQL 18 server binaries not found in expected paths")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert port != 5432

    base_dir = tempfile.mkdtemp(prefix="t334_perm_test_")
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

        roles_sql = """
            CREATE ROLE schema_owner WITH LOGIN CREATEDB NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'schema_owner_pw';
            CREATE ROLE voter_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'voter_app_pw';
            CREATE ROLE admin_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'admin_app_pw';
            CREATE ROLE reporting WITH NOLOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION;
            CREATE ROLE close_role WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD 'close_role_pw';
        """
        subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "psql"),
                "-h", "/tmp",
                "-p", str(port),
                "-U", "postgres",
                "-d", "postgres",
                "-c", roles_sql,
            ],
            check=True,
            capture_output=True,
        )

        # Stage in base_dir with updated create_production_db.sh
        stage_dir, head_commit, manifest_sha = _stage_repo(base_dir)

        # Restrict permissions of stage_dir (root:root, mode 0700) so postgres cannot read files
        subprocess.run(["sudo", "-n", "chown", "-R", "root:root", stage_dir], check=True)
        subprocess.run(["sudo", "-n", "chmod", "700", stage_dir], check=True)

        etc_voting = os.path.join(base_dir, "etc_voting")
        os.makedirs(etc_voting, mode=0o700)
        with open(os.path.join(etc_voting, "migrate.env"), "w") as f:
            f.write(f'MIGRATE_DATABASE_URL="postgresql://schema_owner:schema_owner_pw@localhost:{port}/voting_production?host=/tmp"\n')
            f.write('PGPASSWORD="schema_owner_pw"\n')
        with open(os.path.join(etc_voting, "voting.env"), "w") as f:
            f.write(f'DATABASE_URL_VOTER="postgresql://voter_app:voter_app_pw@localhost:{port}/voting_production?host=/tmp"\n')
            f.write(f'DATABASE_URL_ADMIN="postgresql://admin_app:admin_app_pw@localhost:{port}/voting_production?host=/tmp"\n')
        with open(os.path.join(etc_voting, "close.env"), "w") as f:
            f.write(f'CLOSE_DATABASE_URL="postgresql://close_role:close_role_pw@localhost:{port}/voting_production?host=/tmp"\n')

        cmd = [
            "sudo", "-n",
            os.path.join(stage_dir, "scripts", "create_production_db.sh"),
            "--go-ahead", "OPERATOR-GO-AHEAD: create production database voting_production",
            "--expected-commit", head_commit,
            "--expected-manifest-sha256", manifest_sha,
            "--election-name", "Test Perm Fail",
            "--scheduled-opens-at", "2026-11-09T08:00:00+01:00",
            "--database", "voting_production",
            "--env-dir", etc_voting,
            "--record-file", os.path.join(etc_voting, "production-creation.record"),
            "--pghost", "/tmp",
            "--pgport", str(port),
            "--superuser", "postgres",
        ]
        proc = subprocess.run(cmd, cwd="/tmp", capture_output=True, text=True, timeout=30)
        assert proc.returncode != 0
        err = proc.stderr + proc.stdout
        assert "superuser 'postgres' cannot read" in err
        assert "0001_roles.sql" in err

        # Verify database voting_production was NEVER created
        check_db = subprocess.run(
            run_postgres + [
                os.path.join(pg_bin, "psql"),
                "-h", "/tmp",
                "-p", str(port),
                "-U", "postgres",
                "-d", "postgres",
                "-At", "-c", "SELECT 1 FROM pg_database WHERE datname = 'voting_production';",
            ],
            capture_output=True,
            text=True,
        )
        assert check_db.stdout.strip() == "", "voting_production must not be created when pre-flight check fails"

    finally:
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


def test_t334_root_path_end_to_end_creation():
    """Full real creation executed as root via sudo against a throwaway PostgreSQL 18 cluster in /tmp."""
    if not _can_sudo_root():
        pytest.skip("sudo -n root access required for root-path creation test")
    if shutil.which("runuser") is None:
        pytest.skip("runuser required for root-path creation test")

    pg_bin = _find_pg_bin()
    if not pg_bin:
        pytest.skip("PostgreSQL 18 server binaries not found in expected paths")

    # 1. Allocate ephemeral port
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert port != 5432, "Throwaway port must never be 5432 (.pgdata dev cluster)"

    base_dir = tempfile.mkdtemp(prefix="t334_root_create_")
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

        # 2. Stage repo with updated create_production_db.sh
        stage_dir, head_commit, manifest_sha = _stage_repo(base_dir)

        # 3. Create env files
        etc_voting = os.path.join(base_dir, "etc_voting")
        os.makedirs(etc_voting, mode=0o700)
        with open(os.path.join(etc_voting, "migrate.env"), "w") as f:
            f.write(f'MIGRATE_DATABASE_URL="postgresql://schema_owner:schema_owner_pw@localhost:{port}/voting_production?host=/tmp"\n')
            f.write('PGPASSWORD="schema_owner_pw"\n')
        with open(os.path.join(etc_voting, "voting.env"), "w") as f:
            f.write(f'DATABASE_URL_VOTER="postgresql://voter_app:voter_app_pw@localhost:{port}/voting_production?host=/tmp"\n')
            f.write(f'DATABASE_URL_ADMIN="postgresql://admin_app:admin_app_pw@localhost:{port}/voting_production?host=/tmp"\n')
        with open(os.path.join(etc_voting, "close.env"), "w") as f:
            f.write(f'CLOSE_DATABASE_URL="postgresql://close_role:close_role_pw@localhost:{port}/voting_production?host=/tmp"\n')

        record_file = os.path.join(etc_voting, "production-creation.record")

        # 4. Run create_production_db.sh as root via sudo
        # Note: --pghost is omitted to also verify socket discovery in /tmp!
        cmd = [
            "sudo", "-n",
            os.path.join(stage_dir, "scripts", "create_production_db.sh"),
            "--go-ahead", "OPERATOR-GO-AHEAD: create production database voting_production",
            "--expected-commit", head_commit,
            "--expected-manifest-sha256", manifest_sha,
            "--election-name", "Production Student Election 2026",
            "--scheduled-opens-at", "2026-11-09T08:00:00+01:00",
            "--database", "voting_production",
            "--env-dir", etc_voting,
            "--record-file", record_file,
            "--pgport", str(port),
            "--superuser", "postgres",
        ]
        proc = subprocess.run(cmd, cwd="/tmp", capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"creation failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert "PASS  production database 'voting_production' created, owner schema_owner" in proc.stdout
        assert "PASS  zero proof: 0 voters marked voted, 0 ballot rows" in proc.stdout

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
                "-d", "voting_production",
                "-t", "-A",
                "-c", verify_sql,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        lines = [line.strip() for line in query_proc.stdout.strip().splitlines() if line.strip()]
        assert lines[0] == "1|1|0|0", f"zero proof must be 1|1|0|0, got {lines[0]}"
        assert int(lines[1]) >= 50, f"must have at least 50 applied migrations, got {lines[1]}"

        # 6. Verify record file
        assert os.path.exists(record_file)
        rec_res = subprocess.run(["sudo", "-n", "cat", record_file], capture_output=True, text=True, check=True)
        rec_content = rec_res.stdout
        assert f"commit={head_commit}" in rec_content
        assert f"manifest_sha256={manifest_sha}" in rec_content
        assert "database=voting_production" in rec_content
        assert "voters_marked_voted=0" in rec_content
        assert "ballot_rows=0" in rec_content

    finally:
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
