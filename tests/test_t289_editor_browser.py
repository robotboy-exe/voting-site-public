"""T286-T290: the ballot editor in a real browser at phone width (Chromium via node + playwright).

Skips only when node or the preinstalled playwright module is unavailable (reported as NOT VERIFIED).
This is headless Chromium emulating a phone, not a real phone.
"""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import psycopg
import pyotp
import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app import create_app
from app.config import Config
from app.security import hash_token
from tests.test_candidate_images import ADMIN_URL, LOSSY, OWNER_URL, VOTER_URL, _reset_election  # noqa: F401
from tests.test_t276_ballot_editor import editor_fields, stored

SCRIPT = Path(__file__).parent / "browser" / "t289_editor.js"


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_editor_on_a_phone_sized_browser(tmp_path):
    _reset_election()
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    for name in ("app.css", "ballot-editor.js", "ballot-screens-model.js", "ballot-preview.js", "header-logo.png"):
        shutil.copy(Path("app/static") / name, static / name)
    # The stylesheet names the self-hosted font; without its folder the browser logs a 404 for it.
    shutil.copytree(Path("app/static/fonts"), static / "fonts")
    secret = pyotp.random_base32()
    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", admin_password_hash=generate_password_hash("x", method="scrypt"),
        admin_totp_secret=secret, max_pool_conn=2, min_pool_conn=1,
    ))
    app.static_folder = str(static)

    # A session that has NOT stepped up (a fresh login), and a four-position ballot saved first.
    raw = "browser-admin-" + os.urandom(8).hex()
    th = hash_token(raw)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute("SELECT admin_start_session(%s)", (th,))
        conn.execute("SELECT admin_step_up(%s)", (th,))
    client = app.test_client()
    client.set_cookie("a_session", raw, path="/admin")
    res = client.post("/admin/ballot", data=editor_fields(app, th, [
        ("President", False, [("Alice", "", ""), ("Bola", "", "")]),
        ("Vice President", False, [("Chidi", "", "")]),
        ("Secretary", False, [("Dayo", "", ""), ("Emeka", "", "")]),
        ("Treasurer", False, [("Femi", "", "")]),
    ]))
    assert res.status_code == 303
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE admin_session SET step_up_at = clock_timestamp() - interval '2 hours' WHERE token_hash = %s", (th,))

    webp = tmp_path / "pic.webp"
    webp.write_bytes(LOSSY)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(
            ["node", str(SCRIPT), f"http://localhost:{server.server_port}", raw, pyotp.TOTP(secret).now(), str(webp)],
            capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-1500:] + run.stdout[-500:]
    o = json.loads(run.stdout.strip().splitlines()[-1])

    # The one console line allowed is the browser's note of the expected 403 that asks for the code.
    assert o["violations"] == [], o["violations"]
    assert o["consoleErrors"] == ["Failed to load resource: the server responded with a status of 403 (FORBIDDEN)"], o["consoleErrors"]
    # navigation: Dashboard first, ballot is the current page, visible without scrolling
    assert [n["text"] for n in o["nav"]] == ["Dashboard", "Roster", "Ballot", "Voting", "Settings", "Activity Log", "Results"]
    assert [n["text"] for n in o["nav"] if n["current"] == "page"] == ["Ballot"]
    assert o["navInFirstScreen"] is True
    assert o["pageOverflowsSideways"] is False and o["pageOverflowsSidewaysAfter"] is False
    # T291: stacked compact cards, no swipe strip
    assert o["cardCount"] == 4 and o["noStrip"] is True
    # the arrows reorder: card 2 down, then it comes back up
    assert o["arrowAfterDown"] == ["President", "Secretary", "Vice President", "Treasurer"]
    assert o["arrowAfterUp"] == ["President", "Vice President", "Secretary", "Treasurer"]
    # screens, driven from the Screens card
    titles = lambda s: [c["title"] for c in s]
    assert o["rowTitles0"] == ["President", "Vice President", "Secretary", "Treasurer"]
    assert [c["screen"] for c in o["s0"]] == ["Screen 1", "Screen 2", "Screen 3", "Screen 4"]
    assert o["s0"][0]["disabled"] is True and not any(c["joined"] for c in o["s0"])
    assert o["sum0"] == "Screen 1: President. Screen 2: Vice President. Screen 3: Secretary. Screen 4: Treasurer."
    # the link between rows 1 and 2 joins them; the badges and the summary follow the same model
    assert [c["screen"] for c in o["s1"]] == ["Screen 1", "Screen 1", "Screen 2", "Screen 3"]
    assert o["sum1"] == "Screen 1: President + Vice President. Screen 2: Secretary. Screen 3: Treasurer."
    assert o["linkLabelJoined"] == "Split Vice President from President"
    # Secretary jumps over the whole box
    assert titles(o["s2"]) == ["Secretary", "President", "Vice President", "Treasurer"]
    assert [c["screen"] for c in o["s2"]] == ["Screen 1", "Screen 2", "Screen 2", "Screen 3"]
    assert o["sum2"] == "Screen 1: Secretary. Screen 2: President + Vice President. Screen 3: Treasurer."
    # Vice President moves up inside the box and stays in it
    assert titles(o["s3"]) == ["Secretary", "Vice President", "President", "Treasurer"]
    assert [c["screen"] for c in o["s3"]] == ["Screen 1", "Screen 2", "Screen 2", "Screen 3"]
    # moved up again from the top of the box it leaves, as a screen of its own
    assert titles(o["s3b"]) == ["Secretary", "Vice President", "President", "Treasurer"]
    assert [c["screen"] for c in o["s3b"]] == ["Screen 1", "Screen 2", "Screen 3", "Screen 4"]
    assert [c["screen"] for c in o["s3c"]] == ["Screen 1", "Screen 2", "Screen 2", "Screen 3"]
    # removing the head of a box: the next member heads it, nothing joins the screen above
    assert o["confirmShown"] is True
    assert titles(o["s4"]) == ["Secretary", "President", "Treasurer"]
    assert o["s4"][1]["joined"] is False and [c["screen"] for c in o["s4"]] == ["Screen 1", "Screen 2", "Screen 3"]
    assert o["sum4"] == "Screen 1: Secretary. Screen 2: President. Screen 3: Treasurer."
    assert titles(o["s5"]) == ["President", "Secretary", "Treasurer"] and o["firstCardSwitchDisabled"] is True
    assert [c["num"] for c in o["s5"]] == ["1", "2", "3"] and [c["value"] for c in o["s5"]] == ["1", "2", "3"]
    # the position cards carry no screen control at all
    assert o["cardControlsLeft"] == [0, 0, 0]
    # upload with a lapsed code: the box opens, the file is kept, the code finishes it
    assert "authenticator code" in o["promptText"].lower()
    assert o["pictureSet"] is True and o["rowButtonText"] == "Replace picture" and o["thumbShown"] is True
    assert "Picture added" in o["noteAfterUpload"]
    assert "President: Alice" in o["cardDraftUse"]
    assert o["cardButtons"] == [False, False, True]          # Replace and Remove shown, Delete hidden while used
    assert o["afterRemoveDraftUse"].endswith("not used") and o["rowAfterRemove"] == ""
    assert o["deleteVisible"] is True and o["picturesLeft"] == 0
    # the link made in the Screens card is saved (as the existing group field) and read back
    assert o["beforeSave"] == "Screen 1: President. Screen 2: Secretary + Treasurer."
    assert o["afterSaveSummary"] == o["beforeSave"] and o["afterSaveBadges"] == ["Screen 1", "Screen 2", "Screen 2"]
    assert o["afterSaveNotice"].startswith("Ballot saved") and o["noteInPreview"] is True
    # T293: the saved page opens on the preview, with the success message at the top of it
    assert o["afterSaveUrl"].endswith("#ballot-preview") and abs(o["previewTopAfterSave"]) <= 60, (o["afterSaveUrl"], o["previewTopAfterSave"])
    assert [(p["title"], p["group"]) for p in stored(app, th)] == [("President", None), ("Secretary", 2), ("Treasurer", 2)]
    # wide screens stack the cards
    assert o["wide"] == {"overflowX": "visible", "pageOverflows": False}
    assert o["confirmShown"] is True
