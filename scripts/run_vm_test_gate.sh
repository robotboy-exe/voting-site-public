#!/usr/bin/env bash
# Run the complete target-VM test and probe gate in a disposable PostgreSQL cluster.
set -Eeuo pipefail
umask 077

SOURCE_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMP_PARENT="/var/tmp"
RUN_ROOT="$(mktemp -d "${TEMP_PARENT}/voting-t179.XXXXXXXX")"
RUN_ID="$(date +%s)-$$"
MARKER="${RUN_ROOT}/.t179-owned"
printf '%s\n' "${RUN_ID}" > "${MARKER}"

# mktemp deliberately creates mode 0700. PostgreSQL runs as the postgres OS
# user, so allow that group to traverse only this run's otherwise private root.
chown root:postgres "${RUN_ROOT}"
chmod 0710 "${RUN_ROOT}"

PGDATA="${RUN_ROOT}/pgdata"
SOCKET_DIR="${RUN_ROOT}/socket"
PGLOG_DIR="${RUN_ROOT}/pglog"
PGLOG="${PGLOG_DIR}/postgresql.log"
REPO="${RUN_ROOT}/repo"
EMPTY_ETC="${RUN_ROOT}/empty-etc-voting"
EMPTY_MAIN_SOCKET="${RUN_ROOT}/empty-main-socket"
VENV_MOUNT="${RUN_ROOT}/venv-mount"
INSIDE_SCRIPT="${RUN_ROOT}/inside.sh"
PGBIN="$(pg_config --bindir)"

CURRENT_PID=""
PG_STARTED=0
LAST_AVAILABLE_KB=0
MIN_AVAILABLE_KB=2147483647
MAX_SWAP_USED_KB=0
MEMORY_VIOLATION=0

memory_sample() {
    local key value unit
    local available_kb=0
    local swap_total_kb=0
    local swap_free_kb=0
    while read -r key value unit; do
        case "${key}" in
            MemAvailable:) available_kb="${value}" ;;
            SwapTotal:) swap_total_kb="${value}" ;;
            SwapFree:) swap_free_kb="${value}" ;;
        esac
    done < /proc/meminfo

    LAST_AVAILABLE_KB="${available_kb}"
    local swap_used_kb=$((swap_total_kb - swap_free_kb))
    if (( available_kb < MIN_AVAILABLE_KB )); then
        MIN_AVAILABLE_KB="${available_kb}"
    fi
    if (( swap_used_kb > MAX_SWAP_USED_KB )); then
        MAX_SWAP_USED_KB="${swap_used_kb}"
    fi
    if (( available_kb < 153600 )); then
        MEMORY_VIOLATION=1
        printf 'MEMORY_THRESHOLD_VIOLATION available_mb=%d\n' "$((available_kb / 1024))" >&2
        return 1
    fi
}

run_monitored() {
    local rc=0
    memory_sample || return 125
    "$@" &
    CURRENT_PID=$!
    while kill -0 "${CURRENT_PID}" 2>/dev/null; do
        if ! memory_sample; then
            kill -TERM "${CURRENT_PID}" 2>/dev/null || true
            wait "${CURRENT_PID}" 2>/dev/null || true
            CURRENT_PID=""
            return 125
        fi
        sleep 1
    done
    wait "${CURRENT_PID}" || rc=$?
    CURRENT_PID=""
    memory_sample || return 125
    return "${rc}"
}

cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    set +e

    if [[ -n "${CURRENT_PID}" ]] && kill -0 "${CURRENT_PID}" 2>/dev/null; then
        kill -TERM "${CURRENT_PID}" 2>/dev/null
        wait "${CURRENT_PID}" 2>/dev/null
    fi

    local postmaster_pid=""
    if [[ -f "${PGDATA}/postmaster.pid" ]]; then
        read -r postmaster_pid < "${PGDATA}/postmaster.pid"
    fi
    if [[ "${PG_STARTED}" -eq 1 ]] || runuser -u postgres -- "${PGBIN}/pg_ctl" -D "${PGDATA}" status >/dev/null 2>&1; then
        runuser -u postgres -- "${PGBIN}/pg_ctl" -D "${PGDATA}" -m immediate -w stop >/dev/null 2>&1
    fi

    local process_gone="yes"
    if [[ -n "${postmaster_pid}" ]] && kill -0 "${postmaster_pid}" 2>/dev/null; then
        process_gone="no"
    fi

    local marker_value=""
    local cleanup_allowed="no"
    if [[ "${RUN_ROOT}" == /var/tmp/voting-t179.* && "${RUN_ROOT}" != "/var/tmp/voting-t179." && -d "${RUN_ROOT}" && -f "${MARKER}" ]]; then
        read -r marker_value < "${MARKER}"
        if [[ "${marker_value}" == "${RUN_ID}" ]]; then
            cleanup_allowed="yes"
        fi
    fi
    printf 'CLEANUP_GUARD prefix_ok=%s marker_ok=%s exact_path=%s\n' \
        "$([[ "${RUN_ROOT}" == /var/tmp/voting-t179.* ]] && printf yes || printf no)" \
        "$([[ "${marker_value}" == "${RUN_ID}" ]] && printf yes || printf no)" \
        "${RUN_ROOT}"

    if [[ "${cleanup_allowed}" == "yes" ]]; then
        rm -rf --one-file-system -- "${RUN_ROOT}"
    else
        printf 'CLEANUP_REFUSED unsafe temporary path\n' >&2
        rc=97
    fi

    local directory_gone="no"
    if [[ ! -e "${RUN_ROOT}" ]]; then
        directory_gone="yes"
    fi
    memory_sample >/dev/null 2>&1 || true
    printf 'CLEANUP_RESULT process_gone=%s directory_gone=%s\n' "${process_gone}" "${directory_gone}"
    printf 'MEMORY_RUN min_available_mb=%d max_swap_used_mb=%d threshold_violation=%d\n' \
        "$((MIN_AVAILABLE_KB / 1024))" "$((MAX_SWAP_USED_KB / 1024))" "${MEMORY_VIOLATION}"
    exit "${rc}"
}
trap cleanup EXIT INT TERM

