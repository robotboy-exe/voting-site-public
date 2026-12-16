#!/usr/bin/env bash
# scripts/bootstrap_db.sh
# One-time database initialization script.
# Usage: ./scripts/bootstrap_db.sh <database_name> [superuser_name] [port] [host]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_NAME="${1:-voting_dev}"
PGPORT="${3:-5432}"

# Determine host default: use /var/run/postgresql or /tmp if socket is present there and localhost is unreachable
DEFAULT_HOST="localhost"
if [[ -z "${4:-}" ]]; then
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
PGHOST="${4:-${DEFAULT_HOST}}"

# Determine default superuser: postgres if reachable, otherwise current user
DEFAULT_SUPER="postgres"
if [[ -z "${2:-}" ]]; then
    if ! psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${DEFAULT_SUPER}" -d postgres -c "" >/dev/null 2>&1 </dev/null; then
        DEFAULT_SUPER="$(whoami)"
    fi
fi
SUPERUSER="${2:-${DEFAULT_SUPER}}"

refuse() {
    echo "REFUSED: $*" >&2
    exit 1
}

# 1. Unconditionally refuse reserved production database names and internal databases
case "${DB_NAME}" in
    voting|voting_prod|voting_production|postgres|template0|template1)
        refuse "database '${DB_NAME}' is reserved for production or PostgreSQL internals."
        ;;
esac

# 2. Refuse any environment URL that targets a reserved production database
for var in MIGRATE_DATABASE_URL PROBE_DATABASE_URL DATABASE_URL; do
    val="${!var:-}"
    if [[ -n "${val}" ]]; then
        without_query="${val%%\?*}"
        url_db="${without_query##*/}"
        case "${url_db}" in
            voting|voting_prod|voting_production)
                refuse "${var} points to reserved production database '${url_db}'."
                ;;
        esac
    fi
done

if [[ ! "${DB_NAME}" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "ERROR: database name must be a lowercase PostgreSQL identifier." >&2
    exit 1
fi

# 3. Check which cluster-wide roles are missing; require passwords ONLY for missing roles
existing_roles=$(psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -t -A -c \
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

echo "==> Bootstrapping database '${DB_NAME}' on ${PGHOST}:${PGPORT} as '${SUPERUSER}'..."

# 4. Create database if not exists
psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -tc \
  "SELECT 1 FROM pg_database WHERE datname = '${DB_NAME}'" | grep -q 1 || \
  psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -c "CREATE DATABASE ${DB_NAME};"

# 5. Run roles and bootstrap SQL (preserves existing roles/passwords; creates missing roles)
psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d "${DB_NAME}" -v ON_ERROR_STOP=1 -f "${REPO_ROOT}/db/bootstrap/0001_roles.sql"

# 5b. T272: no PUBLIC or app-role EXECUTE on extension (pgcrypto) functions; schema_owner keeps it.
#     Must run as the superuser that created the extension, after 0001_roles.sql.
psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d "${DB_NAME}" -X -v ON_ERROR_STOP=1 -f "${REPO_ROOT}/db/bootstrap/0002_extension_function_privileges.sql"

# 6. Transfer database ownership to schema_owner
psql -w -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d "${DB_NAME}" -v ON_ERROR_STOP=1 -c "ALTER DATABASE ${DB_NAME} OWNER TO schema_owner;"

# 7. Optional: display notice if conf.d PostgreSQL configuration is present
CONF_FILE="${REPO_ROOT}/db/conf.d/99-voting.conf"
if [ -f "${CONF_FILE}" ]; then
  echo "==> PostgreSQL settings template available at '${CONF_FILE}' (see contracts/operations.md for conf.d setup)."
fi

echo "==> Database '${DB_NAME}' bootstrapped successfully."
