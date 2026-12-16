"""T336: the voter countdown follows the server clock, not the phone clock.

The ballot carries the server's time at render (data-server-now); ballot-timer.js turns it into an offset
against the phone's Date.now() at load. And /?reason=expired clears the voter cookie only when the session
is really expired by the existing server-side check (the database clock).
"""
import json
import shutil
import subprocess
import threading
from pathlib import Path

import psycopg
import pytest
from werkzeug.serving import make_server

from app import create_app
from app.config import Config
from helpers import force_open_election
from test_t315_voter_timeouts import _login, _open_and_matric
from test_voter_routes import ADMIN_URL, OWNER_URL, VOTER_URL, app_client, reset_dev_db

SCRIPT = Path(__file__).parent / "browser" / "t336_clock_skew.js"


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


def test_ballot_carries_server_time_and_script_uses_an_offset(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)

    ballot = client.get("/ballot")
    assert ballot.status_code == 200
    import re
    m = re.search(rb'data-server-now="([^"]+)"', ballot.data)
    assert m, "ballot timer has no server time"
    from datetime import datetime, timezone
    served = datetime.fromisoformat(m.group(1).decode())
    assert served.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - served).total_seconds()) < 30

    body = client.get("/static/ballot-timer.js").data
    assert b"data-server-now" in body
    # The countdown is never computed from the bare phone clock any more.
    assert b"expiresAt - Date.now()" not in body


def test_reason_expired_keeps_the_cookie_of_a_session_that_is_not_expired(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)
    cookie = client.get_cookie("v_session").value

    resp = client.get("/?reason=expired")
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/"
    cleared = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_session=")]
    assert cleared == [], "a live session's cookie must not be cleared by a phone-side claim of expiry"
    assert client.get_cookie("v_session").value == cookie

    follow = client.get("/", follow_redirects=False)
    assert follow.status_code == 303 and follow.headers["Location"] == "/ballot"
    assert b"Your time ran out" not in client.get("/").data


def test_reason_expired_still_clears_a_really_expired_session(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)
    with client.session_transaction() as sess:
        sess["voter_expires_at"] = "2000-01-01T00:00:00+00:00"

    resp = client.get("/?reason=expired")
    assert resp.status_code == 303 and resp.headers["Location"] == "/"
    cleared = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_session=")]
    assert cleared and "Expires=Thu, 01 Jan 1970" in cleared[0]
    page = client.get("/")
    assert b"Your time ran out. Log in again." in page.data


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_fast_and_slow_phone_clocks_do_not_change_the_countdown():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number DESC LIMIT 1;")
            matric = cur.fetchone()[0]

    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", max_pool_conn=2, min_pool_conn=1,
    ))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(["node", str(SCRIPT), f"http://localhost:{server.server_port}", matric],
                             capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-800:] + run.stdout[-400:]
    observed = json.loads(run.stdout.strip().splitlines()[-1])

    for label in ("accurate", "fast_20min", "slow_20min"):
        o = observed[label]
        assert o["errors"] == [], label
        assert o["path"] == "/ballot", f"{label}: left the ballot, visited {o['visited']}"
        assert not any(v.startswith("/?reason=expired") for v in o["visited"]), label
        assert o["shownSeconds"] is not None and abs(o["shownSeconds"] - o["trueRemaining"]) <= 5, (label, o)
