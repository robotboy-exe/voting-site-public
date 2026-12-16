"""T271: the Caddyfile has no `log` directive, so Caddy has no access logger (its default).

Caddy 2.11.7 adapts `log off` to an enabled logger named "off", which wrote request entries into the
journal. Hermetic: no network, no root, no /etc. The `caddy adapt` test runs only where a `caddy`
binary is on PATH and is skipped, with the reason, otherwise. Nothing here talks to a Caddy server.
"""

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "scripts" / "deploy.sh"
LIB = REPO / "scripts" / "lib_caddy_host.sh"
TEMPLATE = REPO / "deploy" / "Caddyfile.template"
HOST = "vote.example.edu"
LOG_LINE = re.compile(r"^\s*log(\s|\{|$)")


def _render(template=TEMPLATE):
    proc = subprocess.run(
        ["bash", "-c", f'source "{LIB}"; render_caddyfile {HOST} "{template}"'],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _directive_lines(text):
    return [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]


def test_template_has_no_log_directive():
    assert not [l for l in _directive_lines(TEMPLATE.read_text()) if LOG_LINE.match(l)]


def test_rendered_caddyfile_has_no_log_directive():
    out = _render()
    assert not [l for l in _directive_lines(out) if LOG_LINE.match(l)]
    # the rest of the site block is as before
    for needle in ("encode zstd gzip", "-Server", "reverse_proxy 127.0.0.1:8000",
                   'Strict-Transport-Security "max-age=31536000; includeSubDomains"'):
        assert needle in out


@pytest.mark.skipif(shutil.which("caddy") is None,
                    reason="caddy binary not installed here; the adapt check is NOT VERIFIED")
def test_caddy_adapt_has_no_logs_mapping(tmp_path):
    f = tmp_path / "Caddyfile"
    f.write_text(_render())
    proc = subprocess.run(["caddy", "adapt", "--config", str(f), "--adapter", "caddyfile"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    cfg = json.loads(proc.stdout)
    servers = cfg["apps"]["http"]["servers"]
    assert servers
    for name, srv in servers.items():
        assert "logs" not in srv, f"server {name} has a logs mapping"
    assert "logging" not in cfg or not cfg["logging"].get("logs")


def _check(text):
    return subprocess.run(
        ["bash", "-c", f'source "{LIB}"; check_no_log_directive "$1"', "_", text],
        capture_output=True, text=True)


@pytest.mark.parametrize("line", [
    "    log off", "    log", "    log {", "log {", "\tlog off", "    log   stdout", "    log\toff",
    "  log{",
])
def test_check_rejects_every_log_directive_form(line):
    proc = _check(f"{HOST} {{\n    encode gzip\n{line}\n}}\n")
    assert proc.returncode == 1
    assert "log directive on line 3" in proc.stderr


def test_check_does_not_echo_the_offending_line():
    proc = _check(f"{HOST} {{\n    log SENTINEL_FILE_PATH\n}}\n")
    assert proc.returncode == 1 and "SENTINEL_FILE_PATH" not in proc.stderr


@pytest.mark.parametrize("line", [
    "    # log off", "    logo", "    login_page", "    reverse_proxy 127.0.0.1:8000",
    '    header X-Log "log off"', "    respond \"log\" 200",
])
def test_check_accepts_lines_that_are_not_log_directives(line):
    proc = _check(f"{HOST} {{\n{line}\n}}\n")
    assert proc.returncode == 0, proc.stderr


def test_check_accepts_the_rendered_template():
    assert _check(_render()).returncode == 0


def test_check_rejects_the_old_template_shape():
    old = _render().replace("    encode zstd gzip\n", "    encode zstd gzip\n    log off\n")
    assert "log off" in old
    assert _check(old).returncode == 1


def test_deploy_runs_the_check_before_dns_migration_and_install():
    code = "\n".join(l for l in DEPLOY.read_text().splitlines() if not l.strip().startswith("#"))
    i = code.index("check_no_log_directive")
    assert code.index("render_caddyfile") < i < code.index("check_host_resolves")
    assert i < code.index("scripts/migrate.sh") < code.index("apply_caddyfile")


def _step_1b():
    """The real text of deploy.sh from the VOTING_URL step through the DNS check."""
    text = DEPLOY.read_text()
    start = text.index('echo "==> Checking VOTING_URL')
    end_marker = 'check_host_resolves "${VOTING_HOST}" || exit 1'
    return text[start:text.index(end_marker) + len(end_marker)]


def _run_step_1b(tmp_path, template):
    env_dir = tmp_path / "etc_voting"
    env_dir.mkdir()
    (env_dir / "voting.env").write_text(f"VOTING_URL=https://{HOST}\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    getent = bindir / "getent"
    getent.write_text("#!/usr/bin/env bash\nprintf '203.0.113.7 STREAM x\\n'\n")
    getent.chmod(getent.stat().st_mode | stat.S_IXUSR)
    harness = (
        "set -euo pipefail\n"
        f'VOTING_DIR="{env_dir}"\nCADDYFILE_TEMPLATE="{template}"\n'
        f'source "{LIB}"\n'
        'red() { echo "$*"; }\n'
        + _step_1b() + '\necho STEP_1B_PASSED\n')
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"})


def test_deploy_step_stops_when_the_rendered_file_has_a_log_directive(tmp_path):
    bad = tmp_path / "bad.template"
    bad.write_text(TEMPLATE.read_text().replace("    encode zstd gzip\n",
                                                "    encode zstd gzip\n    log off\n"))
    proc = _run_step_1b(tmp_path, bad)
    assert proc.returncode == 1
    assert "STEP_1B_PASSED" not in proc.stdout
    assert "contains a log directive" in proc.stderr
    assert "resolves to" not in proc.stdout  # failed before the DNS check


def test_deploy_step_passes_with_the_real_template(tmp_path):
    proc = _run_step_1b(tmp_path, TEMPLATE)
    assert proc.returncode == 0, proc.stderr
    assert "STEP_1B_PASSED" in proc.stdout


def test_render_only_output_has_no_log_directive(tmp_path):
    d = tmp_path / "etc_voting"
    d.mkdir()
    (d / "voting.env").write_text(f"VOTING_URL=https://{HOST}\n")
    proc = subprocess.run([str(DEPLOY), "--render-only"], capture_output=True, text=True,
                          env={**os.environ, "VOTING_DIR": str(d)})
    assert proc.returncode == 0
    assert not [l for l in _directive_lines(proc.stdout) if LOG_LINE.match(l)]
