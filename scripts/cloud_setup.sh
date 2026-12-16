#!/usr/bin/env bash
# scripts/cloud_setup.sh
# Repeatable throwaway development setup for Claude Code cloud VMs (Ubuntu, run as root).
#
# What it does (every step is safe to re-run):
#   1. Installs PostgreSQL 18.6 from the npm package @embedded-postgres/linux-x64
#      (version 18.6.0-beta.19) into /opt/pg18, after hydrating the package's symlinks.
#      NOTE: only the server binaries (postgres, initdb, pg_ctl) are version 18.6.
#      psql and pg_dump are the system client tools and stay at version 16; they
#      talk to the 18.6 server without problems for everything this repo does.
#   2. Creates a cluster in /tmp/pg18/data owned by the postgres OS user, Unix socket in
#      /tmp, port 5432, no TCP listener, with the logging settings required by
#      specs/001-online-student-election/contracts/operations.md (including
#      log_min_error_statement = panic). pg_hba.conf is `trust` on the socket.
#      THROWAWAY USE ONLY: trust authentication must never be used on the real VM.
#   3. Bootstraps voting_dev and voting_probe with role passwords generated at run time.
#      The passwords live only in this process's environment; they are never written to
#      the repository or to disk by this script and never printed.
#   4. Migrates both databases with the repo's own scripts (voting_probe is also seeded
#      by scripts/rebuild_probe_db.sh), creates the ignored .venv from requirements.txt.
#   5. Prints PASS or FAIL for each readiness item. Exit status is non-zero on any FAIL.
#
# Contains no secrets. Usage: sudo ./scripts/cloud_setup.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PG_NPM_PACKAGE="@embedded-postgres/linux-x64"
PG_NPM_VERSION="18.6.0-beta.19"
PG_PREFIX="/opt/pg18"
PG_RUN="/tmp/pg18"
PGDATA="${PG_RUN}/data"
PGLOG="${PG_RUN}/postgres.log"
PGSOCK="/tmp"
PGPORT_NUM=5432
export LD_LIBRARY_PATH="${PG_PREFIX}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: run as root." >&2
    exit 1
fi
if ! getent passwd postgres >/dev/null; then
    echo "ERROR: the postgres OS user does not exist." >&2
    exit 1
fi

as_pg() { runuser -u postgres -- env "LD_LIBRARY_PATH=${LD_LIBRARY_PATH}" "$@"; }

# ---------------------------------------------------------------- 1. install
echo "==> [1/5] PostgreSQL ${PG_NPM_VERSION} binaries"
if [[ -x "${PG_PREFIX}/bin/postgres" ]] && "${PG_PREFIX}/bin/postgres" --version | grep -q ' 18\.6'; then
    echo "    already installed in ${PG_PREFIX}"
else
    command -v npm >/dev/null || { echo "ERROR: npm is required" >&2; exit 1; }
    WORK="$(mktemp -d)"
    trap 'rm -rf "${WORK}"' EXIT
    (
        cd "${WORK}"
        npm init -y >/dev/null
        npm install --no-audit --no-fund "${PG_NPM_PACKAGE}@${PG_NPM_VERSION}" >/dev/null
        PKG="${WORK}/node_modules/${PG_NPM_PACKAGE}"
        # npm's postinstall already does this; run it again so a --ignore-scripts config cannot skip it.
        (cd "${PKG}" && node scripts/hydrate-symlinks.js)
        rm -rf "${PG_PREFIX}"
        mkdir -p "${PG_PREFIX}"
        cp -a "${PKG}/native/." "${PG_PREFIX}/"
    )
    rm -rf "${WORK}"
    trap - EXIT
    chmod -R a+rX "${PG_PREFIX}"
fi
"${PG_PREFIX}/bin/postgres" --version

# ---------------------------------------------------------------- 2. cluster
echo "==> [2/5] Cluster in ${PGDATA} (socket ${PGSOCK}, port ${PGPORT_NUM})"
mkdir -p "${PG_RUN}"
chown postgres:postgres "${PG_RUN}"
chmod 0755 "${PG_RUN}"

if [[ ! -f "${PGDATA}/PG_VERSION" ]]; then
    as_pg "${PG_PREFIX}/bin/initdb" -D "${PGDATA}" -U postgres --auth=trust -E UTF8 --locale=C.UTF-8 >/dev/null
fi

# Regenerate the settings and hba file every run so they cannot drift.
cat > "${PGDATA}/voting-cloud.conf" <<EOF
# Written by scripts/cloud_setup.sh. Throwaway cluster; values from contracts/operations.md.
listen_addresses = ''
unix_socket_directories = '${PGSOCK}'
port = ${PGPORT_NUM}
# Election timezone (Africa/Lagos, as on the VM); probe 41 asserts defaults render as +01.
timezone = 'Africa/Lagos'
shared_buffers = 128MB
max_connections = 20
work_mem = 4MB
maintenance_work_mem = 64MB
effective_cache_size = 256MB
wal_buffers = 4MB
max_wal_size = 256MB
checkpoint_timeout = 15min
log_statement = none
log_min_error_statement = panic
log_parameter_max_length = 0
log_parameter_max_length_on_error = 0
log_min_duration_statement = -1
track_commit_timestamp = off
log_connections = on
EOF
grep -qxF "include_if_exists = 'voting-cloud.conf'" "${PGDATA}/postgresql.conf" \
    || echo "include_if_exists = 'voting-cloud.conf'" >> "${PGDATA}/postgresql.conf"
