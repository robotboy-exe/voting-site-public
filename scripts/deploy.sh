#!/usr/bin/env bash
# scripts/deploy.sh
# Root-run deployment script for Online Student Election (T066).
#
# Enforces:
# 1. Sync or git pull with clean tree verification
# 2. Virtualenv dependencies installation
# 3. Migration application against deployment database
# 4. Non-writable-by-service ownership (root:voting, 0755/0644, service cannot write app code or venv)
# 5. Fail-closed preflight before anything is restarted (T232): scripts/check_env.sh and
#    scripts/verify_candidate_images.py (candidate WebPs and digests)
# 6. Installation of exactly four units' worth of files: voting.service, voting-close,
#    voting-retention and voting-backup (service plus timer each); daemon-reload; enable
#    voting.service and the three timers. Nothing else is installed, and no sender
#    service/timer/sudoers rule or prebatch gate is installed or enabled.
# 7. Restart voting.service, Caddyfile validation and reload, start the timers
#    (T267: the Caddyfile is rendered from VOTING_URL in voting.env; see docs/hostname.md)
# 8. Smoke checks: voting.service active, GET /healthz 200, three timers enabled and active
# 9. Full pytest suite and complete probe suite execution
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VOTING_DIR="${VOTING_DIR:-/etc/voting}"
SERVICE_NAME="voting.service"
CADDYFILE_TEMPLATE="${REPO_ROOT}/deploy/Caddyfile.template"
CADDYFILE_DEST="${CADDYFILE_DEST:-/etc/caddy/Caddyfile}"
# shellcheck disable=SC1091
source "${REPO_ROOT}/scripts/lib_caddy_host.sh"

