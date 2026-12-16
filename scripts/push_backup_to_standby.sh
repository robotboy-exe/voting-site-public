#!/usr/bin/env bash
# scripts/push_backup_to_standby.sh  (T269)
#
# Copies ONLY the newest encrypted backup (BACKUP_DIR/<UTC timestamp>.sql.gpg, written by
# scripts/backup.sh) to a standby host over SSH with rsync. Meant for a cron job or a systemd
# timer every 5 minutes during voting; see docs/standby-failover.md.
#
#   scripts/push_backup_to_standby.sh [--dry-run]
#
# Safety:
#   * Refuses (exit 3) to send a file that is not a binary GnuPG symmetric-encrypted message
#     (first byte must be the SKESK packet header 0x8c or 0xc3) or whose name is not a backup name.
#     Plain SQL, armoured text and empty files are never sent.
#   * Sends one file per run. Never --delete, never a directory, never a glob.
#   * The SSH identity is a dedicated key whose PATH comes from an env file; the key itself and
#     the passphrase are never read by this script, printed, or placed in the repository. The
#     backup passphrase is not needed here and is never read.
#   * The standby host key must be pinned in a known_hosts file (no trust-on-first-use).
#
# Idempotent: rsync writes to a temporary name and renames, so the final name only ever appears
# complete; a file already present with the same size and time is not sent again; after each
# run the copy is verified by a checksum-only dry run (no extra remote command is needed, so a
# forced-command key such as rrsync works). A second run with nothing new is a no-op.
#
# Env file (PUSH_ENV_FILE, default /etc/voting/standby.env; owner root or the running user,
# mode 0600 or 0400; read by bash, so quote values):
#   STANDBY_HOST         host name or address of the standby (required)
#   STANDBY_USER         remote user (required)
#   STANDBY_SSH_KEY      absolute path of the dedicated private key (required; mode 0600 or 0400)
#   STANDBY_KNOWN_HOSTS  absolute path of a known_hosts file holding the standby's host key (required)
#   STANDBY_DEST_DIR     remote directory for the file (required; absolute, or "." with a forced-dir key)
#   STANDBY_SSH_PORT     remote SSH port (optional, default 22)
# Overrides (tests and non-default layouts): BACKUP_DIR (default /var/backups/voting),
#   PUSH_LOCK_FILE (default /run/voting-push-standby.lock), RSYNC (default rsync), SSH (default ssh).
#
# Exit codes: 0 pushed, or already up to date, or another run holds the lock (skipped);
#             1 operational error (bad config, no backup, rsync or verification failed);
#             2 usage; 3 refused because the newest file is not encrypted.
set -euo pipefail

umask 077

PUSH_ENV_FILE="${PUSH_ENV_FILE:-/etc/voting/standby.env}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/voting}"
PUSH_LOCK_FILE="${PUSH_LOCK_FILE:-/run/voting-push-standby.lock}"
RSYNC="${RSYNC:-rsync}"
SSH="${SSH:-ssh}"

