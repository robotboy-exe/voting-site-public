"""T167: scripts/create_production_db.sh refuses to act without the operator's go-ahead.

None of these tests connects to any database. A fake `psql` on PATH records every
invocation, so "nothing was touched" is proved by the log never being written.
The positions, candidates and election name used here are synthetic.
"""
import os
import re
import shutil
import subprocess

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "create_production_db.sh")
DOC = os.path.join(REPO_ROOT, "docs", "production-cutover.md")
PHRASE = "OPERATOR-GO-AHEAD: create production database voting_production"
COMMIT_RE = "0" * 40
MANIFEST_RE = "0" * 64

SHIM = r"""#!/usr/bin/env bash
echo "$*" >> "$SHIM_LOG"
case "$*" in
  *"FROM pg_database"*) [ "${SHIM_DB_EXISTS:-0}" = "1" ] && echo 1 ;;
  *"FROM pg_roles"*)
    if [ -n "${SHIM_ROLES_OUTPUT:-}" ]; then
      printf '%s\n' "${SHIM_ROLES_OUTPUT}"
    else
      cat <<'EOF'
admin_app|t|f|f|f|f|f
close_role|t|f|f|f|f|f
reporting|f|f|f|f|f|f
schema_owner|t|f|t|f|f|f
voter_app|t|f|f|f|f|f
EOF
    fi
    ;;
esac
exit 0
"""


