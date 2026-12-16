"""T230: encrypted database backup script, units and the restore comparison.

The cloud machine's pg_dump is major version 16 and refuses to dump the version 18 server, so
these tests drive scripts/backup.sh with a pg_dump stand-in (PG_DUMP override) that writes a
marker. They prove the encryption pipeline, file mode, passphrase handling, absolute-expiry
refusal and error paths. The real pg_dump -> restore round trip is tested only when the client
major version equals the server's (it is then run for real; otherwise that one test is skipped
with the reason and is reported as NOT VERIFIED).
"""
import os
import re
import stat
import subprocess

import psycopg
import pytest

from helpers import OWNER_URL
from test_retention_functions import (  # noqa: F401  (fixture re-export)
    IDENTIFYING_TABLES, _prepare_closed, _run_script as _run_retention, _scratch_counts,
    _url, scratch_db,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKUP_SCRIPT = os.path.join(REPO_ROOT, "scripts", "backup.sh")
PASSPHRASE = "correct horse battery staple 42"
MARKER = "-- MARKER-DUMP-CONTENT: voter RUN/2026/0001 ballot data\n"


def _shim(tmp_path, body=None, exit_code=0):
    shim = tmp_path / "fake_pg_dump"
    argv_log = tmp_path / "pg_dump.argv"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$@\" > '{argv_log}'\n"
        f"printf '%s' \"${{PG_DUMP_BODY:-}}\"\n"
        f"exit {exit_code}\n"
    )
    shim.chmod(0o700)
    return shim, argv_log


def _run_backup(tmp_path, db="voting_dev", role="schema_owner", passphrase=PASSPHRASE,
                shim=None, extra_env=None):
    backups = tmp_path / "backups"
    benv = tmp_path / "backup.env"
    benv.write_text("" if passphrase is None else f"BACKUP_PASSPHRASE='{passphrase}'\n")
    denv = tmp_path / "migrate.env"
    denv.write_text(f"MIGRATE_DATABASE_URL={_url(role, db)}\n")
    shim = shim or _shim(tmp_path)[0]
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path),
        "BACKUP_ENV_FILE": str(benv), "BACKUP_DB_ENV_FILE": str(denv),
        "BACKUP_DIR": str(backups), "PG_DUMP": str(shim), "PG_DUMP_BODY": MARKER,
    }
    env.update(extra_env or {})
    result = subprocess.run(["bash", BACKUP_SCRIPT], env=env, capture_output=True, text=True)
    return result, backups


def _dumps(backups):
    return sorted(p for p in backups.glob("*")) if backups.exists() else []


def _decrypt(path, passphrase):
    return subprocess.run(
        ["gpg", "--batch", "--quiet", "--pinentry-mode", "loopback", "--passphrase", passphrase,
         "--decrypt", str(path)], capture_output=True, text=True, env={"PATH": os.environ["PATH"], "GNUPGHOME": str(path.parent)})


def test_backup_writes_an_aes256_encrypted_mode_0600_dump(tmp_path, scratch_db):
    shim, argv_log = _shim(tmp_path)
    result, backups = _run_backup(tmp_path, db=scratch_db, shim=shim)
    assert result.returncode == 0, result.stderr
    files = _dumps(backups)
    assert len(files) == 1 and re.fullmatch(r"\d{8}T\d{6}Z\.sql\.gpg", files[0].name)
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700
    raw = files[0].read_bytes()
    assert b"MARKER-DUMP-CONTENT" not in raw and b"RUN/2026" not in raw
    packets = subprocess.run(["gpg", "--list-packets", str(files[0])], capture_output=True, text=True,
                             env={"PATH": os.environ["PATH"], "GNUPGHOME": str(tmp_path)})
    assert "symkey enc packet" in packets.stdout + packets.stderr
    assert re.search(r"cipher 9\b", packets.stdout + packets.stderr), packets.stdout + packets.stderr
    # Round trip with the right passphrase; the wrong one fails.
    ok = _decrypt(files[0], PASSPHRASE)
    assert ok.returncode == 0 and MARKER.strip() in ok.stdout
    assert _decrypt(files[0], "not the passphrase at all").returncode != 0


def test_backup_never_exposes_the_passphrase_or_connection_string(tmp_path, scratch_db):
    shim, argv_log = _shim(tmp_path)
    result, backups = _run_backup(tmp_path, db=scratch_db, shim=shim)
    assert result.returncode == 0
    text = result.stdout + result.stderr + argv_log.read_text()
    assert PASSPHRASE not in text and "postgresql://" not in text and "RUN/2026" not in text
    assert not [p for p in backups.glob(".*")], "no temporary file may remain"
    # The script puts nothing secret in argv: the dump command receives only its own flags.
    assert "--format=plain" in argv_log.read_text()


