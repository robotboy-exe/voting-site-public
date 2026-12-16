"""T232: deployment reshaped to the app, close, retention and backup units only.

Static checks on scripts/deploy.sh, scripts/check_env.sh and the unit files, behavioural
checks of scripts/verify_candidate_images.py with real WebP fixtures, and a behavioural run of
scripts/check_env.sh against a scratch directory (root only, because the script checks file
ownership). Nothing here installs a unit or touches /etc.
"""

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = REPO_ROOT / "scripts" / "deploy.sh"
CHECK_ENV = REPO_ROOT / "scripts" / "check_env.sh"
VERIFY = REPO_ROOT / "scripts" / "verify_candidate_images.py"
SYSTEMD = REPO_ROOT / "deploy" / "systemd"
FIXTURES = Path(__file__).parent / "fixtures" / "candidate_images"
LOSSY = (FIXTURES / "lossy_400.webp").read_bytes()

EXPECTED_UNITS = [
    "voting.service",
    "voting-close.service",
    "voting-close.timer",
    "voting-retention.service",
    "voting-retention.timer",
    "voting-backup.service",
    "voting-backup.timer",
]
EXPECTED_TIMERS = ["voting-close.timer", "voting-retention.timer", "voting-backup.timer"]


def deploy_text() -> str:
    return DEPLOY.read_text(encoding="utf-8")


def deploy_code() -> str:
    """deploy.sh without comment lines, so a forbidden word in prose does not count."""
    return "\n".join(
        line for line in deploy_text().splitlines() if not line.strip().startswith("#")
    )


def array_items(name: str) -> list:
    match = re.search(rf"^{name}=\(\n?(.*?)\n?\)", deploy_text(), re.S | re.M)
    assert match, name
    return match.group(1).split()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# deploy.sh
# ---------------------------------------------------------------------------

def test_deploy_script_is_valid_bash():
    for script in (DEPLOY, CHECK_ENV):
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_deploy_installs_exactly_the_app_close_retention_and_backup_units():
    assert array_items("UNIT_FILES") == EXPECTED_UNITS
    assert array_items("TIMER_UNITS") == EXPECTED_TIMERS
    # Every listed file exists in the repository and nothing else is installed by glob.
    for unit in EXPECTED_UNITS:
        assert (SYSTEMD / unit).is_file(), unit
    code = deploy_code()
    assert "deploy/systemd/*" not in code
    assert code.count("cp \"${REPO_ROOT}/deploy/systemd/") == 1  # the one install loop


def test_deploy_enables_the_app_and_the_three_timers_and_starts_the_timers():
    code = deploy_code()
    assert 'systemctl enable "${SERVICE_NAME}" "${TIMER_UNITS[@]}"' in code
    assert 'systemctl start "${TIMER_UNITS[@]}"' in code
    # The one-shot services are run by their timers, so they are never enabled directly.
    for oneshot in ("voting-close.service", "voting-retention.service", "voting-backup.service"):
        assert f"enable {oneshot}" not in code


def test_deploy_smoke_check_uses_healthz_and_fails_the_deploy():
    code = deploy_code()
    assert 'SMOKE_URL="http://127.0.0.1:8000/healthz"' in code
    assert "/health\"" not in code  # the old route is not the smoke target any more
    assert "SMOKE WARNING" not in code  # a failure is no longer only a warning
    smoke = code[code.index('SMOKE_URL="'):code.index("# Step 9") if "# Step 9" in code else None]
    assert 'ERROR: ${SMOKE_URL} returned' in smoke and "exit 1" in smoke
    # Each timer must be both enabled and active, or the deploy fails.
    assert "systemctl is-enabled --quiet" in smoke and "systemctl is-active --quiet" in smoke
    assert smoke.count("exit 1") >= 2


def test_deploy_order_preflight_before_install_before_restart_before_smoke_before_gate():
    text = deploy_code()
    migrate = text.index('"${REPO_ROOT}/scripts/migrate.sh"')
    ownership = text.index('chown root:voting "${VOTING_DIR}"')
    check_env = text.index('"${REPO_ROOT}/scripts/check_env.sh"')
    images = text.index("scripts/verify_candidate_images.py")
    install = text.index('cp "${REPO_ROOT}/deploy/systemd/${unit}"')
    reload_ = text.index("systemctl daemon-reload")
    restart = text.index('systemctl restart "${SERVICE_NAME}"')
    smoke = text.index("/healthz")
    gate = text.index('"${REPO_ROOT}/scripts/run_vm_test_gate.sh"')
    assert migrate < ownership < check_env < images < install < reload_ < restart < smoke < gate


