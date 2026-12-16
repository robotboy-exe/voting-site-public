"""T337: the first request after the database dropped the app's connections still succeeds.

A Postgres restart (or any server-side disconnect) leaves dead connections in the pool. Without a health
check on checkout, the first request that picks one raises OperationalError and the voter sees a 500.
The pools pass ConnectionPool.check_connection so a dead connection is replaced before it is handed out.
"""
import time

import psycopg

from test_t315_voter_timeouts import _login, _open_and_matric
from test_voter_routes import app_client  # noqa: F401  (fixture)


def _terminate_app_backends(role):
    # libpq defaults (PGUSER, PGHOST from the environment) give the throwaway-cluster superuser.
    with psycopg.connect(dbname="voting_dev", autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM (SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE usename = %s AND datname = 'voting_dev') t;", (role,))
            killed = cur.fetchone()[0]
            deadline = time.time() + 5
            while time.time() < deadline:
                cur.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s AND datname = 'voting_dev';",
                            (role,))
                if cur.fetchone()[0] == 0:
                    break
                time.sleep(0.05)
    return killed


def test_first_login_after_voter_backends_were_terminated_succeeds(app_client):  # noqa: F811
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)  # the pool now holds a live voter_app connection

    assert _terminate_app_backends("voter_app") >= 1

    # A different phone: no voter session cookie, so GET / touches no connection (with a session cookie it
    # would use, and silently swallow, the dead connection) and POST /login is the first request to hit it.
    other = app.test_client()
    assert other.get("/").status_code == 200
    cookie = other.get_cookie("login_csrf").value
    csrf = app.csrf_manager.generate_token(f"login_form_{cookie}")
    resp = other.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    assert resp.status_code == 303, "the first request after the disconnect must not be a 500"
    assert resp.headers["Location"] == "/ballot"


def test_first_admin_pool_use_after_admin_backends_were_terminated_succeeds(app_client):  # noqa: F811
    from app.db import get_admin_connection

    with get_admin_connection() as conn:
        conn.execute("SELECT 1")
    assert _terminate_app_backends("admin_app") >= 1
    with get_admin_connection() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
