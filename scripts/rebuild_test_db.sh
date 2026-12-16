#!/usr/bin/env bash
# scripts/rebuild_test_db.sh
# Rebuilds ONLY the approved voting_test database, then migrates and verifies
# migration fingerprints.
#
# Constraints & Guards (T178, T181):
# - Approves only 'voting_test' (not voting_probe).
# - Refuses voting, voting_prod, voting_production, postgres, template0 and template1,
#   and any database or environment URL naming them.
# - Requires an explicit '--confirm voting_test' argument to prevent accidental rebuilds.
# - Refuses while any other session is connected to the target database (NEVER terminates sessions).
# - Never alters existing cluster-wide roles, passwords or attributes (first-time role creation stays explicit).
# - Postgres OS user performs only database drop/creation and ownership assignment.
# - Root-orchestrated (or current caller) stage securely loads the root-owned mode-0600
#   /etc/voting/migrate.env and runs migrations and fingerprint checks as schema_owner.
# - Prints no secrets.
set -euo pipefail

APPROVED_DB="voting_test"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"

refuse() {
    echo "REFUSED: $*" >&2
    exit 1
}

# 1. Parse arguments: require --confirm voting_test
CONFIRMED=0
TARGET_DB=""
DB_ONLY=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --confirm)
            if [[ $# -lt 2 ]]; then
                refuse "--confirm requires database name argument."
            fi
            if [[ "$2" != "${APPROVED_DB}" ]]; then
                refuse "--confirm argument must be exactly '${APPROVED_DB}' (got '$2')."
            fi
            CONFIRMED=1
            shift 2
            ;;
        --db-only)
            DB_ONLY=1
            shift
            ;;
        *)
            if [[ -z "${TARGET_DB}" ]]; then
                TARGET_DB="$1"
                shift
            else
                refuse "unexpected extra argument: $1"
            fi
            ;;
    esac
done

if [[ "${CONFIRMED}" -ne 1 ]]; then
    refuse "rebuilding '${APPROVED_DB}' requires explicit '--confirm ${APPROVED_DB}'."
fi

DB_NAME="${TARGET_DB:-${APPROVED_DB}}"

if [[ "${DB_NAME}" != "${APPROVED_DB}" ]]; then
    refuse "only the approved test database '${APPROVED_DB}' may be rebuilt (got '${DB_NAME}')."
fi

# 2. Refuse reserved production and template databases
case "${DB_NAME}" in
    voting|voting_prod|voting_production|postgres|template0|template1|voting_probe)
        refuse "database '${DB_NAME}' cannot be rebuilt by this script."
        ;;
esac

# 3. Connection and superuser settings
PGPORT="${TEST_PGPORT:-5432}"

DEFAULT_HOST="localhost"
if [[ -z "${TEST_PGHOST:-}" ]]; then
    if [[ -S "/var/run/postgresql/.s.PGSQL.${PGPORT}" ]]; then
        if ! PGCONNECT_TIMEOUT=5 psql -w -h localhost -p "${PGPORT}" -d postgres -c "" >/dev/null 2>&1 </dev/null; then
            DEFAULT_HOST="/var/run/postgresql"
        fi
    elif [[ -S "/tmp/.s.PGSQL.${PGPORT}" ]]; then
        if ! PGCONNECT_TIMEOUT=5 psql -w -h localhost -p "${PGPORT}" -d postgres -c "" >/dev/null 2>&1 </dev/null; then
            DEFAULT_HOST="/tmp"
        fi
    fi
fi
PGHOST="${TEST_PGHOST:-${DEFAULT_HOST}}"

DEFAULT_SUPER="postgres"
SUPERUSER="${TEST_SUPERUSER:-${DEFAULT_SUPER}}"

su_cmd() {
    if [[ "$(id -u)" -eq 0 ]] && command -v runuser >/dev/null 2>&1 && [[ -n "${SUPERUSER:-}" ]] && id -u "${SUPERUSER}" >/dev/null 2>&1; then
        runuser -u "${SUPERUSER}" -- "$@"
    else
        "$@"
    fi
}

if [[ -z "${TEST_SUPERUSER:-}" ]]; then
    probe_err=""
    if ! probe_err="$(su_cmd psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -c "" </dev/null 2>&1)"; then
        DEFAULT_SUPER="$(whoami)"
        SUPERUSER="${DEFAULT_SUPER}"
        fallback_err=""
        if ! fallback_err="$(su_cmd psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -c "" </dev/null 2>&1)"; then
            refuse "cannot connect to PostgreSQL as superuser on ${PGHOST}:${PGPORT} ('postgres' failed: ${probe_err}; '${SUPERUSER}' failed: ${fallback_err})."
        fi
    fi