def test_deploy_verifies_candidate_pictures_before_restart_and_aborts_on_failure():
    text = deploy_code()
    verify = text.index("scripts/verify_candidate_images.py")
    assert verify < text.index('systemctl restart "${SERVICE_NAME}"')
    tail = text[verify:text.index("UNIT_FILES=(")]
    assert "exit 1" in tail  # a failing verifier stops the deploy
    # The database URL is handed to the verifier inline, not exported to later steps.
    assert 'MIGRATE_DATABASE_URL="${MIGRATE_DATABASE_URL}" "${VENV_DIR}/bin/python"' in text


def test_deploy_runs_the_environment_check_and_aborts_on_failure():
    text = deploy_code()
    start = text.index('"${REPO_ROOT}/scripts/check_env.sh"')
    assert "exit 1" in text[start:text.index("scripts/verify_candidate_images.py")]


def test_deploy_never_mentions_sender_gate_sudoers_or_reporting():
    code = deploy_code()
    for forbidden in (
        "voting-send",
        "send_codes",
        "prebatch",
        "sudoers",
        "refuse_if_sender_active",
        "VOTING_CODE_HMAC_KEY",
        "GMAIL",
        "SMTP",
        "REPORTING",
    ):
        assert forbidden not in code, forbidden


def test_deploy_keeps_root_only_env_files_away_from_the_voting_account():
    text = deploy_text()
    start = text.index('for f in "${VOTING_DIR}"/*.env; do')
    loop = text[start:text.index("# Ensure log directory exists")]
    root_only = re.search(r"([\w.|]+)\)\n\s+chown root:root", loop)
    assert root_only, loop
    assert set(root_only.group(1).split("|")) == {"migrate.env", "backup.env", "bootstrap.env"}
    assert "chmod 0600" in loop and "chown root:voting" in loop and "chmod 0640" in loop


def test_deploy_still_installs_only_from_the_lock_and_is_not_reordered_past_the_gate():
    text = deploy_text()
    assert text.index("VOTING_DEPLOY_REEXECED=1") < text.index("# Step 4: Enforce root:voting")
    assert text.index('"${REPO_ROOT}/scripts/run_vm_test_gate.sh"') > text.index("# Smoke")


# ---------------------------------------------------------------------------
# Unit files
# ---------------------------------------------------------------------------

def unit(name: str) -> str:
    return (SYSTEMD / name).read_text(encoding="utf-8")


def test_voting_service_matches_the_operations_contract():
    text = unit("voting.service")
    exec_start = next(l for l in text.splitlines() if l.startswith("ExecStart="))
    assert "--workers 2" in exec_start and "--worker-class gthread" in exec_start
    assert "--threads 8" in exec_start and "--bind 127.0.0.1:8000" in exec_start
    assert "--timeout 30" in exec_start
    assert "--access-logfile" not in exec_start  # Gunicorn access log stays disabled
    env_files = [l for l in text.splitlines() if l.startswith("EnvironmentFile=")]
    assert [l.split("=", 1)[1].lstrip("-") for l in env_files] == [
        "/etc/voting/voting.env",
        "/etc/voting/admin.env",
    ]
    for forbidden in ("close.env", "backup.env", "migrate.env", "prebatch", "sudo", "reporting", "gmail"):
        assert forbidden not in text.lower(), forbidden
    assert "NoNewPrivileges=true" in text and "ProtectSystem=strict" in text


def test_scheduled_units_run_as_the_documented_accounts_and_times():
    assert "User=voting" in unit("voting-close.service")
    assert "close_election.sh" in unit("voting-close.service")
    assert "OnCalendar=*-*-* *:*:00" in unit("voting-close.timer")
    for name in ("voting-retention.service", "voting-backup.service"):
        assert "User=root" in unit(name)
    assert "OnCalendar=*-*-* 03:30:00" in unit("voting-retention.timer")
    assert "OnCalendar=*-*-* 02:15:00" in unit("voting-backup.timer")
    for name in EXPECTED_TIMERS:
        service = name.replace(".timer", ".service")
        assert f"Unit={service}" in unit(name)
        assert "WantedBy=timers.target" in unit(name)


