#!/usr/bin/env bash
# scripts/create_production_db.sh  (T167)
# Creates the FRESH production election database and its singleton draft election.
# Non-destructive: it never drops, truncates, renames or alters an existing database.
#
# Nothing happens without the operator's explicit go-ahead, passed as the exact phrase
#   --go-ahead "OPERATOR-GO-AHEAD: create production database <name>"
# Without it the script refuses (exit 4). --dry-run prints the plan and makes no
# connection, reads no secret and writes no file.
#
# Usage:
#   scripts/create_production_db.sh --dry-run [--database NAME]
#   scripts/create_production_db.sh --go-ahead "<phrase>" \
#       --expected-commit <40-hex> --expected-manifest-sha256 <64-hex> \
#       --election-name "<name>" --scheduled-opens-at "<timestamptz>" \
#       [--database voting_production] [--env-dir /etc/voting] \
#       [--record-file /etc/voting/production-creation.record] \
#       [--superuser postgres] [--pghost HOST] [--pgport 5432]
#
# Exit codes: 0 done or dry-run; 1 precondition or step failure; 2 not a production
# name (test databases are refused); 3 database already exists (recovery needs
# the operator's separate authorization; this script has no recovery path); 4 no go-ahead.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"

DB_NAME="voting_production"
GO_AHEAD=""
DRY_RUN=0
EXPECTED_COMMIT=""
EXPECTED_MANIFEST=""
ELECTION_NAME=""
OPENS_AT=""
ENV_DIR="/etc/voting"
RECORD_FILE=""
SUPERUSER="postgres"
SU_HOST=""
SU_PORT="5432"

refuse() {
    local code="$1"
    shift
    echo "REFUSED: $*" >&2
    exit "${code}"
}

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

usage() {
    sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --database) DB_NAME="${2:?--database needs a value}"; shift 2 ;;
        --go-ahead) GO_AHEAD="${2:?--go-ahead needs a value}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --expected-commit) EXPECTED_COMMIT="${2:?needs a value}"; shift 2 ;;
        --expected-manifest-sha256) EXPECTED_MANIFEST="${2:?needs a value}"; shift 2 ;;
        --election-name) ELECTION_NAME="${2:?needs a value}"; shift 2 ;;
        --scheduled-opens-at) OPENS_AT="${2:?needs a value}"; shift 2 ;;
        --env-dir) ENV_DIR="${2:?needs a value}"; shift 2 ;;
        --record-file) RECORD_FILE="${2:?needs a value}"; shift 2 ;;
        --superuser) SUPERUSER="${2:?needs a value}"; shift 2 ;;
        --pghost) SU_HOST="${2:?needs a value}"; shift 2 ;;
        --pgport) SU_PORT="${2:?needs a value}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "ERROR: unknown argument: $1" >&2; usage >&2; exit 1 ;;
    esac
done

RECORD_FILE="${RECORD_FILE:-${ENV_DIR}/production-creation.record}"
REQUIRED_PHRASE="OPERATOR-GO-AHEAD: create production database ${DB_NAME}"

# 1. Only the reserved production names may ever be created here. Every test, dev,
#    probe, scratch or template database is refused before anything else happens.
case "${DB_NAME}" in
    voting|voting_prod|voting_production) ;;
    *) refuse 2 "'${DB_NAME}' is not a production database name; test and internal databases are never created or touched by this script." ;;
esac

# 2. Dry run: print the plan only. No connection, no secret read, no file written.
if [[ "${DRY_RUN}" -eq 1 ]]; then
    cat <<PLAN
DRY RUN: no connection is made and nothing is changed.
Plan for production database '${DB_NAME}':
  1. require the go-ahead phrase, a clean tree at --expected-commit, and the
     migration manifest sha256 equal to --expected-manifest-sha256
  2. check the service database targets in ${ENV_DIR} name '${DB_NAME}' and the
     right role (schema_owner, voter_app, admin_app, close_role)
  3. refuse if '${DB_NAME}' already exists or ${RECORD_FILE} exists
  4. CREATE DATABASE '${DB_NAME}', run db/bootstrap/0001_roles.sql and db/bootstrap/0002_extension_function_privileges.sql, set owner schema_owner
  5. apply the final migrations with scripts/migrate.sh, then compare fingerprints
     with scripts/check_migration_fingerprints.sh --production
  6. insert the singleton election in status 'draft'
  7. prove 0 voters marked voted and 0 ballot rows, and exactly 1 draft election
  8. write the non-secret record file (commit, fingerprints, election id)
Required go-ahead phrase: ${REQUIRED_PHRASE}
Never done by this script: drop, truncate, role changes, opening the election.
PLAN
    exit 0
fi

# 3. Explicit go-ahead. It is the operator's to give; this script cannot supply it.
if [[ -z "${GO_AHEAD}" ]]; then
    refuse 4 "no go-ahead given. Production is created only with the operator's explicit go-ahead phrase."
fi
if [[ "${GO_AHEAD}" != "${REQUIRED_PHRASE}" ]]; then
    refuse 4 "the go-ahead phrase does not match. Nothing was created."
fi

