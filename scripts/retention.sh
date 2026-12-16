#!/usr/bin/env bash
# scripts/retention.sh
#
# Active dispute-window retention (FR-023, T229; contracts/operations.md "scripts/retention.sh"):
#   voting-retention.timer -> voting-retention.service -> this script, daily.
#
# One database-authoritative schedule: the absolute expiry is
#     election.closed_at + election.dispute_window_days
# read from the database and compared on the DATABASE clock. This script holds no date, no
# day count and no fixed 14-day constant.
#
# Stages (numbering follows the contract):
#   1. Before close (no election, draft, open): exit 0 and change nothing.
#   2. Dormant code step: not built, not run (purge_expired_codes stays dormant).
#   3. At or after the absolute expiry: run purge_identifying_data(election_id) only if
#      the operator's explicit go-ahead file exists. Without it the purge is refused (exit 0, so the
#      unattended timer stays quiet) and nothing is deleted.
#   4. At or after the same absolute expiry: delete every encrypted dump in BACKUP_DIR. A dump
#      holds identifying data, so none outlives closed_at + dispute_window_days, whatever the
#      day it was written.
#   5. Log counts and the window only. Never voter data, choices, secrets or the connection string.
#
# Credentials (variable names only; values are never printed or put on a command line):
#   MIGRATE_DATABASE_URL  schema_owner URL, sourced from RETENTION_ENV_FILE (production default
#                         /etc/voting/migrate.env, root:root 0600). It reaches libpq through
#                         PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE (scripts/pg_conn.sh).
#
# Environment overrides (all have production defaults; tests point them at scratch locations):
#   RETENTION_ENV_FILE      default /etc/voting/migrate.env
#   RETENTION_GO_AHEAD_FILE default /etc/voting/retention-go-ahead (must be a regular file
#                           owned by the user running this script and not group/world writable)
#   BACKUP_DIR              default /var/backups/voting
#
# Exit codes:
#   0  nothing due, purge refused for lack of go-ahead, or the stages that were due succeeded
#   1  operational error: missing env/URL, wrong role, PostgreSQL error, or the purge refused
#      because certified snapshots are incomplete after the window (needs the operator)
set -euo pipefail

umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

RETENTION_ENV_FILE="${RETENTION_ENV_FILE:-/etc/voting/migrate.env}"
RETENTION_GO_AHEAD_FILE="${RETENTION_GO_AHEAD_FILE:-/etc/voting/retention-go-ahead}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/voting}"
REQUIRED_ROLE='schema_owner'

log() {
    echo "[retention] $*" >&2
}

die() {
    log "ERROR: $*"
    exit 1
}

# --- Environment file and connection identity ---
[[ -e "${RETENTION_ENV_FILE}" ]] || die "RETENTION_ENV_FILE '${RETENTION_ENV_FILE}' not found (expected MIGRATE_DATABASE_URL in it)."
[[ -r "${RETENTION_ENV_FILE}" ]] || die "RETENTION_ENV_FILE '${RETENTION_ENV_FILE}' is not readable by $(id -un)."

set -a
# shellcheck disable=SC1090
source "${RETENTION_ENV_FILE}"
set +a

[[ -n "${MIGRATE_DATABASE_URL:-}" ]] || die "MIGRATE_DATABASE_URL is required (set it in RETENTION_ENV_FILE)."

# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"
pg_use_url "${MIGRATE_DATABASE_URL}"

CONNECTED_ROLE="$(psql -X -q -t -A -v ON_ERROR_STOP=1 -c 'SELECT current_user;' 2>/dev/null)" \
    || die "could not connect to PostgreSQL."
CONNECTED_ROLE="${CONNECTED_ROLE//[[:space:]]/}"
if [[ "${CONNECTED_ROLE}" != "${REQUIRED_ROLE}" ]]; then
    die "this script must run as ${REQUIRED_ROLE}, but the connection user is '${CONNECTED_ROLE}'."
fi

# --- Stage 1: read the schedule from the database ---
# status | election id | dispute_window_days | expired (database clock) | closed_at present
if ! STATE="$(psql -X -q -t -A -F '|' -v ON_ERROR_STOP=1 -c \
    "SELECT status, id, dispute_window_days,
            (closed_at IS NOT NULL
             AND clock_timestamp() >= closed_at + (dispute_window_days || ' days')::interval),
            closed_at IS NOT NULL
       FROM election LIMIT 1;" 2>/dev/null)"; then
    die "could not read the election schedule; see the PostgreSQL server log."
fi

if [[ -z "${STATE}" ]]; then
    log "no election row exists: nothing to do."
    exit 0
fi

IFS='|' read -r STATUS ELECTION_ID WINDOW_DAYS EXPIRED HAS_CLOSED_AT <<<"${STATE}"

if [[ "${STATUS}" != "closed" || "${HAS_CLOSED_AT}" != "t" ]]; then
    log "election is ${STATUS}, not closed: nothing to do."
    exit 0
fi
if [[ "${EXPIRED}" != "t" ]]; then
    log "dispute window of ${WINDOW_DAYS} days has not elapsed: nothing to do."
    exit 0
fi

log "dispute window of ${WINDOW_DAYS} days has elapsed."

# --- Stage 3: identifying-data purge, only with the operator's explicit go-ahead ---
go_ahead_present() {
    [[ -f "${RETENTION_GO_AHEAD_FILE}" && ! -L "${RETENTION_GO_AHEAD_FILE}" ]] || return 1
    local owner mode
    owner="$(stat -c '%u' "${RETENTION_GO_AHEAD_FILE}")" || return 1
    mode="$(stat -c '%a' "${RETENTION_GO_AHEAD_FILE}")" || return 1
    [[ "${owner}" == "$(id -u)" ]] || return 1
    # No group or other write bit.
    (( (8#${mode} & 8#022) == 0 )) || return 1
    return 0
}

EXIT_CODE=0
if go_ahead_present; then
    if ! PURGE="$(psql -X -q -t -A -v ON_ERROR_STOP=1 -c \
        "SELECT purge_identifying_data('${ELECTION_ID}'::uuid)->>'status';" 2>/dev/null)"; then
        die "purge_identifying_data failed; see the PostgreSQL server log."
    fi
    case "${PURGE}" in
        ok)
            # Counts of deleted rows are operational metadata and are read separately below.
            log "identifying data purged; permanent snapshots untouched."
            ;;
        incomplete_snapshots)
            log "ERROR: purge refused: certified tally and reconciliation snapshots are incomplete after the window; the chairman must certify."
            EXIT_CODE=1
            ;;
        dispute_window_not_elapsed | not_closed | no_election)
            log "purge refused by the database: ${PURGE}."
            ;;
        *)
            die "unexpected purge status '${PURGE}'; see the PostgreSQL server log."
            ;;
    esac
else
    log "identifying-data purge refused: no valid go-ahead file (${RETENTION_GO_AHEAD_FILE}); nothing deleted from the database."
fi

# --- Stage 4: every dump holding identifying data expires at the same absolute deadline ---
DELETED_DUMPS=0
if [[ -d "${BACKUP_DIR}" ]]; then
    while IFS= read -r -d '' dump; do
        rm -f -- "${dump}"
        DELETED_DUMPS=$((DELETED_DUMPS + 1))
    done < <(find "${BACKUP_DIR}" -maxdepth 1 -type f \
        \( -name '*.sql.gpg' -o -name '*.sql.gpg.tmp' -o -name '*.sql' \) -print0)
fi
log "encrypted dumps deleted: ${DELETED_DUMPS} (window ${WINDOW_DAYS} days)."

exit "${EXIT_CODE}"