@pytest.fixture
def shim(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    psql = bindir / "psql"
    psql.write_text(SHIM)
    psql.chmod(0o755)
    log = tmp_path / "psql.log"
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["SHIM_LOG"] = str(log)
    return env, log


def run(args, env, script=SCRIPT, cwd=REPO_ROOT):
    return subprocess.run([script, *args], cwd=cwd, env=env, capture_output=True, text=True)


def test_script_is_valid_bash_and_executable():
    assert os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", SCRIPT]).returncode == 0


def test_refuses_without_go_ahead(shim):
    env, log = shim
    proc = run([], env)
    assert proc.returncode == 4
    assert "REFUSED" in proc.stderr and "go-ahead" in proc.stderr
    assert not log.exists(), "psql must never be called without the go-ahead"


@pytest.mark.parametrize(
    "phrase",
    [
        "yes",
        "OPERATOR-GO-AHEAD: create production database voting_prod",
        PHRASE.lower(),
        PHRASE + " ",
    ],
)
def test_refuses_wrong_go_ahead(shim, phrase):
    env, log = shim
    proc = run(["--go-ahead", phrase], env)
    assert proc.returncode == 4
    assert "REFUSED" in proc.stderr
    assert not log.exists()


@pytest.mark.parametrize(
    "name",
    ["voting_dev", "voting_test", "voting_probe", "voting_scratch_snapshot", "postgres", "template0", "votingx"],
)
def test_refuses_test_and_internal_database_names_even_with_go_ahead(shim, name):
    env, log = shim
    proc = run(["--database", name, "--go-ahead", f"OPERATOR-GO-AHEAD: create production database {name}"], env)
    assert proc.returncode == 2
    assert "not a production database name" in proc.stderr
    assert not log.exists()


def test_dry_run_prints_plan_and_touches_nothing(shim, tmp_path):
    env, log = shim
    record = tmp_path / "rec"
    proc = run(["--dry-run", "--record-file", str(record)], env)
    assert proc.returncode == 0
    assert "DRY RUN" in proc.stdout and PHRASE in proc.stdout
    assert not log.exists()
    assert not record.exists()


def test_go_ahead_alone_is_not_enough_missing_inputs(shim):
    env, log = shim
    proc = run(["--go-ahead", PHRASE], env)
    assert proc.returncode == 1
    assert "--expected-commit" in proc.stderr
    assert not log.exists()


def test_wrong_commit_stops_before_any_connection(shim, tmp_path):
    env, log = shim
    proc = run(
        [
            "--go-ahead", PHRASE,
            "--expected-commit", COMMIT_RE,
            "--expected-manifest-sha256", MANIFEST_RE,
            "--election-name", "Synthetic Test Election",
            "--scheduled-opens-at", "2026-01-01T09:00:00+01",
            "--env-dir", str(tmp_path / "etc"),
        ],
        env,
    )
    assert proc.returncode == 1
    assert not log.exists()


# ---- hermetic mini repo: exercises the post-go-ahead refusals ----------------------

def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def mini(tmp_path, shim):
    env, log = shim
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "db" / "migrations").mkdir(parents=True)
    (root / "db" / "bootstrap").mkdir(parents=True)
    for name in ("create_production_db.sh", "pg_conn.sh", "check_migration_fingerprints.sh"):
        shutil.copy(os.path.join(REPO_ROOT, "scripts", name), root / "scripts" / name)
    (root / "db" / "migrations" / "0001_synthetic.sql").write_text("SELECT 1;\n")
    (root / "db" / "bootstrap" / "0001_roles.sql").write_text("SELECT 1;\n")
    (root / "db" / "bootstrap" / "0002_extension_function_privileges.sql").write_text("SELECT 1;\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "synthetic")
    commit = _git(root, "rev-parse", "HEAD")
    out = subprocess.run(
        [str(root / "scripts" / "check_migration_fingerprints.sh"), "--no-compare", "--no-write"],
        cwd=root, capture_output=True, text=True, check=True,
    ).stdout
    manifest = re.search(r"manifest_sha256=([0-9a-f]{64})", out).group(1)
    etc = tmp_path / "etc"
    etc.mkdir()
    pw = "pw-not-a-secret"
    (etc / "migrate.env").write_text(f"MIGRATE_DATABASE_URL=postgresql://schema_owner:{pw}@localhost/voting_production\n")
    (etc / "voting.env").write_text(
        f"DATABASE_URL_VOTER=postgresql://voter_app:{pw}@localhost/voting_production\n"
        f"DATABASE_URL_ADMIN=postgresql://admin_app:{pw}@localhost/voting_production\n"
    )
    (etc / "close.env").write_text(f"CLOSE_DATABASE_URL=postgresql://close_role:{pw}@localhost/voting_production\n")
    args = [
        "--go-ahead", PHRASE,
        "--expected-commit", commit,
        "--expected-manifest-sha256", manifest,
        "--election-name", "Synthetic Test Election",
        "--scheduled-opens-at", "2026-01-01T09:00:00+01",
        "--env-dir", str(etc),
    ]
    return root, etc, args, env, log, pw


def test_existing_database_is_refused_and_never_dropped(mini):
    root, etc, args, env, log, _ = mini
    env = dict(env, SHIM_DB_EXISTS="1")
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 3
    assert "already exists" in proc.stderr and "the operator" in proc.stderr
    calls = log.read_text()
    assert "FROM pg_database" in calls
    assert not re.search(r"\b(create|drop|alter|truncate)\b", calls, re.I)


def test_existing_record_file_is_refused_before_any_connection(mini):
    root, etc, args, env, log, _ = mini
    (etc / "production-creation.record").write_text("database=voting_production\n")
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 3
    assert not log.exists()


def test_service_target_on_a_test_database_is_refused_without_leaking_the_secret(mini):
    root, etc, args, env, log, pw = mini
    (etc / "voting.env").write_text(
        f"DATABASE_URL_VOTER=postgresql://voter_app:{pw}@localhost/voting_dev\n"
        f"DATABASE_URL_ADMIN=postgresql://admin_app:{pw}@localhost/voting_production\n"
    )
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 1
    assert "DATABASE_URL_VOTER" in proc.stderr
    assert pw not in proc.stdout + proc.stderr
    assert not log.exists()


def test_dirty_tree_is_refused(mini):
    root, etc, args, env, log, _ = mini
    (root / "stray.txt").write_text("x")
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 1
    assert "not clean" in proc.stderr
    assert not log.exists()


def test_unapproved_migration_manifest_is_refused(mini):
    root, etc, args, env, log, _ = mini
    args[args.index("--expected-manifest-sha256") + 1] = "f" * 64
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 1
    assert "manifest" in proc.stderr
    assert not log.exists()


# ---- static guards ------------------------------------------------------------------

def test_script_has_no_destructive_statement_and_never_names_test_databases():
    text = open(SCRIPT, encoding="utf-8").read()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    # SQL keywords in upper case only; the refusal messages are prose in lower case.
    assert not re.search(r"\b(DROP|TRUNCATE|DELETE\s+FROM)\b", code)
    assert "ALTER ROLE" not in code and "CREATE ROLE" not in code
    for forbidden in ("voting_dev", "voting_probe", "voting_test", "voting_scratch"):
        assert forbidden not in code


def test_runbook_exists_and_states_the_gates():
    text = open(DOC, encoding="utf-8").read()
    assert PHRASE in text
    for needle in ("--dry-run", "exit 3", "separate", "zero", "PROGRESS.md", "T245"):
        assert needle in text, needle


# ---- T318 / T319 extensions ---------------------------------------------------------

def test_dry_run_plan_mentions_extension_privileges_and_roles(shim, tmp_path):
    env, log = shim
    proc = run(["--dry-run"], env)
    assert proc.returncode == 0
    assert "0001_roles.sql and db/bootstrap/0002_extension_function_privileges.sql" in proc.stdout


def test_role_attribute_mismatch_is_refused(mini):
    root, etc, args, env, log, _ = mini
    # Simulate reporting having rolcanlogin=t (violating least-privilege matrix)
    tampered_roles = (
        "admin_app|t|f|f|f|f|f\n"
        "close_role|t|f|f|f|f|f\n"
        "reporting|t|f|f|f|f|f\n"
        "schema_owner|t|f|t|f|f|f\n"
        "voter_app|t|f|f|f|f|f"
    )
    env = dict(env, SHIM_ROLES_OUTPUT=tampered_roles)
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 1
    assert "cluster role attributes must match least-privilege matrix" in proc.stderr
    assert "Expected:" in proc.stderr
    assert "Got:" in proc.stderr


def test_missing_role_is_refused(mini):
    root, etc, args, env, log, _ = mini
    # Simulate missing schema_owner
    missing_roles = (
        "admin_app|t|f|f|f|f|f\n"
        "close_role|t|f|f|f|f|f\n"
        "reporting|f|f|f|f|f|f\n"
        "voter_app|t|f|f|f|f|f"
    )
    env = dict(env, SHIM_ROLES_OUTPUT=missing_roles)
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    assert proc.returncode == 1
    assert "cluster role attributes must match least-privilege matrix" in proc.stderr


def test_bootstrap_runs_both_role_and_privilege_files(mini):
    root, etc, args, env, log, _ = mini
    # When preflight checks pass, script proceeds to create and bootstrap
    proc = run(args, env, script=str(root / "scripts" / "create_production_db.sh"), cwd=root)
    calls = log.read_text()
    assert "0001_roles.sql" in calls
    assert "0002_extension_function_privileges.sql" in calls
    # 0001_roles.sql must run before 0002_extension_function_privileges.sql
    pos1 = calls.index("0001_roles.sql")
    pos2 = calls.index("0002_extension_function_privileges.sql")
    assert pos1 < pos2


def test_candidate_images_ignored_in_gitignore():
    candidate_file = os.path.join(REPO_ROOT, "app", "static", "candidates", "test_candidate_fixture.webp")
    os.makedirs(os.path.dirname(candidate_file), exist_ok=True)
    try:
        with open(candidate_file, "wb") as f:
            f.write(b"RIFFtestWEBP")
        res = subprocess.run(["git", "status", "--porcelain", "app/static/candidates"], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
        assert res.stdout.strip() == "", "candidate picture was not ignored by .gitignore"
    finally:
        if os.path.exists(candidate_file):
            os.remove(candidate_file)
