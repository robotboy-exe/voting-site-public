"""Prebatch gate validator shared by admin routes (T124) and sender service (T125).

Parses and validates /etc/voting/prebatch-gate according to contracts/operations.md:
- Reject symlinks
- Require exact root ownership and mode 0640 or tighter (e.g. 0600 or 0644 depending on deployment, operations.md: root:voting, 0640)
- Exactly two LF-terminated lines:
    commit=<40 lowercase hexadecimal characters>
    manifest_sha256=<64 lowercase hexadecimal characters>
- Must match current git commit (rev-parse HEAD)
- Must match SHA-256 of canonical migration-fingerprints.sha256
- Reject any tracked or untracked worktree changes
- Reject if checkout or virtualenv is writable by service account (when running in production)
"""

from __future__ import annotations

import hashlib
import os
import pwd
import re
import stat
import subprocess
from pathlib import Path
from typing import Optional, Tuple

GATE_PATH_DEFAULT = Path("/etc/voting/prebatch-gate")
GATE_OWNER_UIDS = {0}
GATE_ALLOWED_MODES = {0o640, 0o600}
SERVICE_ACCOUNT_DEFAULT = "voting"
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
MANIFEST_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _resolve_account(service_user: str) -> Optional[Tuple[set, set]]:
    """Return the uid and gid sets that the service account can use."""
    try:
        entry = pwd.getpwnam(service_user)
    except KeyError:
        return None
    return {entry.pw_uid}, set(os.getgrouplist(entry.pw_name, entry.pw_gid))


def _voting_gid() -> Optional[int]:
    try:
        return pwd.getpwnam("voting").pw_gid
    except KeyError:
        return None


def _mode_allows_write(mode: int, st_uid: int, st_gid: int, uids: set, gids: set) -> bool:
    if st_uid in uids:
        return bool(mode & stat.S_IWUSR)
    if st_gid in gids:
        return bool(mode & stat.S_IWGRP)
    return bool(mode & stat.S_IWOTH)


def _first_writable_entry(root: Path, uids: set, gids: set) -> Optional[Path]:
    """Return the first path under root writable by the given account, if any."""
    try:
        st = root.stat()
    except OSError:
        return root
    if _mode_allows_write(st.st_mode, st.st_uid, st.st_gid, uids, gids):
        return root

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            candidate = Path(dirpath) / name
            try:
                entry_stat = candidate.stat()
            except OSError:
                continue
            if _mode_allows_write(
                entry_stat.st_mode, entry_stat.st_uid, entry_stat.st_gid, uids, gids
            ):
                return candidate
    return None


def validate_checkout_not_writable(
    repo_root: Path, service_user: str = SERVICE_ACCOUNT_DEFAULT
) -> Tuple[bool, str]:
    """Fail closed unless the checkout and its virtualenv are non-writable by the service account."""
    account = _resolve_account(service_user)
    if account is None:
        return False, f"Service account '{service_user}' cannot be resolved"
    uids, gids = account

    for target, label in (
        (repo_root, "checkout"),
        (repo_root / ".venv", "virtualenv"),
    ):
        if not target.is_dir():
            return False, f"{label.capitalize()} directory is missing: {target}"
        writable = _first_writable_entry(target, uids, gids)
        if writable is not None:
            return (
                False,
                f"{label.capitalize()} is writable by service account "
                f"'{service_user}' at {writable}",
            )
    return True, "ok"



def get_current_git_commit(repo_root: Path) -> str:
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip().lower()


def has_worktree_changes(repo_root: Path) -> bool:
    res = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    # Filter out migration-fingerprints.sha256 if ignored or anything similar,
    # but git status --porcelain respects .gitignore.
    # Any line means there are untracked or modified tracked files.
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    return len(lines) > 0


