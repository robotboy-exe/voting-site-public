"""T171: real-browser check of the mandatory review path, with and without JavaScript.

Starts the real Flask app on a local port with the delivered CSP and drives Chromium
through login, missing-selection error, review, edit and final submit. Skips only when
node or the preinstalled playwright module is unavailable (reported as NOT VERIFIED).
"""
import json
import shutil
import subprocess
import threading
from pathlib import Path

import psycopg
import pytest
from werkzeug.serving import make_server

from helpers import force_open_election
from test_voter_routes import OWNER_URL, ADMIN_URL, VOTER_URL, reset_dev_db, _make_unopposed
from app import create_app
from app.config import Config

SCRIPT = Path(__file__).parent / "browser" / "t171_review.js"


def _playwright_available():
    if not shutil.which("node"):
        return False
    probe = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True)
    return probe.returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_t171_review_path_in_a_real_browser_with_and_without_javascript():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _make_unopposed(cur, "Vice President")
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 2;")
            m_js, m_nojs = [r[0] for r in cur.fetchall()]

    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", max_pool_conn=2, min_pool_conn=1,
    ))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(
            ["node", str(SCRIPT), f"http://localhost:{server.server_port}", m_js, m_nojs],
            capture_output=True, text=True, timeout=120,
        )
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-800:]
    o = json.loads(run.stdout.strip().splitlines()[-1])

    # JavaScript on: screens, then a client-side review; nothing is sent until the final submit.
    assert o["js_initial"] == {"ballot": True, "review": False}
    # T241 replaces the old "click Review with a missing pick" step: Next is disabled and names
    # the missing contested position, and the Review control only exists on the last screen.
    assert o["js_missing"]["nextDisabled"] and "President" in o["js_missing"]["hint"]
    assert not o["js_missing"]["reviewVisible"] and o["js_missing"]["visibleCards"] == 1
    assert o["js_missing"]["ballot"] and not o["js_missing"]["review"] and o["js_missing"]["url"] == "/ballot"
    # Second screen: the locked sole candidate counts as complete; only the contested one is named.
    assert "General Secretary" in o["js_second"]["hint"] and "Vice President" not in o["js_second"]["hint"]
    assert o["js_second"]["reviewVisible"] and o["js_second"]["reviewDisabled"]
    assert not o["js_second"]["nextVisible"] and o["js_second"]["visibleCards"] == 2
    assert o["js_ready"] == {"reviewDisabled": False, "hintVisible": False}
    assert o["js_review"]["review"] and not o["js_review"]["ballot"]
    assert o["js_review"]["url"] == "/ballot" and o["js_review"]["postsSinceLogin"] == 0
    assert len(o["js_review"]["items"]) == 3 and any("(Unopposed)" in i for i in o["js_review"]["items"])
    assert o["js_review"]["changeLinks"] == ["#screen-1", "#screen-2", "#screen-2"]
    assert not o["js_review"]["submitDisabled"]
    assert o["js_edit"]["ballot"] and not o["js_edit"]["review"] and o["js_edit"]["kept"] == 2
    assert o["js_change_link"]["ballot"] and not o["js_change_link"]["review"]
    assert o["js_change_link"]["visibleCards"] == ["President"] and o["js_change_link"]["kept"] == 2
    assert o["js_final"]["url"] == "/done" and o["js_final"]["posts"] == ["/vote"]
    assert o["js_final"]["violations"] == []

    # JavaScript off: the same steps are server-rendered; no control submits straight to /vote.
    assert o["nojs_initial"] == {"reviewSubmit": True, "finalSubmitVisible": False, "submitButtonsVisible": 1}
    assert o["nojs_missing"]["url"] == "/review" and "Missing:" in o["nojs_missing"]["error"]
    assert len(o["nojs_review"]["items"]) == 3 and o["nojs_review"]["hasConfirm"]
    assert o["nojs_edit"] == {"kept": 2, "ballotVisible": True}
    assert o["nojs_final"]["url"] == "/done"