log() { echo "[push-standby] $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

DRY_RUN=0
case "${1:-}" in
    "") ;;
    --dry-run) DRY_RUN=1; [[ $# -eq 1 ]] || { echo "usage: $0 [--dry-run]" >&2; exit 2; } ;;
    *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

# --- file safety: regular file, not a symlink, owned by root or us, no group/other access ---
check_private_file() {
    local path="$1" what="$2" mode owner
    [[ -f "${path}" && ! -L "${path}" ]] || die "${what} '${path}' is missing or is a symlink."
    mode="$(stat -c %a "${path}")"
    owner="$(stat -c %u "${path}")"
    [[ "${mode}" == "600" || "${mode}" == "400" ]] || die "${what} '${path}' must be mode 0600 or 0400 (is ${mode})."
    [[ "${owner}" == "0" || "${owner}" == "$(id -u)" ]] || die "${what} '${path}' must be owned by root or $(id -un)."
}

check_private_file "${PUSH_ENV_FILE}" "env file"
STANDBY_HOST="" STANDBY_USER="" STANDBY_SSH_KEY="" STANDBY_KNOWN_HOSTS="" STANDBY_DEST_DIR="" STANDBY_SSH_PORT="22"
# shellcheck disable=SC1090
source "${PUSH_ENV_FILE}"

[[ "${STANDBY_HOST}" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "STANDBY_HOST is missing or invalid."
[[ "${STANDBY_USER}" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "STANDBY_USER is missing or invalid."
[[ "${STANDBY_SSH_PORT}" =~ ^[0-9]{1,5}$ ]] || die "STANDBY_SSH_PORT is invalid."
[[ "${STANDBY_DEST_DIR}" == "." || "${STANDBY_DEST_DIR}" =~ ^/[A-Za-z0-9._/-]*$ ]] \
    || die "STANDBY_DEST_DIR must be '.' or an absolute path of letters, digits, '.', '_', '-' and '/'."
[[ "${STANDBY_SSH_KEY}" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "STANDBY_SSH_KEY must be an absolute path of letters, digits, '.', '_', '-' and '/'."
[[ "${STANDBY_KNOWN_HOSTS}" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "STANDBY_KNOWN_HOSTS must be an absolute path of letters, digits, '.', '_', '-' and '/'."
check_private_file "${STANDBY_SSH_KEY}" "SSH key"
[[ -f "${STANDBY_KNOWN_HOSTS}" ]] || die "known_hosts file '${STANDBY_KNOWN_HOSTS}' not found; the standby host key must be pinned."
command -v "${RSYNC}" >/dev/null 2>&1 || die "rsync not found."
command -v "${SSH}" >/dev/null 2>&1 || die "ssh not found."

# --- newest backup: names are UTC timestamps, so the lexical maximum is the newest ---
[[ -d "${BACKUP_DIR}" ]] || die "backup directory '${BACKUP_DIR}' not found."
NEWEST=""
shopt -s nullglob
for f in "${BACKUP_DIR}"/[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.sql.gpg; do
    [[ -f "${f}" && ! -L "${f}" ]] || continue
    if [[ -z "${NEWEST}" || "${f}" > "${NEWEST}" ]]; then NEWEST="${f}"; fi
done
shopt -u nullglob
[[ -n "${NEWEST}" ]] || die "no backup file (<timestamp>.sql.gpg) in '${BACKUP_DIR}'."
NAME="$(basename "${NEWEST}")"

# --- refuse anything that is not an encrypted message ---
[[ -s "${NEWEST}" ]] || die "'${NAME}' is empty; not sending."
FIRST_BYTE="$(head -c 1 -- "${NEWEST}" | od -An -tx1 | tr -d ' \n')"
if [[ "${FIRST_BYTE}" != "8c" && "${FIRST_BYTE}" != "c3" ]]; then
    log "REFUSED: '${NAME}' does not start like a GnuPG symmetric-encrypted message; nothing was sent."
    exit 3
fi

SIZE="$(stat -c %s -- "${NEWEST}")"

SSH_CMD="${SSH} -i ${STANDBY_SSH_KEY} -p ${STANDBY_SSH_PORT} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${STANDBY_KNOWN_HOSTS} -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"
REMOTE="${STANDBY_USER}@${STANDBY_HOST}:${STANDBY_DEST_DIR%/}/"
[[ "${STANDBY_DEST_DIR}" != "." ]] || REMOTE="${STANDBY_USER}@${STANDBY_HOST}:."
RSYNC_COMMON=(--times --perms --chmod=F600 --no-owner --no-group --timeout=120 -e "${SSH_CMD}")

if (( DRY_RUN )); then
    log "dry run: would push ${NAME} (${SIZE} bytes, encrypted) to ${STANDBY_USER}@${STANDBY_HOST} (port ${STANDBY_SSH_PORT}); no connection made, nothing sent."
    exit 0
fi

# --- one run at a time ---
exec 9>"${PUSH_LOCK_FILE}" || die "cannot open lock file '${PUSH_LOCK_FILE}'."
if ! flock -n 9; then
    log "another push is still running; skipped."
    exit 0
fi

"${RSYNC}" "${RSYNC_COMMON[@]}" -- "${NEWEST}" "${REMOTE}" >/dev/null 2>&1 \
    || die "rsync failed; ${NAME} was not confirmed on the standby."

# Verification: a checksum-only dry run lists the file if the standby copy differs.
if ! DIFF="$("${RSYNC}" "${RSYNC_COMMON[@]}" --dry-run --checksum --itemize-changes -- "${NEWEST}" "${REMOTE}" 2>/dev/null)"; then
    die "could not verify ${NAME} on the standby."
fi
if [[ -n "${DIFF//[[:space:]]/}" ]]; then
    die "verification failed: the standby copy of ${NAME} differs from the local file."
fi

log "pushed and verified ${NAME} (${SIZE} bytes) on ${STANDBY_HOST}."
exit 0