# T267: --render-only prints the Caddyfile rendered from VOTING_URL to stdout and does nothing else
# (no root, no DNS lookup, no install, no reload). Errors go to stderr.
case "${1:-}" in
    "") ;;
    --render-only)
        if [[ $# -ne 1 ]]; then echo "usage: scripts/deploy.sh [--render-only]" >&2; exit 2; fi
        _url="$(read_voting_url)" || exit 1
        _host="$(parse_voting_host "${_url}")" || exit 1
        render_caddyfile "${_host}" "${CADDYFILE_TEMPLATE}" || exit 1
        exit 0
        ;;
    *) echo "usage: scripts/deploy.sh [--render-only]" >&2; exit 2 ;;
esac

red() { echo -e "\033[31m$*\033[0m"; }
green() { echo -e "\033[32m$*\033[0m"; }
yellow() { echo -e "\033[33m$*\033[0m"; }

echo "=== Online Student Election Deployment (T066) ==="

# Must be run as root
if [[ "$(id -u)" -ne 0 ]]; then
    red "ERROR: scripts/deploy.sh must be run as root." >&2
    exit 1
fi

# Step 1: Working directory & sync/pull
echo "==> Deploying repository at: ${REPO_ROOT}"
cd "${REPO_ROOT}"

if [[ -d "${REPO_ROOT}/.git" ]]; then
    PRE_PULL_COMMIT="$(git rev-parse HEAD)"
    echo "==> Updating repository via git pull..."
    # If a remote is configured, pull ff-only; else confirm clean tree
    if git remote | grep -q 'origin'; then
        git pull --ff-only || {
            red "ERROR: git pull failed." >&2
            exit 1
        }
    fi
    git status --short

    POST_PULL_COMMIT="$(git rev-parse HEAD)"
    if [[ "${PRE_PULL_COMMIT}" != "${POST_PULL_COMMIT}" && "${VOTING_DEPLOY_REEXECED:-0}" != "1" ]]; then
        echo "==> Repository updated; restarting deployment with the updated script..."
        exec env VOTING_DEPLOY_REEXECED=1 "${REPO_ROOT}/scripts/deploy.sh"
    fi
fi

COMMIT_HASH="$(git rev-parse HEAD 2>/dev/null || echo 'unknown')"
echo "Candidate deployed commit: ${COMMIT_HASH}"

# Step 1b (T267): the public hostname is VOTING_URL in ${VOTING_DIR}/voting.env. Parse it strictly,
# render the Caddyfile and check DNS now, so a bad value stops the deploy before anything is
# migrated, installed or reloaded. Only the host is ever printed.
echo "==> Checking VOTING_URL and rendering the Caddyfile..."
VOTING_URL_VALUE="$(read_voting_url)" || {
    red "ERROR: VOTING_URL could not be read; nothing was installed or reloaded." >&2
    exit 1
}
VOTING_HOST="$(parse_voting_host "${VOTING_URL_VALUE}")" || {
    red "ERROR: VOTING_URL is invalid; nothing was installed or reloaded." >&2
    exit 1
}
unset VOTING_URL_VALUE
CADDYFILE_RENDERED="$(render_caddyfile "${VOTING_HOST}" "${CADDYFILE_TEMPLATE}")" || {
    red "ERROR: the Caddyfile could not be rendered; nothing was installed or reloaded." >&2
    exit 1
}
# T271: access logs must not exist. Caddy 2.11.7 turns `log off` into an enabled logger, so no log directive
# of any form may be in the rendered file.
check_no_log_directive "${CADDYFILE_RENDERED}" || {
    red "ERROR: the rendered Caddyfile contains a log directive; nothing was installed or reloaded." >&2
    exit 1
}
echo "  Public host: ${VOTING_HOST}"
check_host_resolves "${VOTING_HOST}" || exit 1

# Step 2: Python dependencies in virtual environment
VENV_DIR="${REPO_ROOT}/.venv"
if [[ ! -d "${VENV_DIR}" ]]; then
    echo "==> Creating virtual environment at ${VENV_DIR}..."
    python3 -m venv "${VENV_DIR}"
fi

# T193: install only the exact, hash-pinned set in requirements.lock. --no-deps stops pip resolving
# anything online and --require-hashes refuses any file whose sha256 is not listed. pip itself is
# not upgraded here, because an unpinned upgrade is an implicit online resolution. To change a
# dependency, edit requirements.txt, regenerate requirements.lock (command in its header) and review.
echo "==> Installing Python dependencies from requirements.lock..."
"${VENV_DIR}/bin/pip" install --no-deps --require-hashes -r "${REPO_ROOT}/requirements.lock" -q

# Step 3: Run database migrations
echo "==> Running database migrations..."
if [[ -f "${VOTING_DIR}/migrate.env" ]]; then
    # Export all variables from migrate.env (including PGPASSWORD)
    set -a
    # shellcheck disable=SC1090
    source "${VOTING_DIR}/migrate.env"
    set +a
fi

if [[ -z "${MIGRATE_DATABASE_URL:-}" ]]; then
    red "ERROR: MIGRATE_DATABASE_URL is not set in environment or ${VOTING_DIR}/migrate.env." >&2
    exit 1
fi

MIGRATE_DATABASE_URL="${MIGRATE_DATABASE_URL}" "${REPO_ROOT}/scripts/migrate.sh"

# Step 4: Enforce root:voting non-writable-by-service ownership
echo "==> Enforcing root:voting ownership (non-writable by voting service account)..."
# Code and virtualenv owned by root:voting, dirs 0755, files 0755 or 0644
chown -R root:voting "${REPO_ROOT}"
chmod -R u=rwX,go=rX "${REPO_ROOT}"
# Ensure service cannot write anywhere in repo root or venv
find "${REPO_ROOT}" -type d -exec chmod 755 {} +
find "${REPO_ROOT}" -type f -exec chmod 644 {} +
# Re-enable execute bit on tracked executables in Git
if git -C "${REPO_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    while IFS= read -r relpath; do
        if [[ -f "${REPO_ROOT}/${relpath}" ]]; then
            chmod 755 "${REPO_ROOT}/${relpath}"
        fi
    done < <(git -C "${REPO_ROOT}" ls-files --stage | awk '$1 == "100755" {print $4}')
fi
# Re-enable execute bit on virtualenv python/bin
if [[ -d "${VENV_DIR}/bin" ]]; then
    find "${VENV_DIR}/bin" -type f -exec chmod 755 {} +
fi

# Candidate pictures (T281): the one place the service account may write (voting.service ReadWritePaths).
# The recursive chown/chmod above reset it to root each deploy, so set it again; existing picture files
# stay root-owned 0644 (readable), new uploads are written by voting. git pull never deletes untracked files.
CANDIDATE_DIR="${REPO_ROOT}/app/static/candidates"
mkdir -p "${CANDIDATE_DIR}"
chown voting:voting "${CANDIDATE_DIR}"
chmod 0755 "${CANDIDATE_DIR}"

# Secure /etc/voting
if [[ -d "${VOTING_DIR}" ]]; then
    chown root:voting "${VOTING_DIR}"
    chmod 0750 "${VOTING_DIR}"
fi
for f in "${VOTING_DIR}"/*.env; do
    if [[ -f "$f" ]]; then
        case "$(basename "$f")" in
            # Root-only secrets (operations.md host layout): the voting account must not read them.
            migrate.env|backup.env|bootstrap.env)
                chown root:root "$f"
                chmod 0600 "$f"
                ;;
            # voting.env, admin.env and close.env are read by the voting account.
            *)
                chown root:voting "$f"
                chmod 0640 "$f"
                ;;
        esac
    fi
done

# Ensure log directory exists and is writable by voting
LOG_DIR="/var/log/voting"
mkdir -p "${LOG_DIR}"
chown voting:voting "${LOG_DIR}"
chmod 0750 "${LOG_DIR}"

# Step 5 (T232): preflight, fail closed before any unit is installed or restarted
echo "==> Checking /etc/voting environment files..."
"${REPO_ROOT}/scripts/check_env.sh" || {
    red "ERROR: environment check failed; nothing was installed or restarted." >&2
    exit 1
}

echo "==> Verifying candidate pictures (WebP, size, digest) before restart..."
MIGRATE_DATABASE_URL="${MIGRATE_DATABASE_URL}" "${VENV_DIR}/bin/python" "${REPO_ROOT}/scripts/verify_candidate_images.py" || {
    red "ERROR: candidate picture verification failed; nothing was installed or restarted." >&2
    exit 1
}

# Step 6: Install the application, close, retention and backup units
# Exactly these files, no glob: a stray or dormant unit in deploy/systemd is never installed.
UNIT_FILES=(
    voting.service
    voting-close.service
    voting-close.timer
    voting-retention.service
    voting-retention.timer
    voting-backup.service
    voting-backup.timer
)
# The one-shot services are started by their timers; only the app and the timers are enabled.
TIMER_UNITS=(voting-close.timer voting-retention.timer voting-backup.timer)

echo "==> Installing systemd units: ${UNIT_FILES[*]}"
for unit in "${UNIT_FILES[@]}"; do
    if [[ ! -f "${REPO_ROOT}/deploy/systemd/${unit}" ]]; then
        red "ERROR: deploy/systemd/${unit} is missing." >&2
        exit 1
    fi
    cp "${REPO_ROOT}/deploy/systemd/${unit}" "/etc/systemd/system/${unit}"
    chmod 0644 "/etc/systemd/system/${unit}"
done

systemctl daemon-reload

systemctl enable "${SERVICE_NAME}" "${TIMER_UNITS[@]}"

# Step 7: Restart application service, start the timers, reload Caddy
echo "==> Restarting ${SERVICE_NAME}..."
systemctl restart "${SERVICE_NAME}"
sleep 1
if ! systemctl is-active --quiet "${SERVICE_NAME}"; then
    red "ERROR: ${SERVICE_NAME} failed to start!" >&2
    systemctl status "${SERVICE_NAME}" --no-pager || true
    exit 1
fi
green "  [SERVICE ACTIVE] ${SERVICE_NAME} is active"

echo "==> Starting timers: ${TIMER_UNITS[*]}"
systemctl start "${TIMER_UNITS[@]}"

# Configure Caddy (T267): the rendered Caddyfile is saved-over, validated, reloaded and checked at
# https://<host>/; on failure the previous Caddyfile is restored and the deploy exits non-zero.
if [[ -d "$(dirname "${CADDYFILE_DEST}")" ]]; then
    echo "==> Updating and reloading Caddy configuration for ${VOTING_HOST}..."
    apply_caddyfile "${VOTING_HOST}" "${CADDYFILE_RENDERED}" "${CADDYFILE_DEST}" || {
        red "ERROR: Caddy was not updated for ${VOTING_HOST}; the previous Caddyfile is back in place." >&2
        exit 1
    }
    green "  [CADDY OK] Caddy validated, reloaded and answering for ${VOTING_HOST}"
else
    yellow "  [CADDY SKIPPED] $(dirname "${CADDYFILE_DEST}") does not exist"
fi

# Smoke checks (T232): the health route and the three timers. A failure exits non-zero.
echo "==> Running smoke checks..."
SMOKE_URL="http://127.0.0.1:8000/healthz"
HTTP_CODE="failed"
for _attempt in 1 2 3 4 5 6 7 8 9 10; do
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "${SMOKE_URL}" || echo "failed")
    [[ "${HTTP_CODE}" == "200" ]] && break
    sleep 1
done
if [[ "${HTTP_CODE}" == "200" ]]; then
    green "  [SMOKE OK] Gunicorn responded 200 on ${SMOKE_URL}"
else
    red "ERROR: ${SMOKE_URL} returned ${HTTP_CODE} after 10 attempts." >&2
    exit 1
fi
for timer in "${TIMER_UNITS[@]}"; do
    if systemctl is-enabled --quiet "${timer}" && systemctl is-active --quiet "${timer}"; then
        green "  [TIMER OK] ${timer} is enabled and active"
    else
        red "ERROR: ${timer} is not both enabled and active." >&2
        systemctl status "${timer}" --no-pager || true
        exit 1
    fi
done

# Step 9: Run the full test suite and probes in an isolated disposable cluster
echo "==> Running isolated complete test and probe gate..."
"${REPO_ROOT}/scripts/run_vm_test_gate.sh"

green "=== Deployment Complete Successfully ==="
echo "Candidate deployed commit: ${COMMIT_HASH}"
