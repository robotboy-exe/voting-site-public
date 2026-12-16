"""T269: scripts/push_backup_to_standby.sh.

Hermetic: no network, no root, no /etc. `ssh` and `rsync` are stub programs on PATH (named by the
RSYNC and SSH overrides). The rsync stub copies into a local "remote" directory, honours
--dry-run/--checksum/--itemize-changes the way the script uses them, and runs the `-e` command
once so the ssh stub records the options the script chose. Nothing here touches a server.
"""

import os
import shutil
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "push_backup_to_standby.sh"

# A binary GnuPG symmetric message starts with the SKESK packet header 0xc3 (or 0x8c).
ENCRYPTED = b"\xc3\x0d\x04\x09\x03\x02" + b"\x00" * 200
PLAIN_SQL = b"-- PostgreSQL database dump\nCREATE TABLE voter (matric text);\n"

RSYNC_STUB = textwrap.dedent(
    '''\
    #!/usr/bin/env python3
    import os, shutil, subprocess, sys
    args = sys.argv[1:]
    log = os.environ["STUB_LOG"]
    with open(log, "a") as f:
        f.write("RSYNC " + " ".join(args) + "\\n")
    if os.environ.get("STUB_RSYNC_FAIL") == "1":
        sys.exit(23)
    rsh = None
    rest = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-e":
            rsh = args[i + 1]; i += 2; continue
        rest.append(a); i += 1
    dry = "--dry-run" in rest
    checksum = "--checksum" in rest
    pos = rest[rest.index("--") + 1:]
    src, dest = pos
    # run the ssh command once, as rsync would, so the ssh stub logs its options
    subprocess.run(rsh + " stub-host true", shell=True, check=False)
    remote_dir = os.environ["STUB_REMOTE_DIR"]
    target = os.path.join(remote_dir, os.path.basename(src))
    if dry:
        if os.path.exists(target) and (not checksum or open(src, "rb").read() == open(target, "rb").read()):
            sys.exit(0)
        print(">f.st...... " + os.path.basename(src))
        sys.exit(0)
    if os.environ.get("STUB_CORRUPT") == "1":
        open(target, "wb").write(b"\\x00corrupt")
    elif not os.path.exists(target) or open(src, "rb").read() != open(target, "rb").read():
        shutil.copyfile(src, target)
    os.chmod(target, 0o600)
    '''
)

SSH_STUB = textwrap.dedent(
    '''\
    #!/usr/bin/env python3
    import os, sys
    with open(os.environ["STUB_LOG"], "a") as f:
        f.write("SSH " + " ".join(sys.argv[1:]) + "\\n")
    '''
)


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("rsync", RSYNC_STUB), ("ssh", SSH_STUB)):
        p = bin_dir / name
        p.write_text(body)
        p.chmod(0o755)
    backups = tmp_path / "backups"
    backups.mkdir()
    remote = tmp_path / "remote"
    remote.mkdir()
    key = tmp_path / "standby_key"
    key.write_text("not a real key\n")
    key.chmod(0o600)
    known = tmp_path / "known_hosts"
    known.write_text("standby.example ssh-ed25519 AAAAfake\n")
    envfile = tmp_path / "standby.env"
    envfile.write_text(
        f"STANDBY_HOST='standby.example'\nSTANDBY_USER='voting-push'\n"
        f"STANDBY_SSH_KEY='{key}'\nSTANDBY_KNOWN_HOSTS='{known}'\nSTANDBY_DEST_DIR='/srv/standby'\n"
    )
    envfile.chmod(0o600)
    log = tmp_path / "calls.log"
    return {
        "tmp": tmp_path, "bin": bin_dir, "backups": backups, "remote": remote, "key": key,
        "known": known, "envfile": envfile, "log": log,
    }


def run(env, *args, extra=None):
    e = {
        **os.environ,
        "PUSH_ENV_FILE": str(env["envfile"]),
        "BACKUP_DIR": str(env["backups"]),
        "PUSH_LOCK_FILE": str(env["tmp"] / "push.lock"),
        "RSYNC": str(env["bin"] / "rsync"),
        "SSH": str(env["bin"] / "ssh"),
        "STUB_LOG": str(env["log"]),
        "STUB_REMOTE_DIR": str(env["remote"]),
    }
    e.update(extra or {})
    return subprocess.run([str(SCRIPT), *args], capture_output=True, text=True, env=e)


def put(env, name, data=ENCRYPTED):
    p = env["backups"] / name
    p.write_bytes(data)
    return p


def calls(env):
    return env["log"].read_text().splitlines() if env["log"].exists() else []


def test_script_is_executable_and_syntax_clean():
    assert os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