printf '# THROWAWAY: trust on the Unix socket only. Never use on the real VM.\nlocal all all trust\n' > "${PGDATA}/pg_hba.conf"
chown postgres:postgres "${PGDATA}/voting-cloud.conf" "${PGDATA}/pg_hba.conf"

if as_pg "${PG_PREFIX}/bin/pg_ctl" -D "${PGDATA}" status >/dev/null 2>&1; then
    as_pg "${PG_PREFIX}/bin/pg_ctl" -D "${PGDATA}" -l "${PGLOG}" -w restart >/dev/null
else
    rm -f "${PGSOCK}/.s.PGSQL.${PGPORT_NUM}" "${PGSOCK}/.s.PGSQL.${PGPORT_NUM}.lock"
    as_pg "${PG_PREFIX}/bin/pg_ctl" -D "${PGDATA}" -l "${PGLOG}" -w start >/dev/null
fi
echo "    server running"

# ---------------------------------------------------------------- 3. databases
echo "==> [3/5] Databases voting_dev and voting_probe (throwaway role passwords generated now, not shown)"
# Only needed to create roles that do not exist yet; the socket is trust, so nothing
# ever asks for them. Kept in the environment of this process only.
# reporting is dormant (v2.0.1): no password is generated or required for it.
for v in SCHEMA_OWNER VOTER_APP ADMIN_APP CLOSE_ROLE; do
    export "${v}_DB_PASSWORD=$(openssl rand -hex 24)"
done
# Throwaway cluster only: explicitly retire the login of a reporting role created by an earlier
# version of this script (bootstrap otherwise never alters an existing role).
export RETIRE_REPORTING_LOGIN=yes
export PGHOST="${PGSOCK}" PGPORT="${PGPORT_NUM}" PROBE_PGHOST="${PGSOCK}" PROBE_PGPORT="${PGPORT_NUM}" PROBE_SUPERUSER=postgres

# Bootstrap voting_dev only when it does not exist yet. (Since T272 a re-run would be safe: bootstrap_db.sh
# also grants pgcrypto EXECUTE to schema_owner after its blanket revoke.)
if [[ "$(psql -X -h "${PGSOCK}" -p "${PGPORT_NUM}" -U postgres -d postgres -At -c "SELECT count(*) FROM pg_database WHERE datname='voting_dev'")" == 0 ]]; then
    "${REPO_ROOT}/scripts/bootstrap_db.sh" voting_dev postgres "${PGPORT_NUM}" "${PGSOCK}" >/dev/null
else
    echo "    voting_dev already exists; not re-bootstrapping"
fi
MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:${PGPORT_NUM}/voting_dev?host=${PGSOCK}" \
    "${REPO_ROOT}/scripts/migrate.sh" >/dev/null
echo "    voting_dev migrated"
# T272: a voting_dev built before the fix still has PUBLIC EXECUTE on pgcrypto; the standalone fixer is idempotent.
"${REPO_ROOT}/scripts/fix_extension_function_privileges.sh" voting_dev postgres "${PGPORT_NUM}" "${PGSOCK}" >/dev/null
echo "    voting_dev pgcrypto privileges closed"

# rebuild_probe_db.sh drops and recreates voting_probe, bootstraps, migrates, seeds and checks fingerprints.
unset MIGRATE_DATABASE_URL PROBE_DATABASE_URL DATABASE_URL
"${REPO_ROOT}/scripts/rebuild_probe_db.sh" >/dev/null
echo "    voting_probe rebuilt, migrated and seeded"