# 4. Required inputs.
[[ "${EXPECTED_COMMIT}" =~ ^[0-9a-f]{40}$ ]] || fail "--expected-commit must be a 40-hex commit."
[[ "${EXPECTED_MANIFEST}" =~ ^[0-9a-f]{64}$ ]] || fail "--expected-manifest-sha256 must be 64 lowercase hex."
[[ -n "${ELECTION_NAME}" ]] || fail "--election-name is required."
[[ -n "${OPENS_AT}" ]] || fail "--scheduled-opens-at is required."

# 5. Code identity: clean tree at the approved commit, approved migration set.
cd "${REPO_ROOT}"
[[ -z "$(git status --porcelain)" ]] || fail "working tree is not clean."
HEAD_COMMIT="$(git rev-parse HEAD)"
[[ "${HEAD_COMMIT}" == "${EXPECTED_COMMIT}" ]] || fail "HEAD ${HEAD_COMMIT} is not the approved commit ${EXPECTED_COMMIT}."
MANIFEST_SHA256="$("${REPO_ROOT}/scripts/check_migration_fingerprints.sh" --no-compare --no-write | sed -n 's/^manifest_sha256=//p')"
[[ "${MANIFEST_SHA256}" == "${EXPECTED_MANIFEST}" ]] || fail "migration manifest ${MANIFEST_SHA256} is not the approved ${EXPECTED_MANIFEST}."