def test_pushes_only_the_newest_encrypted_backup(env):
    put(env, "20261109T021500Z.sql.gpg", ENCRYPTED + b"old")
    put(env, "20261109T101000Z.sql.gpg", ENCRYPTED + b"new")
    put(env, "20261108T230000Z.sql.gpg", ENCRYPTED + b"older")
    r = run(env)
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in env["remote"].iterdir()) == ["20261109T101000Z.sql.gpg"]
    assert (env["remote"] / "20261109T101000Z.sql.gpg").read_bytes() == ENCRYPTED + b"new"
    assert "pushed and verified 20261109T101000Z.sql.gpg" in r.stderr


def test_ignores_temp_files_and_foreign_names(env):
    put(env, "20261109T021500Z.sql.gpg")
    put(env, ".20261109T999999Z.sql.gpg.tmp")
    put(env, "20261109T999999Z.sql")  # plaintext name, newer
    put(env, "notes.txt")
    assert run(env).returncode == 0
    assert [p.name for p in env["remote"].iterdir()] == ["20261109T021500Z.sql.gpg"]


def test_refuses_a_plaintext_file_even_with_a_backup_name(env):
    put(env, "20261109T021500Z.sql.gpg", PLAIN_SQL)
    r = run(env)
    assert r.returncode == 3
    assert "REFUSED" in r.stderr
    assert calls(env) == []
    assert list(env["remote"].iterdir()) == []


def test_refuses_armoured_text(env):
    put(env, "20261109T021500Z.sql.gpg", b"-----BEGIN PGP MESSAGE-----\nabc\n-----END PGP MESSAGE-----\n")
    assert run(env).returncode == 3
    assert calls(env) == []


def test_empty_file_is_an_error_not_a_push(env):
    put(env, "20261109T021500Z.sql.gpg", b"")
    r = run(env)
    assert r.returncode == 1
    assert calls(env) == []


def test_newest_file_decides_even_when_an_older_one_is_fine(env):
    put(env, "20261109T021500Z.sql.gpg")
    put(env, "20261109T101000Z.sql.gpg", PLAIN_SQL)
    assert run(env).returncode == 3
    assert list(env["remote"].iterdir()) == []


def test_old_gpg_header_0x8c_is_accepted(env):
    put(env, "20261109T021500Z.sql.gpg", b"\x8c\x0d\x04\x09" + b"\x00" * 50)
    assert run(env).returncode == 0


def test_no_backup_is_an_error(env):
    r = run(env)
    assert r.returncode == 1
    assert "no backup file" in r.stderr


def test_missing_backup_dir_is_an_error(env):
    shutil.rmtree(env["backups"])
    assert run(env).returncode == 1


def test_second_run_is_a_no_op_and_succeeds(env):
    p = put(env, "20261109T021500Z.sql.gpg")
    assert run(env).returncode == 0
    target = env["remote"] / p.name
    mtime = target.stat().st_mtime_ns
    r = run(env)
    assert r.returncode == 0, r.stderr
    assert target.stat().st_mtime_ns == mtime
    assert target.read_bytes() == p.read_bytes()


def test_partial_old_copy_is_repaired_by_rerun(env):
    p = put(env, "20261109T021500Z.sql.gpg")
    (env["remote"] / p.name).write_bytes(b"short")
    assert run(env).returncode == 0
    assert (env["remote"] / p.name).read_bytes() == p.read_bytes()


def test_verification_failure_is_reported(env):
    put(env, "20261109T021500Z.sql.gpg")
    r = run(env, extra={"STUB_CORRUPT": "1"})
    assert r.returncode == 1
    assert "verification failed" in r.stderr


def test_rsync_failure_is_reported(env):
    put(env, "20261109T021500Z.sql.gpg")
    r = run(env, extra={"STUB_RSYNC_FAIL": "1"})
    assert r.returncode == 1
    assert "was not confirmed" in r.stderr


def test_dry_run_makes_no_connection_and_sends_nothing(env):
    put(env, "20261109T021500Z.sql.gpg")
    r = run(env, "--dry-run")
    assert r.returncode == 0
    assert "dry run: would push 20261109T021500Z.sql.gpg" in r.stderr
    assert calls(env) == []
    assert list(env["remote"].iterdir()) == []


def test_dry_run_still_refuses_plaintext(env):
    put(env, "20261109T021500Z.sql.gpg", PLAIN_SQL)
    assert run(env, "--dry-run").returncode == 3


def test_usage_errors(env):
    assert run(env, "--go").returncode == 2
    assert run(env, "--dry-run", "x").returncode == 2