def test_installed_unit_files_name_no_sender_gate_or_credential():
    for name in EXPECTED_UNITS:
        text = "\n".join(
            l for l in unit(name).lower().splitlines() if not l.strip().startswith("#")
        )
        for forbidden in ("voting-send", "send_codes", "prebatch", "gmail", "hmac", "sudo"):
            assert forbidden not in text, (name, forbidden)


# ---------------------------------------------------------------------------
# check_env.sh
# ---------------------------------------------------------------------------

def test_check_env_requires_the_files_the_four_units_read_and_no_dormant_credential():
    text = CHECK_ENV.read_text(encoding="utf-8")
    for needed in ("migrate.env", "voting.env", "admin.env", "close.env", "backup.env",
                   "CLOSE_DATABASE_URL", "BACKUP_PASSPHRASE", "MIGRATE_DATABASE_URL"):
        assert needed in text, needed
    for forbidden in ("REPORTING", "reporting_app", "VOTING_CODE_HMAC_KEY", "GMAIL", "SMTP", "prebatch"):
        assert forbidden not in text, forbidden
    assert re.search(r'close\.env" "root:voting" "640"', text)
    assert re.search(r'backup\.env" "root:root" "600"', text)


@pytest.mark.skipif(os.geteuid() != 0, reason="check_env.sh checks root ownership")
def test_check_env_passes_a_complete_scratch_directory_and_fails_each_defect(tmp_path):
    def write(name, body, mode, owner="root:root"):
        path = tmp_path / name
        path.write_text(body)
        os.chmod(path, mode)
        subprocess.run(["chown", owner, str(path)], check=True)

    def build():
        for f in tmp_path.iterdir():
            f.unlink()
        write("migrate.env", "MIGRATE_DATABASE_URL=postgresql://x\nPGPASSWORD=pw-migrate-secret\n", 0o600)
        write("voting.env", "SECRET_KEY=k-secret\nDATABASE_URL_VOTER=a\nDATABASE_URL_ADMIN=b\nELECTION_TIMEZONE=Africa/Lagos\n", 0o640, "root:root")
        write("admin.env", "ADMIN_PASSWORD_HASH=h\nADMIN_TOTP_SECRET=t\n", 0o640, "root:root")
        write("close.env", "CLOSE_DATABASE_URL=postgresql://close\n", 0o640, "root:root")
        write("backup.env", "BACKUP_PASSPHRASE=passphrase-secret-value\n", 0o600)

    # close.env must be root:voting; use that group only when it exists on this host.
    voting_group = subprocess.run(["getent", "group", "voting"], capture_output=True).returncode == 0

    def run():
        return subprocess.run(
            ["bash", str(CHECK_ENV)], env={**os.environ, "VOTING_DIR": str(tmp_path)},
            capture_output=True, text=True,
        )

    build()
    proc = run()
    # close.env is owned root:root here, which the script rejects unless the voting group exists.
    if voting_group:
        subprocess.run(["chown", "root:voting", str(tmp_path / "close.env")], check=True)
        proc = run()
        assert proc.returncode == 0, proc.stdout
    else:
        assert proc.returncode == 1
        assert "OWNER MISMATCH" in proc.stdout and "close.env" in proc.stdout
    # No secret value is ever printed.
    for secret in ("pw-migrate-secret", "k-secret", "passphrase-secret-value"):
        assert secret not in proc.stdout + proc.stderr

    # A missing backup.env, then a world-readable backup.env, then an empty passphrase, each fail.
    build()
    (tmp_path / "backup.env").unlink()
    assert run().returncode == 1
    build()
    os.chmod(tmp_path / "backup.env", 0o644)
    assert "MODE MISMATCH" in run().stdout
    build()
    (tmp_path / "backup.env").write_text("BACKUP_PASSPHRASE=\n")
    os.chmod(tmp_path / "backup.env", 0o600)
    assert "VARIABLE EMPTY" in run().stdout


# ---------------------------------------------------------------------------
# verify_candidate_images.py
# ---------------------------------------------------------------------------

def run_verify(static_root: Path, *extra, database_url=None):
    env = {k: v for k, v in os.environ.items() if k != "MIGRATE_DATABASE_URL"}
    if database_url is not None:
        env["MIGRATE_DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, "-I", str(VERIFY), "--static-root", str(static_root), *extra],
        capture_output=True, text=True, env=env, cwd=str(static_root),
    )


