#!/usr/bin/env bash
# scripts/pg_conn.sh
# Shared helpers for PostgreSQL shell wrappers (T186).
#
# Connection URIs may contain passwords. Passing such a URI as a psql argument
# exposes the password in the process table. These helpers export libpq's
# PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE variables instead, so psql is
# invoked with no connection string in its argv.

# Parse a PostgreSQL URI into libpq environment variables. Values are shell
# quoted by Python's shlex.quote before being evaluated. A missing password
# leaves any existing PGPASSWORD untouched, so a separately supplied secret or
# a local .pgpass / peer authentication still works.
pg_use_url() {
    local _url="$1"
    local _exports
    _exports="$(python3 - "${_url}" <<'PY'
import shlex
import sys
import urllib.parse

url = sys.argv[1]
parts = urllib.parse.urlsplit(url)
query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)


def query_value(name):
    values = query.get(name)
    if not values:
        return None
    return values[-1]


host = query_value("host")
if host is None:
    host = parts.hostname or ""

port = query_value("port")
if port is None:
    port = str(parts.port) if parts.port else ""

user = query_value("user")
if user is None:
    user = urllib.parse.unquote(parts.username or "")

password = query_value("password")
if password is None:
    password = urllib.parse.unquote(parts.password or "")

dbname = query_value("dbname")
if dbname is None:
    dbname = urllib.parse.unquote(parts.path.lstrip("/"))

assignments = {
    "PGHOST": host,
    "PGPORT": port,
    "PGUSER": user,
    "PGDATABASE": dbname,
}
for name, value in assignments.items():
    print(f"export {name}={shlex.quote(value)}")

if password:
    print(f"export PGPASSWORD={shlex.quote(password)}")
PY
)"
    eval "${_exports}"
}

# Assert the live connection identity before any DDL or seed fixture runs.
# Usage: pg_assert_identity <expected_role> <expected_database>
pg_assert_identity() {
    local _expected_role="$1"
    local _expected_db="$2"
    local _identity
    local _actual_role
    local _actual_db

    if ! _identity="$(psql -X -q -t -A -F '|' -v ON_ERROR_STOP=1 \
        -c 'SELECT current_user, current_database();')"; then
        echo "ERROR: could not verify database connection identity." >&2
        return 1
    fi

    _actual_role="${_identity%%|*}"
    _actual_db="${_identity#*|}"

    if [[ "${_actual_role}" != "${_expected_role}" ]]; then
        echo "ERROR: expected database role '${_expected_role}', connected as '${_actual_role}'." >&2
        return 1
    fi
    if [[ "${_actual_db}" != "${_expected_db}" ]]; then
        echo "ERROR: expected database '${_expected_db}', connected to '${_actual_db}'." >&2
        return 1
    fi
}