def test_ssh_options_are_strict_and_use_the_env_file_key(env):
    put(env, "20261109T021500Z.sql.gpg")
    assert run(env).returncode == 0
    ssh_lines = [c for c in calls(env) if c.startswith("SSH ")]
    assert ssh_lines, "the ssh stub was never invoked through rsync -e"
    line = ssh_lines[0]
    assert f"-i {env['key']}" in line
    assert "IdentitiesOnly=yes" in line
    assert "BatchMode=yes" in line
    assert "StrictHostKeyChecking=yes" in line
    assert f"UserKnownHostsFile={env['known']}" in line
    assert "ConnectTimeout=20" in line


def test_rsync_arguments_never_delete_and_name_one_file(env):
    p = put(env, "20261109T021500Z.sql.gpg")
    assert run(env).returncode == 0
    rsync_lines = [c for c in calls(env) if c.startswith("RSYNC ")]
    assert len(rsync_lines) == 2  # the transfer and the checksum verification
    for line in rsync_lines:
        assert "--delete" not in line
        assert "--chmod=F600" in line
        assert f"-- {p} voting-push@standby.example:/srv/standby/" in line
    assert "--dry-run --checksum" in rsync_lines[1]


def test_no_secret_or_key_content_in_output_or_calls(env):
    put(env, "20261109T021500Z.sql.gpg")
    r = run(env)
    everything = r.stdout + r.stderr + "\n".join(calls(env))
    assert "not a real key" not in everything
    assert "AAAAfake" not in everything


def test_env_file_must_be_private(env):
    put(env, "20261109T021500Z.sql.gpg")
    env["envfile"].chmod(0o644)
    r = run(env)
    assert r.returncode == 1 and "mode 0600" in r.stderr
    assert calls(env) == []


def test_key_must_be_private(env):
    put(env, "20261109T021500Z.sql.gpg")
    env["key"].chmod(0o640)
    r = run(env)
    assert r.returncode == 1 and "SSH key" in r.stderr


def test_missing_env_file(env):
    env["envfile"].unlink()
    assert run(env).returncode == 1


def test_known_hosts_is_required(env):
    put(env, "20261109T021500Z.sql.gpg")
    env["known"].unlink()
    r = run(env)
    assert r.returncode == 1 and "pinned" in r.stderr


@pytest.mark.parametrize(
    "line",
    [
        "STANDBY_HOST='-oProxyCommand=evil'",
        "STANDBY_HOST='a b'",
        "STANDBY_USER='Bad User'",
        "STANDBY_DEST_DIR='relative/dir'",
        "STANDBY_DEST_DIR='/srv/a b'",
        "STANDBY_DEST_DIR='/srv/$(id)'",
        "STANDBY_SSH_PORT='22;id'",
    ],
)
def test_bad_values_are_rejected_before_any_call(env, line):
    put(env, "20261109T021500Z.sql.gpg")
    with open(env["envfile"], "a") as f:
        f.write(line + "\n")
    r = run(env)
    assert r.returncode == 1
    assert calls(env) == []


def test_key_path_with_space_is_rejected(env):
    put(env, "20261109T021500Z.sql.gpg")
    spaced = env["tmp"] / "key dir"
    spaced.mkdir()
    k = spaced / "k"
    k.write_text("x")
    k.chmod(0o600)
    with open(env["envfile"], "a") as f:
        f.write(f"STANDBY_SSH_KEY='{k}'\n")
    assert run(env).returncode == 1
    assert calls(env) == []


def test_dot_dest_dir_for_forced_directory_keys(env):
    put(env, "20261109T021500Z.sql.gpg")
    with open(env["envfile"], "a") as f:
        f.write("STANDBY_DEST_DIR='.'\n")
    assert run(env).returncode == 0
    assert any("voting-push@standby.example:." in c for c in calls(env))


def test_concurrent_run_is_skipped_not_failed(env):
    put(env, "20261109T021500Z.sql.gpg")
    lock = env["tmp"] / "push.lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "5"])
    try:
        time.sleep(0.3)
        r = run(env)
        assert r.returncode == 0
        assert "skipped" in r.stderr
        assert calls(env) == []
    finally:
        holder.kill()
        holder.wait()


@pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg not available (NOT VERIFIED)")
def test_real_gpg_symmetric_output_passes_the_encryption_check(env):
    plain = env["tmp"] / "plain.sql"
    plain.write_bytes(PLAIN_SQL)
    home = env["tmp"] / "gnupg"
    home.mkdir(mode=0o700)
    out = env["backups"] / "20261109T021500Z.sql.gpg"
    r = subprocess.run(
        ["gpg", "--batch", "--yes", "--quiet", "--pinentry-mode", "loopback", "--passphrase",
         "test-only-passphrase-123", "--symmetric", "--cipher-algo", "AES256", "--output", str(out), str(plain)],
        env={**os.environ, "GNUPGHOME": str(home)}, capture_output=True,
    )
    assert r.returncode == 0, r.stderr
    assert run(env).returncode == 0
    assert (env["remote"] / out.name).read_bytes() == out.read_bytes()
