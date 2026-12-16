import threading

import psycopg
import pytest

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


def reset_election(admin_idle_minutes=15, step_up_minutes=5):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session,
                         choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())
            cur.execute("""
                UPDATE election
                SET admin_idle_minutes = %s,
                    step_up_minutes = %s;
            """, (admin_idle_minutes, step_up_minutes))


def start_session(token_byte):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (bytes([token_byte]) * 32,))
            return cur.fetchone()[0]


def test_admin_session_lifecycle_and_actions():
    reset_election()
    token_a = bytes([1]) * 32
    token_b = bytes([2]) * 32

    first = start_session(1)
    assert first["status"] == "ok"
    assert first["session_id"]
    assert first["expires_at"] is not None

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (token_a,))
            assert cur.fetchone()[0] == "active"
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'login';")
            assert cur.fetchone()[0] == 1

    second = start_session(2)
    assert second["status"] == "ok"
    assert second["session_id"] != first["session_id"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (token_a,))
            assert cur.fetchone()[0] == "active"
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (token_b,))
            assert cur.fetchone()[0] == "active"
            cur.execute("SELECT count(*) FROM admin_session WHERE state = 'active';")
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'login';")
            assert cur.fetchone()[0] == 2

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_touch(%s);", (token_b,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_step_up(%s);", (token_b,))
            assert cur.fetchone()[0] == "ok"
            cur.execute("SELECT admin_end_session(%s);", (token_b,))
            cur.fetchone()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state, step_up_at IS NOT NULL FROM admin_session WHERE token_hash = %s;", (token_b,))
            state, stepped = cur.fetchone()
            assert state == "ended"
            assert stepped is True
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'logout';")
            assert cur.fetchone()[0] == 1


def test_admin_touch_expires_stale_session_and_step_up_requires_active_session():
    reset_election(admin_idle_minutes=1)
    token = bytes([3]) * 32
    started = start_session(3)
    assert started["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE admin_session
                SET last_seen_at = clock_timestamp() - interval '2 minutes'
                WHERE token_hash = %s;
            """, (token,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_touch(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "stale"
            cur.execute("SELECT admin_step_up(%s);", (token,))
            assert cur.fetchone()[0] == "invalid_session"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (token,))
            assert cur.fetchone()[0] == "ended"


def test_admin_start_session_expires_stale_sessions_before_enforcing_limit():
    reset_election(admin_idle_minutes=1)
    stale_token = bytes([4]) * 32
    current_token = bytes([5]) * 32
    newest_token = bytes([6]) * 32

    start_session(4)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE admin_session
                SET last_seen_at = clock_timestamp() - interval '2 minutes'
                WHERE token_hash = %s;
                """,
                (stale_token,),
            )

    start_session(5)
    start_session(6)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT token_hash, state
                FROM admin_session
                WHERE token_hash IN (%s, %s, %s);
                """,
                (stale_token, current_token, newest_token),
            )
            states = dict(cur.fetchall())

    assert states == {
        stale_token: "ended",
        current_token: "active",
        newest_token: "active",
    }


def test_third_admin_session_evicts_only_the_oldest():
    reset_election()
    token_a = bytes([20]) * 32
    token_b = bytes([21]) * 32
    token_c = bytes([22]) * 32

    first = start_session(20)
    second = start_session(21)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_step_up(%s);", (token_b,))
            assert cur.fetchone()[0] == "ok"

    third = start_session(22)
    assert third["evicted_session_id"] == first["session_id"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT token_hash, state, actor, step_up_at IS NOT NULL
                FROM admin_session
                WHERE token_hash IN (%s, %s, %s);
                """,
                (token_a, token_b, token_c),
            )
            sessions = {row[0]: row[1:] for row in cur.fetchall()}
            cur.execute(
                """
                SELECT actor, details
                FROM admin_action
                WHERE action = 'login'
                  AND details->>'session_id' = %s;
                """,
                (third["session_id"],),
            )
            third_action = cur.fetchone()

    assert sessions[token_a] == ("ended", "chairman", False)
    assert sessions[token_b] == ("active", "chairman", True)
    assert sessions[token_c] == ("active", "chairman", False)
    assert third_action[0] == "chairman"
    assert third_action[1]["evicted_session_id"] == first["session_id"]
    assert second["session_id"] != third["session_id"]


def test_admin_session_oldest_tie_breaks_by_id():
    reset_election()
    first = start_session(23)
    second = start_session(24)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE admin_session
                SET created_at = clock_timestamp() - interval '1 minute'
                WHERE id IN (%s, %s);
                """,
                (first["session_id"], second["session_id"]),
            )
            cur.execute(
                """
                SELECT id::text
                FROM admin_session
                WHERE state = 'active'
                ORDER BY created_at, id
                LIMIT 1;
                """
            )
            expected_eviction = cur.fetchone()[0]

    third = start_session(25)
    assert third["evicted_session_id"] == expected_eviction

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id::text, state
                FROM admin_session
                WHERE id IN (%s, %s, %s);
                """,
                (first["session_id"], second["session_id"], third["session_id"]),
            )
            states = dict(cur.fetchall())

    assert states[expected_eviction] == "ended"
    assert sum(state == "active" for state in states.values()) == 2


def test_concurrent_admin_session_starts_never_leave_more_than_two_active():
    reset_election()
    initial_token = bytes([26]) * 32
    initial = start_session(26)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE admin_session
                SET created_at = clock_timestamp() - interval '1 minute'
                WHERE id = %s;
                """,
                (initial["session_id"],),
            )

    barrier = threading.Barrier(2)
    results = []
    errors = []

    def concurrent_start(token_byte):
        try:
            barrier.wait()
            results.append(start_session(token_byte))
        except Exception as exc:  # surfaced by the assertions below
            errors.append(exc)

    threads = [
        threading.Thread(target=concurrent_start, args=(27,)),
        threading.Thread(target=concurrent_start, args=(28,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert all(result["status"] == "ok" for result in results)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM admin_session WHERE state = 'active';")
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (initial_token,))
            assert cur.fetchone()[0] == "ended"
            cur.execute("SELECT count(*) FROM admin_session WHERE actor <> 'chairman';")
            assert cur.fetchone()[0] == 0


def test_admin_session_unknown_token_is_rejected():
    reset_election()
    unknown = bytes([9]) * 32
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_touch(%s);", (unknown,))
            assert cur.fetchone()[0]["status"] == "invalid_session"
            cur.execute("SELECT admin_step_up(%s);", (unknown,))
            assert cur.fetchone()[0] == "invalid_session"