printf 'RUN_ROOT=%s\n' "${RUN_ROOT}"
memory_sample
if (( LAST_AVAILABLE_KB < 307200 )); then
    printf 'MEMORY_START_REFUSED available_mb=%d required_mb=300\n' "$((LAST_AVAILABLE_KB / 1024))" >&2
    exit 124
fi
if [[ -e /etc/voting/prebatch-gate ]]; then
    printf 'SENDER_GATE_REFUSED prebatch gate must remain absent\n' >&2
    exit 123
fi
printf 'POSTGRES_LIMITS shared_buffers=16MB max_connections=20 work_mem=1MB maintenance_work_mem=16MB temp_buffers=1MB wal_buffers=512kB\n'

install -d -m 0700 -o postgres -g postgres "${PGDATA}" "${PGLOG_DIR}"
install -d -m 1777 -o postgres -g postgres "${SOCKET_DIR}"
install -d -m 0755 "${EMPTY_ETC}" "${EMPTY_MAIN_SOCKET}" "${VENV_MOUNT}"
runuser -u postgres -- test -x "${RUN_ROOT}"
runuser -u postgres -- test -r "${PGDATA}"
runuser -u postgres -- test -w "${PGDATA}"

run_monitored git clone --local --no-hardlinks --quiet "${SOURCE_REPO}" "${REPO}"
chown -R postgres:postgres "${REPO}"
install -d -m 0755 -o postgres -g postgres "${REPO}/.venv"

run_monitored runuser -u postgres -- "${PGBIN}/initdb" \
    -D "${PGDATA}" --auth-local=trust --auth-host=reject --username=postgres --no-instructions

PG_OPTIONS="-c listen_addresses= -c unix_socket_directories=${SOCKET_DIR} -c unix_socket_permissions=0777 -c port=5432 -c shared_buffers=16MB -c max_connections=20 -c work_mem=1MB -c maintenance_work_mem=16MB -c temp_buffers=1MB -c wal_buffers=512kB -c autovacuum_max_workers=1 -c logging_collector=on -c log_directory=${PGLOG_DIR} -c log_filename=postgresql.log -c log_rotation_age=0 -c log_rotation_size=0 -c log_statement=none -c log_min_error_statement=panic -c log_parameter_max_length=0 -c log_parameter_max_length_on_error=0 -c log_min_duration_statement=-1 -c track_commit_timestamp=off -c log_connections=on"
run_monitored runuser -u postgres -- "${PGBIN}/pg_ctl" -D "${PGDATA}" -l "${PGLOG_DIR}/startup.log" -o "${PG_OPTIONS}" -w start
PG_STARTED=1

for v in SCHEMA_OWNER VOTER_APP ADMIN_APP CLOSE_ROLE; do
    export "${v}_DB_PASSWORD=$(openssl rand -hex 16)"
done

run_monitored "${REPO}/scripts/bootstrap_db.sh" voting_dev postgres 5432 "${SOCKET_DIR}"
run_monitored env MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:5432/voting_dev?host=${SOCKET_DIR}" "${REPO}/scripts/migrate.sh"
run_monitored runuser -u postgres -- env MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:5432/voting_dev?host=${SOCKET_DIR}" "${REPO}/scripts/check_migration_fingerprints.sh"
run_monitored runuser -u postgres -- "${PGBIN}/createdb" -h "${SOCKET_DIR}" -p 5432 -U postgres -O schema_owner -T voting_dev voting_test
run_monitored runuser -u postgres -- "${PGBIN}/createdb" -h "${SOCKET_DIR}" -p 5432 -U postgres -O schema_owner -T voting_dev voting_probe

cat > "${INSIDE_SCRIPT}" <<'INNER'
#!/usr/bin/env bash
set -Eeuo pipefail

