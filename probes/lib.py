"""Helper library and harness for Online Student Election security probes.

Connects to PostgreSQL using psycopg 3 with specific roles and validates security invariants.
"""

import sys
import psycopg
from dataclasses import dataclass
from typing import Callable, Any, Optional


@dataclass
class ProbeResult:
    number: int
    name: str
    passed: bool
    expected: str
    actual: str
    error: Optional[str] = None


class ProbeRunner:
    def __init__(
        self,
        owner_url: str,
        voter_url: str,
        admin_url: str,
        close_url: Optional[str] = None,
        allowed_db_names: Optional[set[str]] = None,
    ):
        self.owner_url = owner_url
        self.voter_url = voter_url
        self.admin_url = admin_url
        self.close_url = close_url
        self.allowed_db_names = allowed_db_names or {"voting_probe"}
        self.results = []

    def validate_connections(self):
        """Validates that each probe URL connects to the exact expected role on one approved test database."""
        expected_roles = [
            ("owner", self.owner_url, "schema_owner"),
            ("voter", self.voter_url, "voter_app"),
            ("admin", self.admin_url, "admin_app"),
        ]
        if self.close_url:
            expected_roles.append(("close", self.close_url, "close_role"))
        target_db = None
        for name, url, expected_role in expected_roles:
            with psycopg.connect(url, autocommit=True) as conn:
                actual_user = conn.info.user
                actual_db = conn.info.dbname
                assert actual_user == expected_role, (
                    f"Connection {name} role mismatch: expected {expected_role}, got {actual_user}"
                )
                assert actual_db in self.allowed_db_names, (
                    f"Connection {name} database '{actual_db}' is not an approved test database: {self.allowed_db_names}"
                )
                if target_db is None:
                    target_db = actual_db
                else:
                    assert actual_db == target_db, (
                        f"Connection {name} database mismatch: {actual_db} != {target_db}"
                    )
        return target_db

    def run_probe(self, number: int, name: str, expected: str, probe_fn: Callable[[], str]) -> bool:
        print(f"\n--- Running Probe {number}: {name} ---")
        try:
            actual = probe_fn()
            passed = True
            err = None
        except AssertionError as e:
            passed = False
            actual = f"Assertion failed: {e}"
            err = str(e)
        except Exception as e:
            passed = False
            actual = f"Exception raised: {type(e).__name__}: {e}"
            err = str(e)

        result = ProbeResult(
            number=number,
            name=name,
            passed=passed,
            expected=expected,
            actual=actual,
            error=err,
        )
        self.results.append(result)

        status_str = "PASS" if passed else "FAIL"
        print(f"Status:   [{status_str}]")
        print(f"Expected: {expected}")
        print(f"Actual:   {actual}")
        return passed

    def summary(self) -> int:
        print("\n================== PROBE SUMMARY ==================")
        failed = 0
        for r in self.results:
            status = "PASS" if r.passed else "FAIL"
            print(f"Probe {r.number:2d}: [{status}] {r.name}")
            if not r.passed:
                failed += 1
                print(f"          Expected: {r.expected}")
                print(f"          Actual:   {r.actual}")

        print("===================================================")
        print(f"Total: {len(self.results)}, Passed: {len(self.results) - failed}, Failed: {failed}")
        return 0 if failed == 0 else 1


def force_open_election(cur, window_minutes=480, extra_settings=None, opened_minutes_ago=1):
    """Open the seeded election directly as schema owner, satisfying the T120 open gate."""
    from psycopg import sql

    if extra_settings:
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = {}").format(sql.Identifier(k), sql.Literal(v))
            for k, v in extra_settings.items()
        )
        cur.execute(sql.SQL("UPDATE election SET {};").format(assignments))

    with cur.connection.transaction():
        cur.execute(
            "UPDATE election SET scheduled_opens_at = "
            "clock_timestamp() - make_interval(mins => %s) - interval '1 minute', "
            "window_minutes = %s;",
            (opened_minutes_ago, window_minutes),
        )
        cur.execute(
            """
            WITH t AS (
                SELECT scheduled_opens_at + interval '1 minute' AS opens_at
                FROM election
            )
            UPDATE election
            SET roster_frozen = true,
                initial_voter_count = (SELECT count(*) FROM voter),
                voter_count = (SELECT count(*) FROM voter),
                roster_hash = internal_roster_hash(),
                ballot_frozen = true,
                ballot_hash = internal_ballot_hash(id),
                frozen_ballot_at = COALESCE(frozen_ballot_at, t.opens_at),
                status = 'open',
                opens_at = t.opens_at,
                closes_at = t.opens_at + make_interval(mins => election.window_minutes),
                published_at = t.opens_at,
                published_closes_at = t.opens_at + make_interval(mins => election.window_minutes),
                published_window_minutes = election.window_minutes
            FROM t
            WHERE id = (SELECT id FROM election LIMIT 1);
            """,
        )


