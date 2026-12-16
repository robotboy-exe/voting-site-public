#!/usr/bin/env bash
# scripts/backup.sh
#
# Encrypted database backup (FR-023, T230; contracts/operations.md "Backups and restore"):
#   voting-backup.timer -> voting-backup.service -> this script, nightly. Run it by hand once
#   before election day (and once after close) with `sudo /opt/voting/scripts/backup.sh`.
#
# pg_dump of one consistent snapshot is piped straight into
# `gpg --symmetric --cipher-algo AES256`; no plaintext dump touches the disk. The result is
# BACKUP_DIR/<UTC timestamp>.sql.gpg, mode 0600.
#
# Absolute expiry: a dump holds identifying data, so none may outlive
#     election.closed_at + election.dispute_window_days
# (read from the database, compared on the database clock). scripts/retention.sh deletes every
# dump at that deadline; this script refuses to write a new dump at or after it while any voter
# row still exists, so no copy is created that is already past its deadline.
#
# Credentials (names only; values never printed and never on a command line):
#   BACKUP_PASSPHRASE     from BACKUP_ENV_FILE (production /etc/voting/backup.env, root:root 0600);
#                         at least 16 characters; handed to gpg on a private descriptor. The file
#                         is sourced by bash, so write the value single-quoted.
#   MIGRATE_DATABASE_URL  schema_owner URL from BACKUP_DB_ENV_FILE (production
#                         /etc/voting/migrate.env, root:root 0600), handed to libpq through
#                         PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE (scripts/pg_conn.sh).
#
# Environment overrides (production defaults; tests and the restore probe point them elsewhere):
#   BACKUP_ENV_FILE, BACKUP_DB_ENV_FILE, BACKUP_DIR (default /var/backups/voting),
#   PG_DUMP (default pg_dump; must match the server's major version), GPG (default gpg)
#
# Exit codes: 0 backup written, or refused because the absolute expiry has passed;
#             1 operational error (missing env/URL/passphrase, wrong role, dump or gpg failure).
set -euo pipefail

umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BACKUP_ENV_FILE="${BACKUP_ENV_FILE:-/etc/voting/backup.env}"
BACKUP_DB_ENV_FILE="${BACKUP_DB_ENV_FILE:-/etc/voting/migrate.env}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/voting}"
PG_DUMP="${PG_DUMP:-pg_dump}"
GPG="${GPG:-gpg}"
REQUIRED_ROLE='schema_owner'
MIN_PASSPHRASE_LENGTH=16

log() { echo "[backup] $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

for f in "${BACKUP_ENV_FILE}" "${BACKUP_DB_ENV_FILE}"; do
    [[ -e "${f}" ]] || die "env file '${f}' not found."
    [[ -r "${f}" ]] || die "env file '${f}' is not readable by $(id -un)."
done

set -a
# shellcheck disable=SC1090
source "${BACKUP_ENV_FILE}"
# shellcheck disable=SC1090
source "${BACKUP_DB_ENV_FILE}"
set +a

[[ -n "${BACKUP_PASSPHRASE:-}" ]] || die "BACKUP_PASSPHRASE is required (set it in BACKUP_ENV_FILE)."
(( ${#BACKUP_PASSPHRASE} >= MIN_PASSPHRASE_LENGTH )) || die "BACKUP_PASSPHRASE must be at least ${MIN_PASSPHRASE_LENGTH} characters."
[[ -n "${MIGRATE_DATABASE_URL:-}" ]] || die "MIGRATE_DATABASE_URL is required (set it in BACKUP_DB_ENV_FILE)."
command -v "${GPG}" >/dev/null 2>&1 || die "gpg not found."
command -v "${PG_DUMP}" >/dev/null 2>&1 || die "pg_dump not found."

# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"
pg_use_url "${MIGRATE_DATABASE_URL}"

CONNECTED_ROLE="$(psql -X -q -t -A -v ON_ERROR_STOP=1 -c 'SELECT current_user;' 2>/dev/null)" \
    || die "could not connect to PostgreSQL."
CONNECTED_ROLE="${CONNECTED_ROLE//[[:space:]]/}"
[[ "${CONNECTED_ROLE}" == "${REQUIRED_ROLE}" ]] \
    || die "this script must run as ${REQUIRED_ROLE}, but the connection user is '${CONNECTED_ROLE}'."

# --- Absolute expiry gate (database clock; no day count here) ---
if ! GATE="$(psql -X -q -t -A -F '|' -v ON_ERROR_STOP=1 -c \
    "SELECT COALESCE((SELECT closed_at IS NOT NULL
                             AND clock_timestamp() >= closed_at + (dispute_window_days || ' days')::interval
                        FROM election LIMIT 1), false),
            (SELECT count(*) FROM voter);" 2>/dev/null)"; then
    die "could not read the election schedule; see the PostgreSQL server log."
fi
EXPIRED="${GATE%%|*}"
VOTER_ROWS="${GATE#*|}"
if [[ "${EXPIRED}" == "t" && "${VOTER_ROWS}" != "0" ]]; then
    log "refused: the absolute expiry (closed_at + dispute window) has passed and identifying rows still exist; no new dump is written."
    exit 0
fi

# --- Encrypted dump ---
install -d -m 0700 "${BACKUP_DIR}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
FINAL="${BACKUP_DIR}/${STAMP}.sql.gpg"
TMP="${BACKUP_DIR}/.${STAMP}.sql.gpg.tmp"
GNUPGHOME="$(mktemp -d)"
export GNUPGHOME
cleanup() { rm -rf -- "${GNUPGHOME}" "${TMP}"; }
trap cleanup EXIT

[[ ! -e "${FINAL}" ]] || die "'${FINAL}' already exists; wait one second and retry."

if ! "${PG_DUMP}" --format=plain --no-password \
    | "${GPG}" --batch --yes --quiet --no-symkey-cache --pinentry-mode loopback \
        --passphrase-fd 3 --symmetric --cipher-algo AES256 --output "${TMP}" \
        3< <(printf '%s' "${BACKUP_PASSPHRASE}"); then
    die "pg_dump or gpg failed; no backup was written."
fi

[[ -s "${TMP}" ]] || die "the encrypted dump is empty; no backup was written."
chmod 0600 "${TMP}"
mv -- "${TMP}" "${FINAL}"
log "wrote ${FINAL} ($(stat -c %s "${FINAL}") bytes, AES256, mode 0600)."
exit 0