# ---------------------------------------------------------------- 4. venv
echo "==> [4/5] Python virtualenv ${REPO_ROOT}/.venv"
if [[ ! -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    python3 -m venv "${REPO_ROOT}/.venv"
fi
"${REPO_ROOT}/.venv/bin/pip" install -q -r "${REPO_ROOT}/requirements.txt"
echo "    requirements installed"

# Non-secret connection settings for the shell that runs pytest and the probes
# (several tests call psql/psycopg with libpq defaults, which would otherwise be role "root").
cat > "${PG_RUN}/env.sh" <<ENVFILE
export PGHOST=${PGSOCK} PGPORT=${PGPORT_NUM} PGUSER=postgres
export TEST_PGHOST=${PGSOCK} TEST_PGPORT=${PGPORT_NUM} TEST_SUPERUSER=postgres
export PROBE_PGHOST=${PGSOCK} PROBE_PGPORT=${PGPORT_NUM} PROBE_SUPERUSER=postgres
export PROBE_PG_LOG=${PGLOG} PROBE_DEPLOYED=0
# Cloud only: its pg_dump (16) cannot dump this server (18). Probe 15 then replaces the dump/restore step
# with a TEMPLATE copy and says NOT VERIFIED; the VM gate never sets this, so there it must use a real dump.
export PROBE_ALLOW_PG_DUMP_MISMATCH=1
export PROBE_DATABASE_URL='postgresql://schema_owner@localhost:${PGPORT_NUM}/voting_probe?host=${PGSOCK}'
export PROBE_VOTER_URL='postgresql://voter_app@localhost:${PGPORT_NUM}/voting_probe?host=${PGSOCK}'
export PROBE_ADMIN_URL='postgresql://admin_app@localhost:${PGPORT_NUM}/voting_probe?host=${PGSOCK}'
export PROBE_CLOSE_URL='postgresql://close_role@localhost:${PGPORT_NUM}/voting_probe?host=${PGSOCK}'
ENVFILE
echo "    wrote ${PG_RUN}/env.sh (no secrets); use: source ${PG_RUN}/env.sh"

# ---------------------------------------------------------------- 5. readiness
echo "==> [5/5] Readiness check"
FAILS=0
check() { # check <label> <command...>
    local label="$1"; shift
    if "$@" >/dev/null 2>&1; then printf 'PASS  %s\n' "${label}"; else printf 'FAIL  %s\n' "${label}"; FAILS=$((FAILS + 1)); fi
}
sql() { psql -X -h "${PGSOCK}" -p "${PGPORT_NUM}" -U postgres -d "${2:-postgres}" -At -c "$1"; }
setting_is() { [[ "$(sql "SHOW $1;")" == "$2" ]]; }
MIG_COUNT="$(find "${REPO_ROOT}/db/migrations" -name '*.sql' | wc -l)"
migrated_all() { [[ "$(sql 'SELECT count(*) FROM schema_migrations;' "$1")" == "${MIG_COUNT}" ]]; }

check "server is PostgreSQL 18.6" bash -c "[[ \"\$(psql -X -h ${PGSOCK} -p ${PGPORT_NUM} -U postgres -d postgres -At -c 'SHOW server_version;')\" == 18.6* ]]"
check "socket ${PGSOCK}/.s.PGSQL.${PGPORT_NUM} exists" test -S "${PGSOCK}/.s.PGSQL.${PGPORT_NUM}"
check "data directory owned by postgres" bash -c "[[ \"\$(stat -c %U '${PGDATA}')\" == postgres ]]"
check "timezone = Africa/Lagos" setting_is timezone Africa/Lagos
check "log_statement = none" setting_is log_statement none
check "log_min_error_statement = panic" setting_is log_min_error_statement panic
check "log_parameter_max_length = 0" setting_is log_parameter_max_length 0
check "log_parameter_max_length_on_error = 0" setting_is log_parameter_max_length_on_error 0
check "log_min_duration_statement = -1" setting_is log_min_duration_statement -1
check "track_commit_timestamp = off" setting_is track_commit_timestamp off
check "log_connections = on" setting_is log_connections on
check "log file ${PGLOG} exists" test -s "${PGLOG}"
check "database voting_dev exists" bash -c "[[ \"\$(psql -X -h ${PGSOCK} -U postgres -d postgres -At -c \"SELECT count(*) FROM pg_database WHERE datname='voting_dev'\")\" == 1 ]]"
check "database voting_probe exists" bash -c "[[ \"\$(psql -X -h ${PGSOCK} -U postgres -d postgres -At -c \"SELECT count(*) FROM pg_database WHERE datname='voting_probe'\")\" == 1 ]]"
check "voting_dev has all ${MIG_COUNT} migrations" migrated_all voting_dev
check "voting_probe has all ${MIG_COUNT} migrations" migrated_all voting_probe
check "five application roles exist" bash -c "[[ \"\$(psql -X -h ${PGSOCK} -U postgres -d postgres -At -c \"SELECT count(*) FROM pg_roles WHERE rolname IN ('schema_owner','voter_app','admin_app','reporting','close_role')\")\" == 5 ]]"
check "schema_owner connects to voting_dev" psql -X -h "${PGSOCK}" -U schema_owner -d voting_dev -c 'SELECT 1'
check ".venv imports flask, psycopg, pytest, pyotp" "${REPO_ROOT}/.venv/bin/python" -c 'import flask, psycopg, pytest, pyotp'
check "env file ${PG_RUN}/env.sh exists" test -s "${PG_RUN}/env.sh"
check ".venv is git-ignored" bash -c "cd '${REPO_ROOT}' && git check-ignore -q .venv"

if [[ "${FAILS}" -eq 0 ]]; then
    echo "READY: all checks passed."
else
    echo "NOT READY: ${FAILS} check(s) failed." >&2
    exit 1
fi
