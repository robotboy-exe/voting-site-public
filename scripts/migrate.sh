#!/usr/bin/env bash
# scripts/migrate.sh
# Applies numbered SQL migrations inside transactions as schema_owner.
# Usage: MIGRATE_DATABASE_URL="postgresql://schema_owner@localhost:5432/voting_dev" ./scripts/migrate.sh
set -euo pipefail

if [ -z "${MIGRATE_DATABASE_URL:-}" ]; then
    echo "ERROR: MIGRATE_DATABASE_URL environment variable is required." >&2
    exit 1
fi

MIGRATIONS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../db/migrations" && pwd)"

# T186: keep the URI out of psql's argv and verify the live connection identity.
# shellcheck source=scripts/pg_conn.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_conn.sh"
pg_use_url "${MIGRATE_DATABASE_URL}"
EXPECTED_DATABASE="${PGDATABASE}"

echo "==> Connecting to database as schema_owner..."

pg_assert_identity schema_owner "${EXPECTED_DATABASE}"

# 1. Ensure migrations tracking table exists
psql -X -v ON_ERROR_STOP=1 << 'EOF'
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    sha256 text NULL
);
ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS sha256 text NULL;
EOF

# 2. Iterate over numbered migration files in sorted order
for migration_file in $(ls "${MIGRATIONS_DIR}"/*.sql | sort); do
    filename=$(basename "${migration_file}")
    
    # Canonical lowercase SHA-256 of the migration bytes as checked out.
    migration_sha256=$(sha256sum "${migration_file}" | awk '{print tolower($1)}')

    # Check if already applied and verify its recorded fingerprint.
    ledger_row=$(psql -X -t -A -F '|' -c \
        "SELECT 'applied|' || COALESCE(sha256, '') FROM schema_migrations WHERE version = '${filename}'")

    if [ -n "${ledger_row}" ]; then
        recorded_sha256="${ledger_row#applied|}"
        if [ "${recorded_sha256}" != "${migration_sha256}" ]; then
            echo "ERROR: applied migration ${filename} has fingerprint '${recorded_sha256:-missing}', but the repository has '${migration_sha256}'." >&2
            echo "Before production, rebuild the approved probe database; after production, this is a hard stop and the ledger must not be edited." >&2
            exit 1
        fi
        echo "  [skip] Migration ${filename} (already applied, fingerprint matches)"
    else
        echo "  [apply] Running migration ${filename} inside single transaction..."
        psql -X -v ON_ERROR_STOP=1 <<EOF
BEGIN;
\i ${migration_file}
INSERT INTO schema_migrations (version, sha256) VALUES ('${filename}', '${migration_sha256}');
COMMIT;
EOF
        echo "  [done] Migration ${filename} committed."
    fi
done

echo "==> All migrations up to date."
