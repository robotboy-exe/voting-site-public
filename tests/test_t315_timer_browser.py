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
from test_voter_routes import ADMIN_URL, OWNER_URL, VOTER_URL, reset_dev_db


SCRIPT = Path(__file__).parent / "browser" / "t315_timer.js"


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_absolute_expiry_warns_redirects_and_clears_notice_in_a_real_browser(monkeypatch):
    # T336: the page timer follows the server clock, so the real session expiry is made a few seconds away
    # (server side), not the phone clock shifted. The database expiry check still decides the notice.
    from datetime import datetime, timedelta, timezone
    from app.voter import routes as voter_routes
    monkeypatch.setattr(
        voter_routes, "_normalise_expiry",
        lambda value: (datetime.now(timezone.utc) + timedelta(seconds=6)).isoformat(),
    )
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number DESC LIMIT 1;")
            matric = cur.fetchone()[0]

    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL,
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        max_pool_conn=2,
        min_pool_conn=1,
    ))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(
            ["node", str(SCRIPT), f"http://localhost:{server.server_port}", matric],
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        server.shutdown()

    assert run.returncode == 0, run.stderr[-800:] + run.stdout[-400:]
    observed = json.loads(run.stdout.strip().splitlines()[-1])
    assert observed["expiry"]
    assert observed["warningText"] == "About 2 minutes left. Send your vote."
    assert observed["finalPath"] == "/"
    assert observed["noticeShown"] and observed["loginHeading"] and observed["noticeCleared"]
    assert observed["dialogs"] == []
    assert observed["errors"] == []
    assert observed["violations"] == []
