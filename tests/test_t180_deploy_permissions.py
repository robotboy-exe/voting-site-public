import os
import stat
import subprocess

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEPLOY_SCRIPT = os.path.join(REPO_ROOT, "scripts", "deploy.sh")


def test_tracked_executables_remain_executable():
    """T180: Every tracked executable in git ls-files must have mode 0755."""
    proc = subprocess.run(
        ["git", "ls-files", "--stage"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    tracked_executables = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 4 and parts[0] == "100755":
            tracked_executables.append(parts[3])

    assert len(tracked_executables) > 0, "No tracked executables found"

    for relpath in tracked_executables:
        abspath = os.path.join(REPO_ROOT, relpath)
        assert os.path.isfile(abspath), f"Missing file: {relpath}"
        mode = stat.S_IMODE(os.stat(abspath).st_mode)
        assert mode & 0o111 != 0, f"Expected {relpath} to be executable, got {oct(mode)}"


def test_permission_normalization_logic_preserves_tracked_executables(tmp_path):
    """T180: Deploy permission normalization preserves tracked executables and leaves git clean."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)

    (repo / ".specify" / "scripts" / "bash").mkdir(parents=True)
    script1 = repo / ".specify" / "scripts" / "bash" / "check-prerequisites.sh"
    script1.write_text("#!/bin/sh\necho hi\n")
    os.chmod(script1, 0o755)

    probe = repo / "probes"
    probe.mkdir()
    probe_run = probe / "run_probes.py"
    probe_run.write_text("#!/usr/bin/env python3\n")
    os.chmod(probe_run, 0o755)

    doc = repo / "README.md"
    doc.write_text("# Test\n")
    os.chmod(doc, 0o644)

    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)

    norm_cmd = """
    REPO_ROOT="$1"
    VENV_DIR="$REPO_ROOT/.venv"
    find "${REPO_ROOT}" -type d -exec chmod 755 {} +
    find "${REPO_ROOT}" -type f -exec chmod 644 {} +
    if git -C "${REPO_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        while IFS= read -r relpath; do
            if [[ -f "${REPO_ROOT}/${relpath}" ]]; then
                chmod 755 "${REPO_ROOT}/${relpath}"
            fi
        done < <(git -C "${REPO_ROOT}" ls-files --stage | awk '$1 == "100755" {print $4}')
    fi
    """
    proc = subprocess.run(
        ["bash", "-c", norm_cmd, "bash", str(repo)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0

    mode1 = stat.S_IMODE(os.stat(script1).st_mode)
    assert mode1 == 0o755, f"script1 mode {oct(mode1)}"
    mode2 = stat.S_IMODE(os.stat(probe_run).st_mode)
    assert mode2 == 0o755, f"probe_run mode {oct(mode2)}"
    modedoc = stat.S_IMODE(os.stat(doc).st_mode)
    assert modedoc == 0o644, f"doc mode {oct(modedoc)}"

    st = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True)
    assert st.stdout.strip() == "", f"Git worktree dirty after normalization: {st.stdout}"


def test_deploy_does_not_activate_sender_units_gate_or_sudoers():
    source = open(DEPLOY_SCRIPT, encoding="utf-8").read()
    for forbidden in (
        "voting-send.service",
        "voting-send.timer",
        "/etc/sudoers.d/voting-send",
        "prebatch-gate",
        "refuse_if_sender_active",
    ):
        assert forbidden not in source, forbidden
    assert 'SERVICE_NAME="voting.service"' in source


def test_application_service_fails_closed_without_sudo():
    path = os.path.join(REPO_ROOT, "deploy", "systemd", "voting.service")
    content = open(path, encoding="utf-8").read()
    assert "NoNewPrivileges=true" in content
    assert "NoNewPrivileges=false" not in content
    assert "sudo" not in content.lower()
    assert "ProtectSystem=strict" in content
    assert "PrivateTmp=true" in content


def test_env_template_has_no_sender_or_hmac_credentials():
    source = open(os.path.join(REPO_ROOT, ".env.example"), encoding="utf-8").read()
    for forbidden in (
        "VOTING_CODE_HMAC_KEY",
        "GMAIL_ADDRESS",
        "GMAIL_APP_PASSWORD",
        "SENDER_ALLOW_REAL_BATCH",
        "SENDER_BATCH_LIMIT",
        "SMTP_HOST",
        "HELPDESK_CONTACT",
    ):
        assert forbidden not in source, forbidden


def test_check_env_requires_no_code_hmac_or_gmail_credentials():
    source = open(os.path.join(REPO_ROOT, "scripts", "check_env.sh"), encoding="utf-8").read()
    for forbidden in ("VOTING_CODE_HMAC_KEY", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"):
        assert forbidden not in source, forbidden


# ---------------------------------------------------------------------------
# T193: hash-pinned production dependency lock and a deploy that cannot resolve online
# ---------------------------------------------------------------------------

import re

LOCK_FILE = os.path.join(REPO_ROOT, "requirements.lock")
REQUIREMENTS_FILE = os.path.join(REPO_ROOT, "requirements.txt")


def _lock_problems(text):
    """Return every way a lock text fails to be an exact, hash-pinned, index-free set."""
    problems = []
    entries = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("--hash=sha256:"):
            digest = line[len("--hash=sha256:"):].rstrip(" \\")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                problems.append(f"bad digest on {current}: {digest[:20]}")
            elif current:
                entries[current].append(digest)
            continue
        if line.startswith("-"):
            problems.append(f"option line in lock: {line[:40]}")
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.!+_-]+)( ;[^\\]*)? ?\\?", line)
        if not match:
            problems.append(f"not an exact pin: {line[:60]}")
            current = None
            continue
        current = match.group(1).lower().replace("_", "-")
        entries[current] = []
    for name, digests in entries.items():
        if not digests:
            problems.append(f"no hash for {name}")
    return problems, entries


def _requirement_names(text):
    names = set()
    for raw in text.splitlines():
        line = raw.split("#")[0].strip()
        if not line:
            continue
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]*)\])?", line)
        name = match.group(1).lower().replace("_", "-")
        names.add(name)
        for extra in (match.group(2) or "").split(","):
            extra = extra.strip()
            if extra:
                names.add(f"{name}-{extra}")  # psycopg[binary,pool] -> psycopg-binary, psycopg-pool
    return names


def test_lock_checker_rejects_seeded_defects():
    good = "flask==3.1.3 \\\n    --hash=sha256:" + "a" * 64 + "\n"
    assert _lock_problems(good)[0] == []
    assert _lock_problems("flask>=3.0\n")[0]  # range, not an exact pin
    assert _lock_problems("flask==3.1.3\n")[0]  # no hash
    assert _lock_problems(good + "--index-url https://example.invalid/simple\n")[0]
    assert _lock_problems("flask==3.1.3 \\\n    --hash=sha256:abc\n")[0]  # short digest
    assert _lock_problems("git+https://example.invalid/x.git\n")[0]


def test_requirements_lock_is_exact_hashed_and_covers_requirements_txt():
    text = open(LOCK_FILE, encoding="utf-8").read()
    problems, entries = _lock_problems(text)
    assert problems == [], problems
    wanted = _requirement_names(open(REQUIREMENTS_FILE, encoding="utf-8").read())
    assert wanted <= set(entries), sorted(wanted - set(entries))
    # The runtime dependencies the app imports resolve to locked pins, including transitive ones.
    for transitive in ("jinja2", "werkzeug", "markupsafe", "click", "blinker", "itsdangerous"):
        assert transitive in entries, transitive
    assert "--generate-hashes" in text.splitlines()[1]  # header records how to regenerate it


def test_deploy_installs_only_from_the_lock_with_hashes_and_no_resolution():
    source = open(DEPLOY_SCRIPT, encoding="utf-8").read()
    install = 'pip" install --no-deps --require-hashes -r "${REPO_ROOT}/requirements.lock"'
    assert install in source
    executable = [ln for ln in source.splitlines() if not ln.strip().startswith("#")]
    pip_lines = [ln for ln in executable if "pip" in ln and "install" in ln]
    assert len(pip_lines) == 1, pip_lines
    assert "requirements.txt" not in "\n".join(executable)
    assert "--upgrade" not in "\n".join(pip_lines)
    for forbidden in ("--index-url", "--extra-index-url", "--find-links", "--pre", "-U "):
        assert forbidden not in pip_lines[0], forbidden