def assert_reporting_dormant(cur, tables, *, check_functions=True) -> None:
    """Catalog assertions for the dormant `reporting` role (constitution v2.0.1).

    The harness never logs in as reporting. It proves, from the catalog through a privileged
    connection, that the role cannot log in, owns and can reach nothing and may execute no
    application function. `tables` is the list of voting tables to check.
    """
    cur.execute("SELECT rolcanlogin, rolsuper, rolbypassrls, rolreplication FROM pg_roles WHERE rolname = 'reporting';")
    assert cur.fetchone() == (False, False, False, False), "reporting must be NOLOGIN with no elevated attribute"

    # Not the owner of, nor a member of the owner of, any object: it cannot ALTER/DROP/DISABLE anything.
    cur.execute("SELECT pg_has_role('reporting', 'schema_owner', 'MEMBER');")
    assert cur.fetchone()[0] is False, "reporting is a member of schema_owner"
    cur.execute("""
        SELECT count(*) FROM pg_class c JOIN pg_roles o ON o.oid = c.relowner
        WHERE o.rolname = 'reporting';
    """)
    assert cur.fetchone()[0] == 0, "reporting owns relations"

    for table in tables:
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            cur.execute("SELECT has_table_privilege('reporting', %s, %s);", (table, priv))
            assert cur.fetchone()[0] is False, f"reporting has {priv} on table {table}"

    cur.execute("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'S'
          AND (has_sequence_privilege('reporting', c.oid, 'USAGE')
               OR has_sequence_privilege('reporting', c.oid, 'SELECT')
               OR has_sequence_privilege('reporting', c.oid, 'UPDATE'));
    """)
    assert cur.fetchall() == [], "reporting has sequence privileges"

    if check_functions:
        cur.execute("""
            SELECT p.proname FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            LEFT JOIN pg_depend d ON d.objid = p.oid AND d.deptype = 'e'
            WHERE n.nspname = 'public' AND d.objid IS NULL
              AND has_function_privilege('reporting', p.oid, 'EXECUTE')
            ORDER BY 1;
        """)
        assert cur.fetchall() == [], "reporting has an active application-function grant"


# T272: functions in these schemas are PostgreSQL built-ins that every role may execute by design.
SYSTEM_FUNCTION_SCHEMAS = ("pg_catalog", "information_schema")
FUNCTION_SWEEP_ROLES = ("voter_app", "admin_app", "close_role", "reporting")


def unauthorized_function_privileges(cur, allowed_by_role):
    """Every (grantee, signature) that may EXECUTE a function it is not named for.

    Sweeps EVERY function outside pg_catalog and information_schema, extension members included (the older
    probes filter extension members out, which is how PUBLIC EXECUTE on pgcrypto went unnoticed).
    `allowed_by_role` maps voter_app, admin_app, close_role and reporting to the set of identity signatures
    ("name(type,type)") each may execute. PUBLIC may execute nothing. Roles inherit PUBLIC's privileges in
    has_function_privilege, so a PUBLIC leak also shows up under each application role.
    """
    cur.execute(
        """
        SELECT p.oid, p.proname,
               COALESCE((SELECT array_agg(t::regtype::text ORDER BY o)
                         FROM unnest(p.proargtypes::oid[]) WITH ORDINALITY AS u(t, o)), '{}'),
               n.nspname,
               EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                       AND d.objid = p.oid AND d.deptype = 'e')
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname <> ALL(%s) AND n.nspname NOT LIKE 'pg\\_toast%%' AND n.nspname NOT LIKE 'pg\\_temp%%'
        ORDER BY n.nspname, p.proname, 3
        """,
        (list(SYSTEM_FUNCTION_SCHEMAS),),
    )
    functions = cur.fetchall()
    leaks = []
    for oid, name, types, schema, is_extension in functions:
        signature = f"{name}({','.join(types)})"
        label = f"{schema}.{signature}" + (" [extension]" if is_extension else "")
        cur.execute("SELECT has_function_privilege('public', %s, 'EXECUTE');", (oid,))
        if cur.fetchone()[0]:
            leaks.append(f"PUBLIC: {label}")
        for role in FUNCTION_SWEEP_ROLES:
            cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (role, oid))
            if cur.fetchone()[0] and (schema != "public" or signature not in allowed_by_role.get(role, set())):
                leaks.append(f"{role}: {label}")
    return leaks