def put(root: Path, data: bytes, name=None) -> Path:
    target = root / "candidates" / f"{name or sha(data)}.webp"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def test_verifier_passes_a_valid_digest_named_webp(tmp_path):
    put(tmp_path, LOSSY)
    proc = run_verify(tmp_path, "--skip-database")
    assert proc.returncode == 0, proc.stderr
    assert "1 picture file(s) examined" in proc.stdout
    assert "400x400" in proc.stdout and "PASS" in proc.stdout
    assert sha(LOSSY) not in proc.stdout  # only a short prefix is printed


def test_verifier_passes_when_there_is_no_picture_directory(tmp_path):
    proc = run_verify(tmp_path, "--skip-database")
    assert proc.returncode == 0 and "pictures are optional" in proc.stdout


def test_verifier_rejects_a_digest_that_does_not_match_the_bytes(tmp_path):
    put(tmp_path, LOSSY, name="0" * 64)
    proc = run_verify(tmp_path, "--skip-database")
    assert proc.returncode == 1 and "digest_mismatch" in proc.stderr


def test_verifier_rejects_non_webp_bytes_under_a_matching_name(tmp_path):
    data = b"not a webp but long enough to look like a file" * 4
    put(tmp_path, data)
    proc = run_verify(tmp_path, "--skip-database")
    assert proc.returncode == 1 and "not_webp" in proc.stderr


def test_verifier_rejects_a_file_over_100_kb(tmp_path):
    body = LOSSY[8:] + b"JUNK" + (101 * 1024).to_bytes(4, "little") + b"\x00" * (101 * 1024)
    big = b"RIFF" + len(body).to_bytes(4, "little") + body
    put(tmp_path, big)
    proc = run_verify(tmp_path, "--skip-database")
    assert proc.returncode == 1 and "too_large" in proc.stderr


def test_verifier_rejects_a_file_that_is_not_digest_named(tmp_path):
    (tmp_path / "candidates").mkdir()
    (tmp_path / "candidates" / "alice.webp").write_bytes(LOSSY)
    proc = run_verify(tmp_path, "--skip-database")
    assert proc.returncode == 1 and "not a <sha256>.webp" in proc.stderr


def test_verifier_demands_the_database_unless_skipped_explicitly(tmp_path):
    put(tmp_path, LOSSY)
    proc = run_verify(tmp_path)  # no MIGRATE_DATABASE_URL, no --skip-database
    assert proc.returncode == 1 and "MIGRATE_DATABASE_URL is not set" in proc.stderr


def test_verifier_reports_an_unreachable_database_without_printing_the_url(tmp_path):
    put(tmp_path, LOSSY)
    url = "postgresql://nobody:hunter2-secret@127.0.0.1:1/none"
    proc = run_verify(tmp_path, database_url=url)
    assert proc.returncode == 1 and "could not be read" in proc.stderr
    assert "hunter2-secret" not in proc.stdout + proc.stderr


def test_verifier_reference_checks_missing_wrong_and_valid_references(tmp_path):
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import verify_candidate_images as v
    finally:
        sys.path.pop(0)
    path = put(tmp_path, LOSSY)
    good = (f"candidates/{path.name}", sha(LOSSY))
    missing = ("candidates/" + "1" * 64 + ".webp", "1" * 64)
    wrong = (f"candidates/{path.name}", "2" * 64)
    lines, problems = v.check_references([good], tmp_path)
    assert problems == [] and any("ok" in l for l in lines)
    _, problems = v.check_references([missing], tmp_path)
    assert problems and "missing_file" in problems[0]
    _, problems = v.check_references([wrong], tmp_path)
    assert problems and "filename_not_digest" in problems[0]
    _, problems = v.check_references([(None, sha(LOSSY))], tmp_path)
    assert problems and "incomplete_metadata" in problems[0]


def test_verifier_reads_only_the_two_picture_columns_of_choice():
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import verify_candidate_images as v
    finally:
        sys.path.pop(0)
    sql = v.REFERENCE_SQL.lower()
    assert sql.startswith("select image_path, image_sha256 from choice")
    for word in ("voter", "selections", "matric", "name", "insert", "update", "delete"):
        assert word not in sql


def test_verifier_reads_the_real_choice_table_in_the_scratch_database():
    """The query is valid against the migrated schema (read only, throwaway voting_dev)."""
    import psycopg

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import verify_candidate_images as v
    finally:
        sys.path.pop(0)
    url = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
    rows = v.fetch_references(url)
    assert isinstance(rows, list)
    for path, digest in rows:
        assert (path is None) == (digest is None)