else
    probe_err=""
    if ! probe_err="$(su_cmd psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -c "" </dev/null 2>&1)"; then
        refuse "cannot connect to PostgreSQL as specified superuser '${SUPERUSER}' on ${PGHOST}:${PGPORT}: ${probe_err}"
    fi
fi

# 4. Check if other sessions are connected to target database; refuse if connected (never terminate)
db_exists=$(su_cmd psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -t -A -c \
    "SELECT 1 FROM pg_database WHERE datname = '${APPROVED_DB}';" 2>/dev/null || true)

if [[ "${db_exists}" == "1" ]]; then
    active_sessions=$(su_cmd psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -t -A -c \
        "SELECT count(*) FROM pg_stat_activity WHERE datname = '${APPROVED_DB}' AND pid <> pg_backend_pid();" 2>/dev/null || echo "0")
    if [[ "${active_sessions}" -gt 0 ]]; then
        refuse "${active_sessions} active session(s) connected to '${APPROVED_DB}'. Sessions must not be terminated; stop services and callers before rebuild."
    fi
fi

# 5. Check existing cluster roles (never alter existing passwords or attributes)
existing_roles=$(su_cmd psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -t -A -c \
    "SELECT rolname FROM pg_roles WHERE rolname IN ('schema_owner', 'voter_app', 'admin_app', 'reporting', 'close_role');" 2>/dev/null || true)

for role in schema_owner voter_app admin_app reporting close_role; do
    if ! echo "${existing_roles}" | grep -qw "${role}"; then
        case "${role}" in
            schema_owner) var="SCHEMA_OWNER_DB_PASSWORD" ;;
            voter_app) var="VOTER_APP_DB_PASSWORD" ;;
            admin_app) var="ADMIN_APP_DB_PASSWORD" ;;
            reporting) continue ;;  # dormant, passwordless NOLOGIN role: no password is ever required
            close_role) var="CLOSE_ROLE_DB_PASSWORD" ;;
        esac
        if [[ -z "${!var:-}" ]]; then
            refuse "${var} environment variable is required to create missing role '${role}'."
        fi
    fi
done

# 6. Drop and recreate database (superuser/postgres stage)
echo "==> Rebuilding approved test database '${APPROVED_DB}' on ${PGHOST}:${PGPORT} as '${SUPERUSER}'..."
su_cmd dropdb -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" --if-exists "${APPROVED_DB}"

BOOTSTRAP_SCRIPT="${REPO_ROOT}/scripts/bootstrap_db.sh"
if [[ "$(id -u)" -eq 0 ]] && command -v runuser >/dev/null 2>&1 && id -u "${SUPERUSER}" >/dev/null 2>&1; then
    if ! runuser -u "${SUPERUSER}" -- test -x "${BOOTSTRAP_SCRIPT}"; then
        refuse "superuser '${SUPERUSER}' cannot execute '${BOOTSTRAP_SCRIPT}' (path is not traversable or executable; ensure repository directory has execute permissions for '${SUPERUSER}')."
    fi
fi

echo "==> Bootstrapping roles and database '${APPROVED_DB}'..."
su_cmd "${BOOTSTRAP_SCRIPT}" "${APPROVED_DB}" "${SUPERUSER}" "${PGPORT}" "${PGHOST}"

if [[ "${DB_ONLY}" -eq 1 ]]; then
    echo "==> Database creation stage complete for '${APPROVED_DB}'."
    exit 0
fi

# 7. Migration and verification stage (schema_owner)
# Securely load root-owned mode-0600 /etc/voting/migrate.env if MIGRATE_DATABASE_URL not set in env
validate_url_database() {
    local variable_name="$1"
    local url_value="$2"
    local without_query="${url_value%%\?*}"
    local query=""
    local url_db=""

    if [[ "${url_value}" == *"?"* ]]; then
        query="${url_value#*\?}"
    fi
    if [[ "${query}" == *"dbname="* || "${query}" == *"service="* ]]; then
        refuse "${variable_name} must not override the database via dbname= or service=."
    fi
    url_db="${without_query##*/}"
    case "${url_db}" in
        voting|voting_prod|voting_production)
            refuse "${variable_name} points to reserved production database '${url_db}'."
            ;;
    esac
    if [[ "${url_db}" != "${APPROVED_DB}" ]]; then
        refuse "${variable_name} points at database '${url_db}', not '${APPROVED_DB}'."
    fi
}