def get_current_manifest_sha256(repo_root: Path) -> str:
    # Use scripts/check_migration_fingerprints.sh or compute directly from migration-fingerprints.sha256
    manifest_file = repo_root / "migration-fingerprints.sha256"
    if not manifest_file.exists():
        # Regenerate by calling check_migration_fingerprints.sh or hash current migrations
        raise FileNotFoundError(f"Manifest file not found: {manifest_file}")
    content = manifest_file.read_bytes()
    return hashlib.sha256(content).hexdigest().lower()


def validate_prebatch_gate(
    gate_path: Path = GATE_PATH_DEFAULT,
    repo_root: Optional[Path] = None,
    enforce_ownership: bool = True,
    check_worktree: bool = True,
    service_user: str = SERVICE_ACCOUNT_DEFAULT,
) -> Tuple[bool, str]:
    """Validates the prebatch gate file.

    Returns (is_valid, reason).
    """
    if repo_root is None:
        repo_root = Path(__file__).resolve().parent.parent

    # 1. Existence and symlink check
    if not gate_path.exists():
        return False, f"Gate file absent: {gate_path}"

    if gate_path.is_symlink():
        return False, f"Gate file must not be a symlink: {gate_path}"

    # 2. Ownership & mode check
    st = gate_path.stat()
    if enforce_ownership:
        if not stat.S_ISREG(st.st_mode):
            return False, f"Gate file must be a regular file: {gate_path}"
        if st.st_uid not in GATE_OWNER_UIDS:
            return False, f"Gate file must be owned by root (uid 0), found uid {st.st_uid}"
        allowed_gids = {0}
        voting_gid = _voting_gid()
        if voting_gid is not None:
            allowed_gids.add(voting_gid)
        if st.st_gid not in allowed_gids:
            return False, (
                "Gate file must be group root or voting, "
                f"found gid {st.st_gid}"
            )
        mode = stat.S_IMODE(st.st_mode)
        if mode not in GATE_ALLOWED_MODES:
            return False, (
                "Gate file mode must be 0640 or 0600, "
                f"found {oct(mode)}"
            )

        # Fail closed if the service account could alter the running checkout.
        writable_ok, writable_reason = validate_checkout_not_writable(
            repo_root, service_user=service_user
        )
        if not writable_ok:
            return False, writable_reason

    # 3. Read content and strict format check
    # Exactly two lines, LF-terminated
    try:
        data = gate_path.read_bytes()
    except Exception as e:
        return False, f"Could not read gate file: {e}"

    if not data.endswith(b"\n"):
        return False, "Gate file must be LF-terminated"

    lines = data.decode("ascii", errors="strict").splitlines(keepends=False)
    if len(lines) != 2:
        return False, f"Gate file must contain exactly two lines, found {len(lines)}"

    line1, line2 = lines[0], lines[1]
    if not line1.startswith("commit=") or not line2.startswith("manifest_sha256="):
        return False, "Gate file lines must begin with commit= and manifest_sha256="

    gate_commit = line1[len("commit="):]
    gate_manifest_sha256 = line2[len("manifest_sha256="):]

    if not COMMIT_RE.match(gate_commit):
        return False, f"Malformed commit in gate file: {gate_commit}"
    if not MANIFEST_SHA256_RE.match(gate_manifest_sha256):
        return False, f"Malformed manifest_sha256 in gate file: {gate_manifest_sha256}"

    # 4. Compare with running checkout
    try:
        current_commit = get_current_git_commit(repo_root)
    except Exception as e:
        return False, f"Failed to get current git commit: {e}"

    if gate_commit != current_commit:
        return False, f"Gate commit ({gate_commit}) does not match current commit ({current_commit})"

    # 5. Compare manifest hash
    try:
        current_manifest_sha256 = get_current_manifest_sha256(repo_root)
    except Exception as e:
        return False, f"Failed to get manifest sha256: {e}"

    if gate_manifest_sha256 != current_manifest_sha256:
        return False, f"Gate manifest_sha256 ({gate_manifest_sha256}) does not match current ({current_manifest_sha256})"

    # 6. Check worktree cleanliness
    if check_worktree:
        if has_worktree_changes(repo_root):
            return False, "Worktree has uncommitted or untracked changes"

    return True, "ok"
