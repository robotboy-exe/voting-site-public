#!/usr/bin/env bash
# scripts/check_env.sh
# Read-only verification of /etc/voting/ environment files and variables.
# Checks file existence, ownership, permissions, and presence of required variables for the
# app, close, retention (migrate.env) and backup units. No reporting, code-HMAC or Gmail
# credential is required.
# NEVER prints or exports secret values.
set -uo pipefail

VOTING_DIR="${VOTING_DIR:-/etc/voting}"
ERRORS=0

red() { echo -e "\033[31m$*\033[0m"; }
green() { echo -e "\033[32m$*\033[0m"; }
yellow() { echo -e "\033[33m$*\033[0m"; }

fail() {
    red "$*"
    ERRORS=$((ERRORS + 1))
}

echo "=== Voting Environment Checker (Read-Only) ==="
echo "Target directory: ${VOTING_DIR}"
echo

if [[ ! -d "${VOTING_DIR}" ]]; then
    red "FAIL: Directory ${VOTING_DIR} does not exist!"
    exit 1
fi

check_file() {
    local file_path="$1"
    local allowed_owners="$2"
    local allowed_modes="$3"
    shift 3
    local required_vars=("$@")

    echo "Checking ${file_path}..."
    if [[ -L "${file_path}" ]]; then
        fail "  [UNSAFE] File must not be a symlink"
        echo
        return 0
    fi
    if [[ ! -f "${file_path}" ]]; then
        fail "  [MISSING] File not found"
        echo
        return 0
    fi

    local actual_owner
    actual_owner=$(stat -c "%U:%G" "${file_path}" 2>/dev/null || echo "unknown")
    local actual_mode
    actual_mode=$(stat -c "%a" "${file_path}" 2>/dev/null || echo "unknown")

    if [[ "|${allowed_owners}|" == *"|${actual_owner}|"* ]]; then
        green "  [OWNER OK] ${actual_owner}"
    else
        fail "  [OWNER MISMATCH] got ${actual_owner}, expected ${allowed_owners}"
    fi

    if [[ "|${allowed_modes}|" == *"|${actual_mode}|"* ]]; then
        green "  [MODE OK] ${actual_mode}"
    else
        fail "  [MODE MISMATCH] got ${actual_mode}, expected ${allowed_modes}"
    fi

    # Check variables without printing values
    for var in "${required_vars[@]}"; do
        # Extract matching non-comment variable lines
        if grep -qE "^[[:space:]]*${var}=" "${file_path}" 2>/dev/null; then
            # Verify it is non-empty
            local val
            val=$(grep -E "^[[:space:]]*${var}=" "${file_path}" | head -1 | cut -d= -f2-)
            # strip quotes/spaces
            val="${val#\"}"
            val="${val%\"}"
            val="${val#\'}"
            val="${val%\'}"
            val="$(echo -e "${val}" | tr -d '[:space:]')"
            if [[ -z "${val}" ]]; then
                fail "  [VARIABLE EMPTY] ${var} is defined but empty"
            else
                green "  [VARIABLE SET] ${var}"
            fi
        else
            fail "  [VARIABLE MISSING] ${var} not found"
        fi
    done
    echo
}

check_file "${VOTING_DIR}/migrate.env" "root:root" "600" \
    MIGRATE_DATABASE_URL PGPASSWORD

check_file "${VOTING_DIR}/voting.env" "root:voting|root:root" "640|600" \
    SECRET_KEY DATABASE_URL_VOTER DATABASE_URL_ADMIN ELECTION_TIMEZONE

check_file "${VOTING_DIR}/admin.env" "root:voting|root:root" "640|600" \
    ADMIN_PASSWORD_HASH ADMIN_TOTP_SECRET

# T232: the scheduled close runs as the voting account and sources close.env itself.
check_file "${VOTING_DIR}/close.env" "root:voting" "640" \
    CLOSE_DATABASE_URL

# T232: the encrypted backup runs as root; the voting account must not read the passphrase.
check_file "${VOTING_DIR}/backup.env" "root:root" "600" \
    BACKUP_PASSPHRASE

echo "=== Check Complete ==="
if [[ "${ERRORS}" -gt 0 ]]; then
    red "FAIL: ${ERRORS} environment problem(s) found."
    exit 1
fi
green "PASS: environment verified."
exit 0
