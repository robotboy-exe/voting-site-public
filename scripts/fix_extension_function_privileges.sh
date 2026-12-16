#!/usr/bin/env bash
# scripts/fix_extension_function_privileges.sh  (T272)
# Standalone, idempotent repair for an ALREADY-BUILT voting database: revoke EXECUTE on pgcrypto (and any
# other extension) functions from PUBLIC and from the application roles, grant it to schema_owner, and set
# default privileges so future superuser-created functions are born without PUBLIC EXECUTE.
# It runs db/bootstrap/0002_extension_function_privileges.sql, the same file bootstrap_db.sh runs.
#
# Usage:
#   scripts/fix_extension_function_privileges.sh --check <database> [superuser] [port] [host]   read-only
#   scripts/fix_extension_function_privileges.sh <database> [superuser] [port] [host]           apply
#
# Run it as the database superuser (default: postgres). Defaults: port 5432, host auto-detected as in
# bootstrap_db.sh. It changes privileges only: no table, row, role, password, migration or ledger is touched,
# so migration fingerprints are unaffected. The apply runs in one transaction (all or nothing), takes only
# short catalog locks and never disconnects anyone. It prints function counts and names, never secrets.
# Exit codes: 0 fixed / clean, 1 error, 2 (--check) a leak was found.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SQL_FILE="${REPO_ROOT}/db/bootstrap/0002_extension_function_privileges.sql"

CHECK_ONLY=0
if [[ "${1:-}" == "--check" ]]; then
    CHECK_ONLY=1
    shift
fi

die() { echo "ERROR: $*" >&2; exit 1; }

DB_NAME="${1:-}"
[[ -n "${DB_NAME}" ]] || die "usage: $0 [--check] <database> [superuser] [port] [host]"
[[ "${DB_NAME}" =~ ^[a-z_][a-z0-9_]*$ ]] || die "database name must be a lowercase PostgreSQL identifier."
case "${DB_NAME}" in
    postgres|template0|template1) die "database '${DB_NAME}' is a PostgreSQL internal database." ;;
esac
SUPERUSER="${2:-postgres}"
PGPORT="${3:-5432}"

if [[ -n "${4:-}" ]]; then
    PGHOST="$4"
else
    PGHOST="localhost"
    for sock_dir in /var/run/postgresql /tmp; do
        if [[ -S "${sock_dir}/.s.PGSQL.${PGPORT}" ]] && ! psql -X -h localhost -p "${PGPORT}" -U "${SUPERUSER}" -d postgres -c "" >/dev/null 2>&1; then
            PGHOST="${sock_dir}"
            break
        fi
    done
fi

[[ -f "${SQL_FILE}" ]] || die "missing ${SQL_FILE}"

q() { psql -X -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d "$1" -At -v ON_ERROR_STOP=1 -c "$2"; }

[[ "$(q postgres "SELECT rolsuper FROM pg_roles WHERE rolname = current_user")" == "t" ]] \
    || die "'${SUPERUSER}' is not a superuser; run this as postgres."
[[ "$(q postgres "SELECT count(*) FROM pg_database WHERE datname = '${DB_NAME}'")" == "1" ]] \
    || die "database '${DB_NAME}' does not exist."
[[ "$(q "${DB_NAME}" "SELECT count(*) FROM pg_roles WHERE rolname = 'schema_owner'")" == "1" ]] \
    || die "role schema_owner does not exist."

# Count extension functions (outside pg_catalog and information_schema) that PUBLIC or an app role can execute.
LEAK_SQL="SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND (has_function_privilege('public', p.oid, 'EXECUTE')
         OR EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname IN ('voter_app', 'admin_app', 'close_role', 'reporting')
                    AND has_function_privilege(r.oid, p.oid, 'EXECUTE')))"
TOTAL_SQL="SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')"

echo "==> Database '${DB_NAME}' on ${PGHOST}:${PGPORT} as '${SUPERUSER}'"
BEFORE="$(q "${DB_NAME}" "${LEAK_SQL}")"
echo "    extension functions: $(q "${DB_NAME}" "${TOTAL_SQL}"); executable by PUBLIC or an app role before: ${BEFORE}"

if [[ "${CHECK_ONLY}" == "1" ]]; then
    if [[ "${BEFORE}" != "0" ]]; then
        echo "FAIL: ${BEFORE} extension function(s) can be executed by PUBLIC or an application role." >&2
        exit 2
    fi
    echo "PASS: no extension function is executable by PUBLIC or an application role."
    exit 0
fi

psql -X -h "${PGHOST}" -p "${PGPORT}" -U "${SUPERUSER}" -d "${DB_NAME}" -1 -v ON_ERROR_STOP=1 -f "${SQL_FILE}"

AFTER="$(q "${DB_NAME}" "${LEAK_SQL}")"
echo "    executable by PUBLIC or an app role after: ${AFTER}"
[[ "${AFTER}" == "0" ]] || die "extension functions are still executable after the fix."
echo "==> Done. Re-running is safe and changes nothing."
