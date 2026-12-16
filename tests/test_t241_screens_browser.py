"""T241: real-browser check of the grouped ballot screens under the delivered CSP.

Drives Chromium through a non-contiguous group (screen 1 = President + General Secretary, screen 2 =
Vice President) with a vetted picture on each screen. Skips only when node or the preinstalled
playwright module is unavailable (reported as NOT VERIFIED).
"""
import hashlib
import json
import shutil
import subprocess
import threading
from pathlib import Path

import psycopg
import pytest
from werkzeug.serving import make_server

from helpers import force_open_election
from test_voter_routes import OWNER_URL, ADMIN_URL, VOTER_URL, reset_dev_db
from app import create_app
from app.config import Config

SCRIPT = Path(__file__).parent / "browser" / "t241_screens.js"


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_t241_grouped_screens_in_a_real_browser(tmp_path):
    fixtures = Path(__file__).parent / "fixtures" / "candidate_images"
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    digests = {}
    for title, name in (("President", "lossy_400.webp"), ("Vice President", "lossless_300x200.webp")):
        data = (fixtures / name).read_bytes()
        digests[title] = hashlib.sha256(data).hexdigest()
        (static / "candidates" / f"{digests[title]}.webp").write_bytes(data)
    # The real static files (css, js) are served from the repo; only candidates come from the tmp folder.
    shutil.copy("app/static/app.css", static / "app.css")
    shutil.copy("app/static/review.js", static / "review.js")
    shutil.copy("app/static/ballot-init.js", static / "ballot-init.js")
    shutil.copy("app/static/ballot-timer.js", static / "ballot-timer.js")
    shutil.copy("app/static/header-logo.png", static / "header-logo.png")

    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE position SET screen_group = NULL;")
            cur.execute("UPDATE position SET screen_group = 7 WHERE title IN ('President', 'General Secretary');")
            for title in ("President", "Vice President"):
                cur.execute("""
                    UPDATE choice SET image_path = %s, image_sha256 = %s
                    WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                                WHERE p.title = %s ORDER BY c.display_order LIMIT 1);
                """, (f"candidates/{digests[title]}.webp", digests[title], title))
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]

    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", max_pool_conn=2, min_pool_conn=1,
    ))
    app.static_folder = str(static)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(["node", str(SCRIPT), f"http://localhost:{server.server_port}", matric],
                             capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-800:] + run.stdout[-400:]
    o = json.loads(run.stdout.strip().splitlines()[-1])

    s1 = ["President", "General Secretary"]
    # Screen 1: the non-contiguous group shares it; nothing is pre-selected; later segment is closed.
    assert o["initial"]["titles"] == s1
    assert [s["status"] for s in o["initial"]["segs"]] == ["current", "later"]
    assert o["initial"]["segs"][0]["current"] == "step" and o["initial"]["segs"][1]["disabled"]
    assert "President" in o["initial"]["hint"] and "General Secretary" in o["initial"]["hint"]
    assert o["initial"]["nextDisabled"] and not o["initial"]["prevVisible"] and not o["initial"]["reviewVisible"]
    assert o["initial"]["domCards"] == 3 and o["initial"]["forms"] == 1 and o["initial"]["autocomplete"] == "off"
    # No visible step count: the progress text carries only the hidden status words and position names.
    assert not any(ch.isdigit() for ch in o["initial"]["progressText"])
    # Picture sources are set only for the screen being shown.
    assert o["initial"]["imgSrcPerScreen"] == [1, 0] and o["initial"]["imageRequests"] <= 1

    # No later-screen skip, by hash or by clicking the later segment.
    assert o["skip_hash"]["titles"] == s1 and o["skip_click"]["titles"] == s1
    assert o["s1_done"]["nextDisabled"] is False and o["s1_done"]["hintVisible"] is False

    assert o["s2"]["titles"] == ["Vice President"]
    assert [s["status"] for s in o["s2"]["segs"]] == ["completed", "current"]
    assert o["s2"]["segs"][0]["checkVisible"] and not o["s2"]["segs"][1]["checkVisible"]
    assert o["s2"]["prevVisible"] and not o["s2"]["nextVisible"] and o["s2"]["reviewVisible"]
    assert o["s2"]["focus"] == "screen-2"
    assert o["s2"]["imgSrcPerScreen"] == [1, 1] and o["s2"]["imageRequests"] == 2

    # Previous keeps picks; completed segments reopen.
    assert o["back_to_s1"] == {"titles": s1, "kept": 2}
    assert o["reopen"]["titles"] == ["Vice President"]
    assert o["reopen_completed"] == {"titles": s1, "kept": 2}

    # History restoration returns the controls to their server-rendered (empty) state on screen 1.
    assert o["history"]["before"] == 3 and o["history"]["after"] == 0 and o["history"]["titles"] == s1
    assert [s["status"] for s in o["history"]["segs"]] == ["current", "later"]

    # Server rejection restores valid picks and opens/focuses the first incomplete screen.
    assert "Missing: Vice President" in o["rejected"]["error"]
    assert o["rejected"]["titles"] == ["Vice President"] and o["rejected"]["kept"] == 2
    assert o["rejected"]["focus"] == "screen-2"
    assert [s["status"] for s in o["rejected"]["segs"]] == ["completed", "current"]

    # One compact row per position; the review sends nothing; the only ballot write is one final /vote.
    assert o["review"] == {"rows": 3, "submitDisabled": False, "postsDuringReview": 0}
    assert o["final"]["url"] == "/done" and o["final"]["posts"] == ["/vote"] and o["final"]["violations"] == []
