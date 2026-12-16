import psycopg

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"


def force_open_election(cur, window_minutes=480, opened_minutes_ago=1):
    with cur.connection.transaction():
        cur.execute(
            "UPDATE election SET scheduled_opens_at = "
            "clock_timestamp() - make_interval(mins => %s) - interval '1 minute', "
            "window_minutes = %s;",
            (opened_minutes_ago, window_minutes),
        )
        cur.execute("""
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
        """)


def force_close_election(cur, closed_at=None):
    if closed_at is None:
        cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
    else:
        cur.execute("UPDATE election SET status = 'closed', closed_at = %s;", (closed_at,))


def assert_reporting_dormant(cur, privilege_checks=()):
    """T219: reporting is a dormant NOLOGIN role. Assert it cannot log in and holds none of
    the given privileges, using catalog functions instead of a (now impossible) login.

    privilege_checks: iterable of (kind, object, privilege) with kind 'function' or 'table'.
    """
    cur.execute("SELECT rolcanlogin FROM pg_roles WHERE rolname = 'reporting';")
    assert cur.fetchone() == (False,)
    for kind, obj, privilege in privilege_checks:
        if kind == "function":
            cur.execute("SELECT has_function_privilege('reporting', %s, %s);", (obj, privilege))
        else:
            cur.execute("SELECT has_table_privilege('reporting', %s, %s);", (obj, privilege))
        assert cur.fetchone()[0] is False, (kind, obj, privilege)