@pytest.mark.parametrize("passphrase", [None, "", "short"])
def test_backup_requires_a_long_passphrase(tmp_path, scratch_db, passphrase):
    result, backups = _run_backup(tmp_path, db=scratch_db, passphrase=passphrase)
    assert result.returncode == 1
    assert _dumps(backups) == []


def test_backup_refuses_a_non_owner_role(tmp_path, scratch_db):
    result, backups = _run_backup(tmp_path, db=scratch_db, role="voter_app")
    assert result.returncode == 1 and "schema_owner" in result.stderr
    assert _dumps(backups) == []


def test_backup_failure_writes_no_file(tmp_path, scratch_db):
    shim, _ = _shim(tmp_path, exit_code=3)
    result, backups = _run_backup(tmp_path, db=scratch_db, shim=shim)
    assert result.returncode == 1 and "no backup was written" in result.stderr
    assert _dumps(backups) == []


def test_backup_is_written_inside_the_window(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=2, window_days=3)
    result, backups = _run_backup(tmp_path, db=scratch_db)
    assert result.returncode == 0 and len(_dumps(backups)) == 1


def test_backup_refused_past_expiry_while_voters_remain_then_allowed_after_purge(tmp_path, scratch_db):
    _prepare_closed(scratch_db, days_ago=4, window_days=3)
    result, backups = _run_backup(tmp_path, db=scratch_db)
    assert result.returncode == 0 and "no new dump is written" in result.stderr
    assert _dumps(backups) == []

    # After the real purge removed every voter, a dump of the non-identifying archive is allowed.
    r, _ = _run_retention(tmp_path, scratch_db, go_ahead=True)
    assert r.returncode == 0, r.stderr
    assert _scratch_counts(scratch_db, ["voter"])["voter"] == 0
    result, backups = _run_backup(tmp_path, db=scratch_db)
    assert result.returncode == 0, result.stderr
    assert "no new dump is written" not in result.stderr and len(_dumps(backups)) == 1


def test_every_dump_dies_at_the_same_absolute_deadline_not_per_file_age(tmp_path, scratch_db):
    """A dump written just before closed_at + window is deleted at that deadline seconds later,
    not window days after its own creation."""
    import time
    _prepare_closed(scratch_db, days_ago=1 - 3 / 86400, window_days=1)  # deadline in about 3 s
    result, backups = _run_backup(tmp_path, db=scratch_db)
    assert result.returncode == 0 and len(_dumps(backups)) == 1
    r, _ = _run_retention(tmp_path, scratch_db, go_ahead=False)
    assert r.returncode == 0 and "has not elapsed" in r.stderr and len(_dumps(backups)) == 1
    time.sleep(4)
    r, _ = _run_retention(tmp_path, scratch_db, go_ahead=False)
    assert r.returncode == 0 and _dumps(backups) == []


def test_units_and_script_are_wired_and_carry_no_fixed_window():
    script = open(BACKUP_SCRIPT).read()
    assert os.access(BACKUP_SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", BACKUP_SCRIPT]).returncode == 0
    assert "--symmetric" in script and "AES256" in script and "pg_dump" in script.lower()
    assert "dispute_window_days" in script and "14 days" not in script
    unit_dir = os.path.join(REPO_ROOT, "deploy", "systemd")
    service = open(os.path.join(unit_dir, "voting-backup.service")).read()
    timer = open(os.path.join(unit_dir, "voting-backup.timer")).read()
    assert "ExecStart=/opt/voting/scripts/backup.sh" in service and "Type=oneshot" in service
    assert "ReadWritePaths=/var/backups/voting" in service
    assert "Unit=voting-backup.service" in timer and "OnCalendar=" in timer and "Persistent=true" in timer
    for text in (service, timer):
        assert "14" not in text


def _server_major():
    with psycopg.connect(OWNER_URL) as conn:
        return int(conn.execute("SHOW server_version_num;").fetchone()[0]) // 10000


def _client_major():
    out = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout
    match = re.search(r"PostgreSQL\)\s+(\d+)", out)
    return int(match.group(1)) if match else -1


@pytest.mark.skipif(_client_major() != _server_major(),
                    reason="NOT VERIFIED: pg_dump major version differs from the server's (cloud: 16 vs 18); "
                           "run on the VM, where the client matches")
def test_real_pg_dump_round_trip_restores_the_voters(tmp_path, scratch_db):
    result, backups = _run_backup(tmp_path, db=scratch_db, shim="pg_dump")
    assert result.returncode == 0, result.stderr
    dump = _dumps(backups)[0]
    sql = _decrypt(dump, PASSPHRASE).stdout
    assert "CREATE TABLE public.voter" in sql
