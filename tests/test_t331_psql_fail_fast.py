"""T331: rehearsal-reset scripts must fail fast instead of prompting for a password.

Evidence: rebuild_test_db.sh run as root over ssh with stdin open hung for 40+ minutes on
`psql -h localhost -p 5432 -d postgres -c ""`: libpq prompted for a password (stderr went
to /dev/null) and read the answer from an open pipe that never delivered EOF.
"""
import os
import re
import shutil
import socket
import subprocess
import tempfile

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPTS = {name: os.path.join(REPO_ROOT, "scripts", name) for name in ("rebuild_test_db.sh", "bootstrap_db.sh")}
PG_BIN = os.environ.get("T331_PG_BIN", "/opt/pg18/bin")
CLIENTS = re.compile(r"\b(psql|dropdb|createdb)\b")
CLEARED = ("TEST_PGHOST", "TEST_SUPERUSER", "TEST_PGPORT", "PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE")


def _code_lines(path):
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if line.lstrip().startswith("#"):
                continue
            yield number, line


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_every_connecting_client_call_has_no_password_prompt_flag(name):
    """Every psql, dropdb or createdb call carrying -h or -U also carries -w."""
    offenders = []
    for number, line in _code_lines(SCRIPTS[name]):
        if CLIENTS.search(line) and re.search(r"\s-[hU]\s", line) and not re.search(r"\s-w\s", line):
            offenders.append(f"{name}:{number}: {line.strip()}")
    assert not offenders, "client calls without -w:\n" + "\n".join(offenders)


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_tcp_and_superuser_probes_close_stdin(name):
    """Every `-c ""` reachability probe redirects stdin from /dev/null; TCP probes bound the connect."""
    probes = [(n, l) for n, l in _code_lines(SCRIPTS[name]) if '-c ""' in l and CLIENTS.search(l)]
    assert len(probes) >= 3
    for number, line in probes:
        assert "</dev/null" in line, f"{name}:{number} probe does not close stdin"
        if "-h localhost" in line:
            assert "PGCONNECT_TIMEOUT=5" in line, f"{name}:{number} TCP probe has no connect timeout"


def test_create_production_db_has_fail_fast_flag():
    """T334 hardens create_production_db.sh with -w (superseding T331's unchanged assertion)."""
    text = open(os.path.join(REPO_ROOT, "scripts", "create_production_db.sh"), encoding="utf-8").read()
    assert 'psql -w' in text


@pytest.fixture
def scram_cluster():
    initdb = os.path.join(PG_BIN, "initdb")
    if not os.path.exists(initdb):
        pytest.skip(f"PostgreSQL server binaries not found in {PG_BIN} (NOT VERIFIED)")
    root = os.getuid() == 0
    if root and shutil.which("runuser") is None:
        pytest.skip("runuser not available (NOT VERIFIED)")
    base = tempfile.mkdtemp(prefix="t331_")
    os.chmod(base, 0o755)
    if root:
        subprocess.run(["chown", "postgres", base], check=True)
    run_as = ["runuser", "-u", "postgres", "--"] if root else []
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    pwfile = os.path.join(base, "pw")
    with open(pwfile, "w") as handle:
        handle.write("throwaway\n")
    os.chmod(pwfile, 0o644)
    data = os.path.join(base, "data")
    try:
        subprocess.run(run_as + [initdb, "-D", data, "-A", "scram-sha-256", f"--pwfile={pwfile}", "-U", "postgres"],
                       check=True, capture_output=True)
        os.unlink(pwfile)
        subprocess.run(run_as + [os.path.join(PG_BIN, "pg_ctl"), "-D", data, "-l", os.path.join(base, "log"), "-w",
                                 "-o", f"-p {port} -k /tmp -c listen_addresses=localhost", "start"],
                       check=True, capture_output=True)
        yield port
    finally:
        subprocess.run(run_as + [os.path.join(PG_BIN, "pg_ctl"), "-D", data, "-m", "immediate", "-w", "stop"],
                       capture_output=True)
        shutil.rmtree(base, ignore_errors=True)


def test_rebuild_test_db_exits_within_15s_with_stdin_held_open(scram_cluster):
    """Password-requiring cluster, no password, stdin an open pipe: the script must not hang."""
    env = {k: v for k, v in os.environ.items() if k not in CLEARED}
    env["TEST_PGPORT"] = str(scram_cluster)
    proc = subprocess.Popen([SCRIPTS["rebuild_test_db.sh"], "--confirm", "voting_test"], env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("rebuild_test_db.sh hung for more than 15 s waiting for a password prompt")
    finally:
        proc.stdin.close()
        proc.stdout.close()
    assert proc.returncode != 0
