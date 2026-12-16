"""T267: the public hostname is a deploy-time setting (VOTING_URL in voting.env).

Hermetic: no network, no root, no /etc. caddy, systemctl, curl and getent are stub commands on
PATH that record their calls. Nothing here runs on a server.
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "scripts" / "deploy.sh"
LIB = REPO / "scripts" / "lib_caddy_host.sh"
TEMPLATE = REPO / "deploy" / "Caddyfile.template"
ALT_HOST = "203-0-113-10.vm.example.org"


def write_env(tmp_path, url_line):
    d = tmp_path / "etc_voting"
    d.mkdir(exist_ok=True)
    (d / "voting.env").write_text(f"SECRET_KEY=topsecret\n{url_line}\n")
    return d


def render(tmp_path, url_line):
    d = write_env(tmp_path, url_line)
    env = {**os.environ, "VOTING_DIR": str(d)}
    return subprocess.run([str(DEPLOY), "--render-only"], capture_output=True, text=True, env=env)


def test_template_has_exactly_one_placeholder_and_no_hardcoded_name():
    text = TEMPLATE.read_text()
    assert text.count("__VOTING_HOST__") == 1
    assert "example" not in text
    assert not (REPO / "deploy" / "Caddyfile").exists()


@pytest.mark.parametrize("url,host", [
    (f"https://{ALT_HOST}", ALT_HOST),
    ("https://vote.example.edu", "vote.example.edu"),
    ("https://Vote.Example.EDU", "vote.example.edu"),
    ("HTTPS://VOTE.EXAMPLE.EDU", "vote.example.edu"),
])
def test_good_url_renders_the_host(tmp_path, url, host):
    for line in (f"VOTING_URL={url}", f'VOTING_URL="{url}"', f"VOTING_URL='{url}'"):
        proc = render(tmp_path, line)
        assert proc.returncode == 0, proc.stderr
        assert f"\n{host} {{\n" in proc.stdout
        assert "__VOTING_HOST__" not in proc.stdout
        assert "reverse_proxy 127.0.0.1:8000" in proc.stdout
        assert proc.stderr == ""
        assert "topsecret" not in proc.stdout


def test_alt_host_render_keeps_the_old_site_block():
    proc = subprocess.run(
        ["bash", "-c", f'source "{LIB}"; render_caddyfile {ALT_HOST} "{TEMPLATE}"'],
        capture_output=True, text=True)
    assert proc.returncode == 0
    block = proc.stdout[proc.stdout.index(f"{ALT_HOST} {{"):]
    assert 'Strict-Transport-Security "max-age=31536000; includeSubDomains"' in block
    assert "-Server" in block  # T271: `log off` was removed (Caddy 2.11.7 turns it into an enabled logger)


BAD = [
    ("empty", "VOTING_URL="),
    ("missing", "OTHER=1"),
    ("path", "VOTING_URL=https://vote.example.edu/ballot"),
    ("trailing slash", "VOTING_URL=https://vote.example.edu/"),
    ("port", "VOTING_URL=https://vote.example.edu:8443"),
    ("http", "VOTING_URL=http://vote.example.edu"),
    ("no scheme", "VOTING_URL=vote.example.edu"),
    ("userinfo", "VOTING_URL=https://admin:hunter2@vote.example.edu"),
    ("userinfo user only", "VOTING_URL=https://admin@vote.example.edu"),
    ("query", "VOTING_URL=https://vote.example.edu?x=1"),
    ("fragment", "VOTING_URL=https://vote.example.edu#top"),
    ("trailing dot", "VOTING_URL=https://vote.example.edu."),
    ("ipv4", "VOTING_URL=https://203.0.113.7"),
    ("ipv4 short", "VOTING_URL=https://127.1"),
    ("ipv6", "VOTING_URL=https://[2001:db8::1]"),
    ("single label", "VOTING_URL=https://localhost"),
    ("local tld", "VOTING_URL=https://vote.local"),
    ("numeric tld", "VOTING_URL=https://vote.example.123"),
    ("underscore", "VOTING_URL=https://vo_te.example.edu"),
    ("double dot", "VOTING_URL=https://vote..example.edu"),
    ("leading hyphen", "VOTING_URL=https://-vote.example.edu"),
    ("space inside", "VOTING_URL=https://vote .example.edu"),
    ("trailing space", "VOTING_URL=https://vote.example.edu "),
    ("non-ascii", "VOTING_URL=https://vöte.example.edu"),
    ("caddy injection", "VOTING_URL=https://a.example.edu{respond"),
    ("scheme only", "VOTING_URL=https://"),
]


@pytest.mark.parametrize("label,line", BAD, ids=[b[0] for b in BAD])
def test_bad_url_is_refused_and_value_never_printed(tmp_path, label, line):
    proc = render(tmp_path, line)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr.startswith("ERROR:")
    for secret in ("hunter2", "admin", "topsecret", "203.0.113.7"):
        assert secret not in proc.stderr


def test_missing_env_file_is_refused(tmp_path):
    env = {**os.environ, "VOTING_DIR": str(tmp_path / "nowhere")}
    proc = subprocess.run([str(DEPLOY), "--render-only"], capture_output=True, text=True, env=env)
    assert proc.returncode == 1 and proc.stdout == ""


def test_unknown_argument_is_refused(tmp_path):
    proc = subprocess.run([str(DEPLOY), "--render-only", "x"], capture_output=True, text=True)
    assert proc.returncode == 2
    proc = subprocess.run([str(DEPLOY), "--bogus"], capture_output=True, text=True)
    assert proc.returncode == 2


def test_render_only_installs_nothing(tmp_path):
    d = write_env(tmp_path, f"VOTING_URL=https://{ALT_HOST}")
    bindir, log = make_stubs(tmp_path)
    dest_dir = tmp_path / "caddy"
    dest_dir.mkdir()
    env = {**os.environ, "VOTING_DIR": str(d), "PATH": f"{bindir}:{os.environ['PATH']}",
           "CADDYFILE_DEST": str(dest_dir / "Caddyfile")}
    proc = subprocess.run([str(DEPLOY), "--render-only"], capture_output=True, text=True, env=env)
    assert proc.returncode == 0
    assert list(dest_dir.iterdir()) == []
    assert not log.exists() or log.read_text() == ""  # no caddy, systemctl, curl or getent call


def test_deploy_validates_before_anything_else_and_applies_after_install_steps():
    code = "\n".join(l for l in DEPLOY.read_text().splitlines() if not l.strip().startswith("#"))
    parse = code.index("parse_voting_host")
    dns = code.index("check_host_resolves")
    assert parse < dns < code.index("scripts/migrate.sh")
    assert dns < code.index("daemon-reload") < code.index("apply_caddyfile")
    assert "cp \"${CADDYFILE_SRC}\"" not in code


# ---------------------------------------------------------------------------
# apply_caddyfile with stub commands
# ---------------------------------------------------------------------------

def make_stubs(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    scripts = {
        "caddy": '''echo "caddy $*" >> "$STUB_LOG"
if [[ "$1" == validate ]]; then
  f="${3:-}"
  if [[ -n "${STUB_VALIDATE_REJECT:-}" ]] && grep -q "$STUB_VALIDATE_REJECT" "$f"; then exit 1; fi
fi
exit 0''',
        "systemctl": '''echo "systemctl $*" >> "$STUB_LOG"
if [[ "$*" == "reload caddy" && -n "${STUB_RELOAD_FAIL:-}" ]]; then exit 1; fi
if [[ "$*" == "restart caddy" && -n "${STUB_RESTART_FAIL:-}" ]]; then exit 1; fi
exit 0''',
        "curl": '''echo "curl $*" >> "$STUB_LOG"
n=$(cat "$STUB_CURL_COUNT" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$STUB_CURL_COUNT"
if (( n > ${STUB_CURL_FAILS:-0} )); then printf '%s' "${STUB_CURL_OK_CODE:-200}"; exit 0; fi
printf '000'; exit 7''',
        "getent": '''echo "getent $*" >> "$STUB_LOG"
printf '%s' "${STUB_GETENT_OUT:-}"''',
    }
    for name, body in scripts.items():
        p = bindir / name
        p.write_text("#!/usr/bin/env bash\n" + body + "\n")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return bindir, log


def run_apply(tmp_path, *, old="OLD\n", new="NEW {\n}", extra=None, timeout="0"):
    bindir, log = make_stubs(tmp_path)
    cdir = tmp_path / "caddy"
    cdir.mkdir(exist_ok=True)
    dest = cdir / "Caddyfile"
    if old is not None:
        dest.write_text(old)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "STUB_LOG": str(log),
           "STUB_CURL_COUNT": str(tmp_path / "curlcount"), "CADDY_CHECK_TIMEOUT": timeout,
           "CADDY_CHECK_INTERVAL": "0", **(extra or {})}
    proc = subprocess.run(
        ["bash", "-c", f'source "{LIB}"; apply_caddyfile vote.example.edu "$1" "$2"', "_", new, str(dest)],
        capture_output=True, text=True, env=env)
    calls = log.read_text().splitlines() if log.exists() else []
    backups = sorted(p.name for p in cdir.glob("Caddyfile.prev-*"))
    return proc, dest, calls, backups, cdir


def test_apply_success_saves_validates_reloads_and_checks(tmp_path):
    proc, dest, calls, backups, cdir = run_apply(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert dest.read_text() == "NEW {\n}\n"
    assert len(backups) == 1 and (cdir / backups[0]).read_text() == "OLD\n"
    order = [c.split()[0] + " " + c.split()[1] for c in calls]
    assert order == ["caddy validate", "systemctl reload", "curl -s"]
    assert "https://vote.example.edu/" in calls[-1]


def test_apply_retries_until_the_site_answers(tmp_path):
    proc, dest, calls, backups, _ = run_apply(
        tmp_path, timeout="30", extra={"STUB_CURL_FAILS": "3"})
    assert proc.returncode == 0, proc.stderr
    assert sum(c.startswith("curl") for c in calls) == 4
    assert dest.read_text() == "NEW {\n}\n"


def test_apply_rolls_back_when_site_never_answers(tmp_path):
    proc, dest, calls, backups, cdir = run_apply(tmp_path, extra={"STUB_CURL_FAILS": "999"})
    assert proc.returncode != 0
    assert dest.read_text() == "OLD\n"
    assert "did not answer" in proc.stderr and "vote.example.edu" in proc.stderr
    assert sum(c == "systemctl reload caddy" for c in calls) == 2  # new config, then the rollback


def test_apply_treats_5xx_as_not_answering(tmp_path):
    proc, dest, calls, _, _ = run_apply(tmp_path, extra={"STUB_CURL_OK_CODE": "502"})
    assert proc.returncode != 0 and dest.read_text() == "OLD\n"


def test_apply_accepts_a_404_from_the_app(tmp_path):
    proc, dest, _, _, _ = run_apply(tmp_path, extra={"STUB_CURL_OK_CODE": "404"})
    assert proc.returncode == 0 and dest.read_text() == "NEW {\n}\n"


def test_apply_restores_when_validate_rejects_and_never_reloads_it(tmp_path):
    proc, dest, calls, _, _ = run_apply(
        tmp_path, new="BROKEN", extra={"STUB_VALIDATE_REJECT": "BROKEN"})
    assert proc.returncode != 0
    assert dest.read_text() == "OLD\n"
    assert not any(c.startswith("systemctl") or c.startswith("curl") for c in calls)


def test_apply_restores_when_reload_and_restart_fail(tmp_path):
    proc, dest, calls, _, _ = run_apply(
        tmp_path, extra={"STUB_RELOAD_FAIL": "1", "STUB_RESTART_FAIL": "1"})
    assert proc.returncode != 0 and dest.read_text() == "OLD\n"
    assert not any(c.startswith("curl") for c in calls)


def test_apply_with_no_previous_file_removes_the_new_one_on_failure(tmp_path):
    proc, dest, _, backups, _ = run_apply(tmp_path, old=None, extra={"STUB_CURL_FAILS": "999"})
    assert proc.returncode != 0 and not dest.exists() and backups == []


def test_apply_refuses_without_caddy_and_changes_nothing(tmp_path):
    bindir, log = make_stubs(tmp_path)
    (bindir / "caddy").unlink()
    cdir = tmp_path / "caddy"
    cdir.mkdir()
    (cdir / "Caddyfile").write_text("OLD\n")
    env = {**os.environ, "PATH": f"{bindir}:/usr/bin:/bin", "STUB_LOG": str(log)}
    proc = subprocess.run(
        ["bash", "-c", f'source "{LIB}"; PATH="{bindir}"; apply_caddyfile h.example.edu NEW "{cdir}/Caddyfile"'],
        capture_output=True, text=True, env=env)
    assert proc.returncode != 0 and (cdir / "Caddyfile").read_text() == "OLD\n"


# ---------------------------------------------------------------------------
# DNS check with a stub getent
# ---------------------------------------------------------------------------

def run_dns(tmp_path, out):
    bindir, log = make_stubs(tmp_path)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "STUB_LOG": str(log),
           "STUB_GETENT_OUT": out}
    return subprocess.run(["bash", "-c", f'source "{LIB}"; check_host_resolves vote.example.edu'],
                          capture_output=True, text=True, env=env)


def test_dns_unresolvable_host_is_refused(tmp_path):
    proc = run_dns(tmp_path, "")
    assert proc.returncode == 1
    assert "does not resolve in DNS" in proc.stderr and "vote.example.edu" in proc.stderr


def test_dns_resolved_addresses_are_printed_once(tmp_path):
    proc = run_dns(tmp_path, "203.0.113.7 STREAM vote.example.edu\n203.0.113.7 DGRAM\n203.0.113.7 RAW\n")
    assert proc.returncode == 0
    assert proc.stdout.count("203.0.113.7") == 1
    assert "vote.example.edu resolves to 203.0.113.7" in proc.stdout
