#!/usr/bin/env bash
# scripts/check_migration_fingerprints.sh
# Builds the canonical migration manifest and compares it with the applied ledger.
#
# Usage:
#   MIGRATE_DATABASE_URL=... ./scripts/check_migration_fingerprints.sh
#   MIGRATE_DATABASE_URL=... ./scripts/check_migration_fingerprints.sh --production
#   ./scripts/check_migration_fingerprints.sh --no-compare --manifest /tmp/manifest.sha256
#
# Exit codes:
#   0  manifest generated and, when compared, the ledger matches
#   2  pre-production mismatch: rebuild the approved probe database
#   1  production mismatch or any operational error: hard stop, ledger unchanged
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"
# shellcheck source=scripts/pg_conn.sh
source "${REPO_ROOT}/scripts/pg_conn.sh"
MIGRATIONS_DIR="${REPO_ROOT}/db/migrations"
MANIFEST_PATH="${MIGRATION_MANIFEST:-${REPO_ROOT}/migration-fingerprints.sha256}"
DATABASE_URL="${MIGRATE_DATABASE_URL:-${PROBE_DATABASE_URL:-}}"
PRODUCTION="${VOTING_PRODUCTION:-0}"
DO_COMPARE=1
DO_WRITE=1

usage() {
    sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --database-url)
            DATABASE_URL="${2:?--database-url requires a value}"
            shift 2
            ;;
        --manifest)
            MANIFEST_PATH="${2:?--manifest requires a value}"
            shift 2
            ;;
        --production)
            PRODUCTION=1
            shift
            ;;
        --pre-production)
            PRODUCTION=0
            shift
            ;;
        --no-compare)
            DO_COMPARE=0
            shift
            ;;
        --no-write)
            DO_WRITE=0
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ ! -d "${MIGRATIONS_DIR}" ]]; then
    echo "ERROR: migrations directory not found: ${MIGRATIONS_DIR}" >&2
    exit 1
fi

repo_manifest="$(mktemp)"
ledger_manifest="$(mktemp)"
cleanup() {
    rm -f "${repo_manifest}" "${ledger_manifest}"
}
trap cleanup EXIT

while IFS= read -r migration_file; do
    filename="$(basename "${migration_file}")"
    digest="$(sha256sum "${migration_file}" | awk '{print tolower($1)}')"
    printf '%s  db/migrations/%s\n' "${digest}" "${filename}"
done < <(find "${MIGRATIONS_DIR}" -maxdepth 1 -type f -name '*.sql' | LC_ALL=C sort) > "${repo_manifest}"

manifest_sha256="$(sha256sum "${repo_manifest}" | awk '{print tolower($1)}')"

if [[ "${DO_WRITE}" -eq 1 ]]; then
    manifest_dir="$(dirname "${MANIFEST_PATH}")"
    mkdir -p "${manifest_dir}"
    tmp_manifest="$(mktemp "${manifest_dir}/.migration-fingerprints.XXXXXX")"
    cp "${repo_manifest}" "${tmp_manifest}"
    mv "${tmp_manifest}" "${MANIFEST_PATH}"
    echo "manifest_path=${MANIFEST_PATH}"
fi

echo "manifest_sha256=${manifest_sha256}"

if [[ "${DO_COMPARE}" -eq 0 ]]; then
    echo "comparison=skipped"
    exit 0
fi

if [[ -z "${DATABASE_URL}" ]]; then
    echo "ERROR: MIGRATE_DATABASE_URL or PROBE_DATABASE_URL is required to compare the applied ledger." >&2
    exit 1
fi

# T186: keep the URI out of psql's argv and verify the live connection identity.
pg_use_url "${DATABASE_URL}"
if ! pg_assert_identity schema_owner "${PGDATABASE}"; then
    exit 1
fi

if ! psql -X -v ON_ERROR_STOP=1 -At -F $'\t' -c \
    "SELECT version, COALESCE(sha256, '') FROM schema_migrations ORDER BY version;" \
    > "${ledger_manifest}.raw" 2>"${ledger_manifest}.err"; then
    echo "ERROR: could not read the applied migration ledger." >&2
    cat "${ledger_manifest}.err" >&2
    rm -f "${ledger_manifest}.raw" "${ledger_manifest}.err"
    exit 1
fi

while IFS=$'\t' read -r version digest; do
    [[ -n "${version}" ]] || continue
    printf '%s  db/migrations/%s\n' "${digest}" "${version}"
done < "${ledger_manifest}.raw" > "${ledger_manifest}"
rm -f "${ledger_manifest}.raw" "${ledger_manifest}.err"

if diff -u "${ledger_manifest}" "${repo_manifest}" >/tmp/migration-fingerprint-diff.$$; then
    rm -f "/tmp/migration-fingerprint-diff.$$"
    echo "comparison=ok"
    exit 0
fi

echo "comparison=mismatch" >&2
cat "/tmp/migration-fingerprint-diff.$$" >&2
rm -f "/tmp/migration-fingerprint-diff.$$"

if [[ "${PRODUCTION}" -eq 1 ]]; then
    echo "HARD STOP: applied migrations differ from the repository after production creation. The ledger was not changed." >&2
    exit 1
fi

echo "PRE-PRODUCTION MISMATCH: rebuild the approved probe database with scripts/rebuild_probe_db.sh. Do not edit the migration ledger." >&2
exit 2
