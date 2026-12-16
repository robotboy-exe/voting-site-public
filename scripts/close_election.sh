#!/usr/bin/env bash
# scripts/close_election.sh
#
# Scheduled close (FR-015, AGENTS.md "Close, tally, results"):
#   voting-close.timer -> voting-close.service -> this script, once a minute.
#
# It calls the canonical lifecycle function close_election(p_actor) as the close_role
# database role. The function -- not this script -- decides whether the close is due:
# it takes FOR UPDATE on the election row (so it waits for in-flight cast_vote), refuses
# unless status is 'open' and the database clock has reached closes_at + the frozen
# session_minutes window,
# and is idempotent once closed. Nothing here compares timestamps.
#
# Steps, per contracts/operations.md "scripts/close_election.sh":
#   1. Source CLOSE_ENV_FILE (production: /etc/voting/close.env, root:voting 0640).
#   2. Call close_election('scheduler') exactly once with ON_ERROR_STOP=1.
#   3. Log only the returned status, closed_at and the public roster_additions_hash.
#   4. Exit 0 for ok/already_closed, and 0 for the benign no-op statuses a one-a-minute
#      timer necessarily sees (too_early, not_open, no_election); non-zero for a real
#      error, so systemd records the failure.
#
# Secrets and credentials (variable names only; values are never printed or passed on a
# command line):
#   CLOSE_DATABASE_URL  close_role connection string, sourced from CLOSE_ENV_FILE. It is
#                       handed to libpq through PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE
#                       by scripts/pg_conn.sh, so the password never appears in psql's
#                       argv, in `ps`, or in the journal.
#
# What this script never logs: the connection string, the identifying
# reconciliation_addendum written by the same close transaction (matric numbers, emails),
# ballot data, codes or session tokens. Only status, closed_at and the public
# roster_additions_hash leave the database.
#
# Exit codes:
#   0  closed, already closed, or nothing to do yet
#   1  operational error (missing env file/URL, wrong role, PostgreSQL or function error,
#      unexpected status)
set -euo pipefail

# Close-time artifacts are sensitive; anything this script creates stays private.
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Production default; overridable so the same script runs against a scratch database.
CLOSE_ENV_FILE="${CLOSE_ENV_FILE:-/etc/voting/close.env}"

# The close must never run as the schema owner or as a request-serving role.
REQUIRED_ROLE='close_role'

# Actor recorded in the close admin_action by close_election.
SCHEDULER_ACTOR='scheduler'

log() {
    # Operational status only: never secrets, connection details, or voter data.
    echo "[close] $*" >&2
}

die() {
    log "ERROR: $*"
    exit 1
}

# --- 1. Environment file ---
if [[ ! -e "${CLOSE_ENV_FILE}" ]]; then
    die "CLOSE_ENV_FILE '${CLOSE_ENV_FILE}' not found (expected CLOSE_DATABASE_URL in it)."
fi
if [[ ! -r "${CLOSE_ENV_FILE}" ]]; then
    die "CLOSE_ENV_FILE '${CLOSE_ENV_FILE}' is not readable by $(id -un)."
fi

set -a
# shellcheck disable=SC1090
source "${CLOSE_ENV_FILE}"
set +a

if [[ -z "${CLOSE_DATABASE_URL:-}" ]]; then
    die "CLOSE_DATABASE_URL is required (set it in CLOSE_ENV_FILE)."
fi

# Parse the URL into libpq environment variables: no connection string in psql's argv.
# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"
pg_use_url "${CLOSE_DATABASE_URL}"

# --- 2. Assert the connection identity before touching the election ---
# A misconfigured URL (owner, voter_app, admin_app) must fail loudly rather than close
# the election as the wrong role.
CONNECTED_ROLE="$(psql -X -q -t -A -v ON_ERROR_STOP=1 \
    -c 'SELECT current_user;' 2>/dev/null)" || die "could not connect to PostgreSQL."
CONNECTED_ROLE="${CONNECTED_ROLE//[[:space:]]/}"
if [[ "${CONNECTED_ROLE}" != "${REQUIRED_ROLE}" ]]; then
    # The name of the role actually used is operational metadata, not a secret; the
    # connection string is never printed.
    die "this script must run as ${REQUIRED_ROLE}, but the connection user is '${CONNECTED_ROLE}'."
fi

# --- 3. One close_election('scheduler') call ---
# The function is called exactly once. Only the three public fields are selected out of
# its jsonb result, so the identifying addendum is never read by this script.
if ! RESULT="$(psql -X -q -t -A -F '|' -v ON_ERROR_STOP=1 -c \
    "SELECT closed->>'status', closed->>'closed_at', closed->>'roster_additions_hash'
       FROM (SELECT close_election('${SCHEDULER_ACTOR}') AS closed) AS call;" 2>/dev/null)"; then
    # psql's stderr can echo host, port, role and database names, so it is not
    # forwarded to the journal. The PostgreSQL log holds the detail for the operator.
    die "close_election failed; see the PostgreSQL server log."
fi

if [[ "${RESULT}" != *'|'* ]]; then
    die "close_election returned an empty or malformed result; see the PostgreSQL server log."
fi

STATUS="${RESULT%%|*}"
REST="${RESULT#*|}"
CLOSED_AT="${REST%%|*}"
ROSTER_ADDITIONS_HASH="${REST#*|}"

# --- 4. Report the outcome ---
case "${STATUS}" in
    ok)
        # closed_at and roster_additions_hash are publishable close evidence.
        log "closed (actor ${SCHEDULER_ACTOR}): closed_at=${CLOSED_AT} roster_additions_hash=${ROSTER_ADDITIONS_HASH}"
        ;;
    already_closed)
        log "already closed: nothing to do."
        ;;
    too_early)
        # Every run before T + the frozen session window lands here; it is not an error.
        log "not due yet: the database clock has not reached closes_at plus the frozen session window; nothing to do."
        ;;
    not_open)
        # Before the scheduled open, or after a cancelled election.
        log "election is not open: nothing to do."
        ;;
    no_election)
        log "WARNING: no election row exists; nothing to do."
        ;;
    *)
        die "unexpected close_election status '${STATUS}'; see the PostgreSQL server log."
        ;;
esac

exit 0
