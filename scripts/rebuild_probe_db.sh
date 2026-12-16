#!/usr/bin/env bash
# scripts/rebuild_probe_db.sh
# Rebuilds ONLY the approved voting_probe database, then migrates, seeds and
# verifies migration fingerprints.
#
# Cluster-wide roles, passwords and attributes are NEVER altered when rebuilding
# an existing cluster; password variables are required only for first-time
# creation of missing roles.
#
# Optional:
#   PROBE_SUPERUSER       superuser role used for drop/create (default: postgres or current user)
#   PROBE_PGHOST          PostgreSQL host (default: localhost or /tmp socket)
#   PROBE_PGPORT          PostgreSQL port (default: 5432)
#   MIGRATE_DATABASE_URL  schema_owner URL; its database must be voting_probe
#
# Production names and any URL whose database is not exactly voting_probe are
# refused before any drop or create. The script never edits a ledger to hide a
# mismatch; it exits non-zero instead.
set -euo pipefail

APPROVED_DB="voting_probe"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"
DB_NAME="${1:-${APPROVED_DB}}"
PGPORT="${PROBE_PGPORT:-5432}"

DEFAULT_HOST="localhost"
if [[ -z "${PROBE_PGHOST:-}" ]]; then
    if [[ -S "/var/run/postgresql/.s.PGSQL.${PGPORT}" ]]; then
        if ! psql -h localhost -p "${PGPORT}" -d postgres -c "" >/dev/null 2>&1; then
            DEFAULT_HOST="/var/run/postgresql"
        fi
    elif [[ -S "/tmp/.s.PGSQL.${PGPORT}" ]]; then
        if ! psql -h localhost -p "${PGPORT}" -d postgres -c "" >/dev/null 2>&1; then
            DEFAULT_HOST="/tmp"
        fi
    fi
fi
PGHOST="${PROBE_PGHOST:-${DEFAULT_HOST}}"

DEFAULT_SUPER="postgres"
if [[ -z "${PROBE_SUPERUSER:-}" ]]; then
    if ! psql -h "${PGHOST}" -p "${PGPORT}" -U "${DEFAULT_SUPER}" -d postgres -c "" >/dev/null 2>&1; then
        DEFAULT_SUPER="$(whoami)"
    fi
fi
SUPERUSER="${PROBE_SUPERUSER:-${DEFAULT_SUPER}}"

refuse() {
    echo "REFUSED: $*" >&2
    exit 1
}

if [[ "${DB_NAME}" != "${APPROVED_DB}" ]]; then
    refuse "only the approved test database '${APPROVED_DB}' may be rebuilt (got '${DB_NAME}')."
fi

case "${DB_NAME}" in
    voting|voting_prod|voting_production|postgres|template0|template1)
        refuse "database '${DB_NAME}' is reserved for production or PostgreSQL internals."
        ;;
esac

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

if [[ -n "${MIGRATE_DATABASE_URL:-}" ]]; then
    validate_url_database "MIGRATE_DATABASE_URL" "${MIGRATE_DATABASE_URL}"
fi
if [[ -n "${PROBE_DATABASE_URL:-}" ]]; then
    validate_url_database "PROBE_DATABASE_URL" "${PROBE_DATABASE_URL}"
fi
if [[ -n "${DATABASE_URL:-}" ]]; then
    validate_url_database "DATABASE_URL" "${DATABASE_URL}"
fi

if [[ -z "${MIGRATE_DATABASE_URL:-}" ]]; then
    if [[ "${PGHOST}" == /* ]]; then
        MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:${PGPORT}/${APPROVED_DB}?host=${PGHOST}"
    else
        MIGRATE_DATABASE_URL="postgresql://schema_owner@${PGHOST}:${PGPORT}/${APPROVED_DB}"
    fi
fi
export MIGRATE_DATABASE_URL
export PROBE_DATABASE_URL="${PROBE_DATABASE_URL:-${MIGRATE_DATABASE_URL}}"

# Only require password variables for roles that do not exist yet
existing_roles=$(psql -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -t -A -c \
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

echo "==> Rebuilding approved test database '${APPROVED_DB}' on ${PGHOST}:${PGPORT} as '${SUPERUSER}'..."
psql -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -v ON_ERROR_STOP=1 -c \
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${APPROVED_DB}' AND pid <> pg_backend_pid();" >/dev/null
dropdb -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" --if-exists "${APPROVED_DB}"

echo "==> Bootstrapping roles and database..."
"${REPO_ROOT}/scripts/bootstrap_db.sh" "${APPROVED_DB}" "${SUPERUSER}" "${PGPORT}" "${PGHOST}"

echo "==> Applying every current migration in filename order..."
"${REPO_ROOT}/scripts/migrate.sh"

echo "==> Loading test fixtures..."
# T186: seed through libpq environment variables, after asserting identity.
pg_use_url "${MIGRATE_DATABASE_URL}"
pg_assert_identity schema_owner "${APPROVED_DB}"
psql -X -v ON_ERROR_STOP=1 -f "${REPO_ROOT}/db/seed/test_election.sql" >/dev/null

echo "==> Comparing applied migration fingerprints..."
"${REPO_ROOT}/scripts/check_migration_fingerprints.sh"

echo "==> Rebuild of '${APPROVED_DB}' complete."