mount --make-rprivate /
# Browser tests need loopback, while the namespace must retain no external network path.
ip link set lo up
[[ -z "$(ip -o link show | awk -F': ' '$2 != "lo" { print $2 }')" && -z "$(ip route show)" ]]
mount --bind "${EMPTY_ETC}" /etc/voting
mount -o remount,bind,ro /etc/voting
mount --bind "${EMPTY_MAIN_SOCKET}" /var/run/postgresql
mount -o remount,bind,ro /var/run/postgresql
mount --bind /opt/voting/.venv "${VENV_MOUNT}"
mount --bind "${REPO}" /opt/voting
mount --bind "${VENV_MOUNT}" /opt/voting/.venv
mount --bind "${SOCKET_DIR}" /tmp

verify_isolation() {
    local label="$1"
    [[ ! -e /etc/voting/migrate.env ]]
    [[ ! -S /var/run/postgresql/.s.PGSQL.5432 ]]
    [[ -S /tmp/.s.PGSQL.5432 ]]
    [[ -z "$(ip route show)" ]]

    local actual_data actual_socket prod_count db_count
    actual_data="$(runuser -u postgres -- psql -h /tmp -p 5432 -U postgres -d postgres -AtX -c 'SHOW data_directory;')"
    actual_socket="$(runuser -u postgres -- psql -h /tmp -p 5432 -U postgres -d postgres -AtX -c 'SHOW unix_socket_directories;')"
    prod_count="$(runuser -u postgres -- psql -h /tmp -p 5432 -U postgres -d postgres -AtX -c "SELECT count(*) FROM pg_database WHERE datname IN ('voting', 'voting_prod', 'voting_production');")"
    db_count="$(runuser -u postgres -- psql -h /tmp -p 5432 -U postgres -d postgres -AtX -c "SELECT count(*) FROM pg_database WHERE datname IN ('voting_dev', 'voting_test', 'voting_probe');")"
    [[ "${actual_data}" == "${PGDATA}" ]]
    [[ "${actual_socket}" == "${SOCKET_DIR}" ]]
    [[ "${prod_count}" == "0" ]]
    [[ "${db_count}" == "3" ]]
    printf 'ISOLATION_%s data_directory=%s socket_directory=%s main_socket_hidden=yes etc_voting_hidden=yes network_routes=0 production_databases=0\n' \
        "${label}" "${actual_data}" "${actual_socket}"
}

BASE_ENV=(
    env -i
    PATH=/opt/voting/.venv/bin:/usr/bin:/bin
    HOME=/var/lib/postgresql
    LANG=C.UTF-8
    TMPDIR=/tmp
    PGHOST=/tmp
    PGPORT=5432
    TEST_PGHOST=/tmp
    TEST_PGPORT=5432
    TEST_SUPERUSER=postgres
    PROBE_PGHOST=/tmp
    PROBE_PGPORT=5432
    PROBE_SUPERUSER=postgres
    PROBE_PG_LOG=${PGLOG}
)

verify_isolation PYTEST
runuser -u postgres -- "${BASE_ENV[@]}" bash -c 'cd /opt/voting && PYTHONPATH="/opt/voting" .venv/bin/pytest -q'

runuser -u postgres -- "${BASE_ENV[@]}" bash -c 'cd /opt/voting && ./scripts/rebuild_probe_db.sh'
verify_isolation PROBES
runuser -u postgres -- "${BASE_ENV[@]}" \
    PROBE_DATABASE_URL='postgresql://schema_owner@localhost:5432/voting_probe?host=/tmp' \
    PROBE_VOTER_URL='postgresql://voter_app@localhost:5432/voting_probe?host=/tmp' \
    PROBE_ADMIN_URL='postgresql://admin_app@localhost:5432/voting_probe?host=/tmp' \
    PROBE_CLOSE_URL='postgresql://close_role@localhost:5432/voting_probe?host=/tmp' \
    PROBE_PG_LOG="${PGLOG}" \
    PROBE_DEPLOYED=0 \
    PROBE_CADDY_JOURNAL=0 \
    PROBE_APP_JOURNAL=0 \
    bash -c 'cd /opt/voting && .venv/bin/python3 probes/run_probes.py'

printf 'T179_RUN_COMPLETE\n'
INNER
chmod 0700 "${INSIDE_SCRIPT}"

run_monitored unshare --mount --net --pid --fork --mount-proc \
    env RUN_ROOT="${RUN_ROOT}" PGDATA="${PGDATA}" SOCKET_DIR="${SOCKET_DIR}" \
        PGLOG="${PGLOG}" REPO="${REPO}" EMPTY_ETC="${EMPTY_ETC}" \
        EMPTY_MAIN_SOCKET="${EMPTY_MAIN_SOCKET}" VENV_MOUNT="${VENV_MOUNT}" \
        bash "${INSIDE_SCRIPT}"

if [[ -e /etc/voting/prebatch-gate ]]; then
    printf 'SENDER_GATE_VIOLATION prebatch gate appeared during test gate\n' >&2
    exit 122
fi
printf 'HARNESS_SUCCESS\n'