# 6. Service database targets. Values are read without sourcing and never printed.
env_value() {
    python3 - "$1" "$2" <<'PY'
import sys
path, var = sys.argv[1], sys.argv[2]
val = ""
with open(path, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if line.startswith(var + "="):
            val = line[len(var) + 1:].strip().strip("'\"")
print(val)
PY
}

url_role_db() {
    python3 - "$1" <<'PY'
import sys, urllib.parse
p = urllib.parse.urlsplit(sys.argv[1])
q = urllib.parse.parse_qs(p.query)
role = (q.get("user") or [urllib.parse.unquote(p.username or "")])[-1]
db = (q.get("dbname") or [urllib.parse.unquote(p.path.lstrip("/"))])[-1]
print(role + "|" + db)
PY
}

check_target() {
    local file="$1" var="$2" want_role="$3" url got
    [[ -f "${ENV_DIR}/${file}" ]] || fail "${ENV_DIR}/${file} is missing."
    url="$(env_value "${ENV_DIR}/${file}" "${var}")"
    [[ -n "${url}" ]] || fail "${var} is not set in ${ENV_DIR}/${file}."
    got="$(url_role_db "${url}")"
    [[ "${got}" == "${want_role}|${DB_NAME}" ]] \
        || fail "${var} in ${file} must target role '${want_role}' on '${DB_NAME}' (got role '${got%%|*}' on '${got#*|}')."
}

check_target migrate.env MIGRATE_DATABASE_URL schema_owner
check_target voting.env DATABASE_URL_VOTER voter_app
check_target voting.env DATABASE_URL_ADMIN admin_app
check_target close.env CLOSE_DATABASE_URL close_role

# 7. Superuser checks: the database must not exist, the cluster roles must.
if [[ -z "${SU_HOST}" ]]; then
    if [[ -S "/var/run/postgresql/.s.PGSQL.${SU_PORT}" ]]; then
        SU_HOST="/var/run/postgresql"
    elif [[ -S "/tmp/.s.PGSQL.${SU_PORT}" ]]; then
        SU_HOST="/tmp"
    else
        SU_HOST="localhost"
    fi
fi

if [[ "$(id -u)" -eq 0 ]] && command -v runuser >/dev/null 2>&1; then
    if ! id -u "${SUPERUSER}" >/dev/null 2>&1; then
        fail "superuser '${SUPERUSER}' is not a valid system user."
    fi
fi

su_psql() {
    if [[ "$(id -u)" -eq 0 ]] && command -v runuser >/dev/null 2>&1 && id -u "${SUPERUSER}" >/dev/null 2>&1; then
        runuser -u "${SUPERUSER}" -- psql -w -X -h "${SU_HOST}" -p "${SU_PORT}" -U "${SUPERUSER}" -v ON_ERROR_STOP=1 "$@"
    else
        psql -w -X -h "${SU_HOST}" -p "${SU_PORT}" -U "${SUPERUSER}" -v ON_ERROR_STOP=1 "$@"
    fi
}

[[ ! -e "${RECORD_FILE}" ]] || refuse 3 "${RECORD_FILE} already exists; production was created before. Recovery needs the operator's separate authorization."

probe_err=""
if ! probe_err="$(su_psql -d postgres -c "" </dev/null 2>&1)"; then
    refuse 1 "cannot connect to PostgreSQL as superuser '${SUPERUSER}' on ${SU_HOST}:${SU_PORT}: ${probe_err}"
fi

exists="$(su_psql -d postgres -At -c "SELECT 1 FROM pg_database WHERE datname = '${DB_NAME}'")"
[[ -z "${exists}" ]] || refuse 3 "database '${DB_NAME}' already exists. This script never reuses, drops or repairs it; recovery needs the operator's separate authorization."
expected_roles=$(cat <<'EOF'
admin_app|t|f|f|f|f|f
close_role|t|f|f|f|f|f
reporting|f|f|f|f|f|f
schema_owner|t|f|t|f|f|f
voter_app|t|f|f|f|f|f
EOF
)
actual_roles="$(su_psql -d postgres -At -c "SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolreplication FROM pg_roles WHERE rolname IN ('schema_owner','voter_app','admin_app','reporting','close_role') ORDER BY rolname;")"
if [[ "${actual_roles}" != "${expected_roles}" ]]; then
    fail "cluster role attributes must match least-privilege matrix (schema_owner LOGIN CREATEDB; voter_app, admin_app, close_role LOGIN only; reporting NOLOGIN; none elevated). Expected:\n${expected_roles}\nGot:\n${actual_roles}"
fi

ROLES_BOOTSTRAP="${REPO_ROOT}/db/bootstrap/0001_roles.sql"
EXT_BOOTSTRAP="${REPO_ROOT}/db/bootstrap/0002_extension_function_privileges.sql"
if [[ "$(id -u)" -eq 0 ]] && command -v runuser >/dev/null 2>&1 && id -u "${SUPERUSER}" >/dev/null 2>&1; then
    for bootstrap_file in "${ROLES_BOOTSTRAP}" "${EXT_BOOTSTRAP}"; do
        if ! runuser -u "${SUPERUSER}" -- test -r "${bootstrap_file}"; then
            refuse 1 "superuser '${SUPERUSER}' cannot read '${bootstrap_file}' (path is not traversable or readable; ensure repository directory has read and execute permissions for '${SUPERUSER}')."
        fi
    done
fi

# 8. Create. From here on nothing is rolled back automatically: a half-built
#    production database is reported, never removed.
echo "==> Creating production database '${DB_NAME}'"
su_psql -d postgres -c "CREATE DATABASE ${DB_NAME}"
su_psql -d "${DB_NAME}" -f "${ROLES_BOOTSTRAP}"
su_psql -d "${DB_NAME}" -f "${EXT_BOOTSTRAP}"
su_psql -d "${DB_NAME}" -c "ALTER DATABASE ${DB_NAME} OWNER TO schema_owner"

# 9. Migrations as schema_owner, using the URL and secret from migrate.env.
MIG_URL="$(env_value "${ENV_DIR}/migrate.env" MIGRATE_DATABASE_URL)"
MIG_PW="$(env_value "${ENV_DIR}/migrate.env" PGPASSWORD)"
run_as_owner() {
    (
        unset PGHOST PGPORT PGUSER PGDATABASE PGPASSWORD
        [[ -z "${MIG_PW}" ]] || export PGPASSWORD="${MIG_PW}"
        export MIGRATE_DATABASE_URL="${MIG_URL}"
        "$@"
    )
}
run_as_owner "${REPO_ROOT}/scripts/migrate.sh"
run_as_owner "${REPO_ROOT}/scripts/check_migration_fingerprints.sh" --production --no-write

# 10. Singleton election (draft), then the zero proof, all as schema_owner.
owner_sql() {
    (
        unset PGHOST PGPORT PGUSER PGDATABASE PGPASSWORD
        [[ -z "${MIG_PW}" ]] || export PGPASSWORD="${MIG_PW}"
        pg_use_url "${MIG_URL}"
        pg_assert_identity schema_owner "${DB_NAME}"
        psql -w -X -q -At -v ON_ERROR_STOP=1 "$@"
    )
}
owner_sql -v name="${ELECTION_NAME}" -v opens="${OPENS_AT}" <<'SQL'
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
[[ "${ZERO}" == "1|1|0|0" ]] || fail "zero proof failed (draft|elections|voted|ballot rows = ${ZERO}). Do not open. Nothing was removed; this needs the operator."

ELECTION_ID="$(owner_sql <<<"SELECT id FROM election;")"
DB_TIME="$(owner_sql <<<"SELECT to_char(clock_timestamp(), 'YYYY-MM-DD\"T\"HH24:MI:SSOF');")"

# 11. Non-secret record: no URL, no password, no voter or ballot data.
umask 077
{
    echo "database=${DB_NAME}"
    echo "created_at=${DB_TIME}"
    echo "commit=${HEAD_COMMIT}"
    echo "manifest_sha256=${MANIFEST_SHA256}"
    echo "election_id=${ELECTION_ID}"
    echo "voters_marked_voted=0"
    echo "ballot_rows=0"
    (cd "${REPO_ROOT}/db/migrations" && sha256sum -- *.sql | sed 's/^/migration /')
} > "${RECORD_FILE}"

echo "PASS  production database '${DB_NAME}' created, owner schema_owner"
echo "PASS  migrations applied, fingerprints match (manifest_sha256=${MANIFEST_SHA256})"
echo "PASS  singleton election ${ELECTION_ID} in status draft"
echo "PASS  zero proof: 0 voters marked voted, 0 ballot rows"
echo "RECORD ${RECORD_FILE}  (copy commit and manifest into PROGRESS.md; do not open yet)"