MIGRATE_ENV_FILE="${MIGRATE_ENV_FILE:-/etc/voting/migrate.env}"
if [[ -z "${MIGRATE_DATABASE_URL:-}" ]]; then
    if [[ ! -f "${MIGRATE_ENV_FILE}" ]]; then
        refuse "MIGRATE_DATABASE_URL is unset and ${MIGRATE_ENV_FILE} is missing. Provide MIGRATE_DATABASE_URL or create ${MIGRATE_ENV_FILE}."
    fi
    if [[ ! -r "${MIGRATE_ENV_FILE}" ]]; then
        refuse "MIGRATE_DATABASE_URL is unset and ${MIGRATE_ENV_FILE} is not readable."
    fi
    # Check permissions if root
    if [[ "$(id -u)" -eq 0 ]]; then
        stat_out=$(stat -c "%u %g %a" "${MIGRATE_ENV_FILE}" 2>/dev/null || stat -f "%u %g %Mp%Lp" "${MIGRATE_ENV_FILE}" 2>/dev/null || true)
        if [[ -n "${stat_out}" ]]; then
            read -r f_uid f_gid f_mode <<< "${stat_out}"
            if [[ "${f_uid}" -ne 0 || "${f_gid}" -ne 0 || "${f_mode}" != "600" ]]; then
                refuse "${MIGRATE_ENV_FILE} must be owned by root:root with mode 0600 (got uid=${f_uid} gid=${f_gid} mode=${f_mode})."
            fi
        fi
    fi
    set -a
    # shellcheck disable=SC1090
    source "${MIGRATE_ENV_FILE}"
    set +a
    if [[ -z "${MIGRATE_DATABASE_URL:-}" ]]; then
        refuse "MIGRATE_DATABASE_URL is unset in environment and not set by ${MIGRATE_ENV_FILE}."
    fi
fi

if [[ -n "${MIGRATE_DATABASE_URL:-}" ]]; then
    validate_url_database "MIGRATE_DATABASE_URL" "${MIGRATE_DATABASE_URL}"
fi
if [[ -n "${DATABASE_URL:-}" ]]; then
    validate_url_database "DATABASE_URL" "${DATABASE_URL}"
fi

export MIGRATE_DATABASE_URL

echo "==> Applying migrations in filename order as schema_owner..."
MIGRATE_DATABASE_URL="${MIGRATE_DATABASE_URL}" "${REPO_ROOT}/scripts/migrate.sh"

echo "==> Comparing applied migration fingerprints..."
"${REPO_ROOT}/scripts/check_migration_fingerprints.sh" --database-url "${MIGRATE_DATABASE_URL}"

# 8. Rehearsal initializer: singleton draft election in voting_test (T320)
# Mirroring create_production_db.sh, insert one clean draft election row with no
# dummy candidates or voters. Refuses unless database is exactly voting_test.
echo "==> Initializing rehearsal singleton draft election..."
if [[ "${APPROVED_DB}" != "voting_test" || "${DB_NAME}" != "voting_test" ]]; then
    refuse "rehearsal initializer refuses database '${DB_NAME}'; only 'voting_test' is permitted."
fi
case "${DB_NAME}" in
    voting|voting_prod|voting_production)
        refuse "rehearsal initializer refuses production database '${DB_NAME}'."
        ;;
esac

owner_sql() {
    (
        unset PGHOST PGPORT PGUSER PGDATABASE
        pg_use_url "${MIGRATE_DATABASE_URL}"
        pg_assert_identity schema_owner "voting_test"
        psql -X -q -At -v ON_ERROR_STOP=1 "$@"
    )
}

REHEARSAL_ELECTION_NAME="${REHEARSAL_ELECTION_NAME:-Rehearsal Election}"
REHEARSAL_OPENS_AT="${REHEARSAL_OPENS_AT:-2026-11-09T09:00:00+01:00}"

owner_sql -v name="${REHEARSAL_ELECTION_NAME}" -v opens="${REHEARSAL_OPENS_AT}" <<'SQL'
INSERT INTO election (name, status, scheduled_opens_at)
VALUES (:'name', 'draft', :'opens'::timestamptz);
SQL

ZERO="$(owner_sql <<'SQL'
SELECT (SELECT count(*) FROM election WHERE status = 'draft')::text || '|' ||
       (SELECT count(*) FROM election)::text || '|' ||
       (SELECT count(*) FROM voter WHERE has_voted)::text || '|' ||
       (SELECT count(*) FROM selection)::text;
SQL
)"
[[ "${ZERO}" == "1|1|0|0" ]] || refuse "zero proof failed on '${DB_NAME}' (draft|elections|voted|ballot rows = ${ZERO})."

ELECTION_ID="$(owner_sql <<<"SELECT id FROM election;")"
echo "==> Rehearsal draft election ${ELECTION_ID} initialized in '${DB_NAME}'."

echo "==> Rebuild of '${APPROVED_DB}' complete."
