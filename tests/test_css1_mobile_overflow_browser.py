"""css-1: real-browser regression checks for the phone layout of /verify and the voter ballot.

- /verify must not scroll sideways at 320 and 360 px (the 64-character hashes wrap), the hashes stay inside
  their card, and a wrapped hash still copies as the exact 64-character string (Ctrl+C, real clipboard).
- A long unbroken candidate name stays inside its label on the ballot at 320 and 360 px.
- The shared button rule uses the site font, not the browser default.

Skips only when node or the preinstalled playwright module is unavailable (reported as NOT VERIFIED).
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
from test_voter_routes import OWNER_URL, ADMIN_URL, VOTER_URL, reset_dev_db
from app import create_app
from app.config import Config

SCRIPT = Path(__file__).parent / "browser" / "css1_overflow.js"
LONG_NAME = "Bartholomew Wolfeschlegelsteinhausenbergerdorff"  # 47 characters, no space to break at


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def observed():
    if not _playwright_available():
        pytest.skip("node + playwright not available (NOT VERIFIED)")
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE choice SET label = %s WHERE label = 'Bob Smith';", (LONG_NAME,))
            force_open_election(cur)  # publishes the roster and ballot hashes shown on /verify
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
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
                             capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-800:] + run.stdout[-400:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("width", ["320", "360"])
def test_verify_page_does_not_scroll_sideways(observed, width):
    v = observed["verify"][width]
    assert v["scrollWidth"] <= v["vw"], f"/verify is {v['scrollWidth']} px wide in a {v['vw']} px viewport"


@pytest.mark.parametrize("width", ["320", "360"])
def test_verify_hashes_wrap_inside_their_card(observed, width):
    hashes = observed["verify"][width]["hashes"]
    assert len(hashes) >= 2  # roster hash and ballot hash are both published once the election is open
    for h in hashes:
        assert h["right"] <= h["cardRight"] + 0.5, h
        assert h["lineBoxes"] > 1, "a 64-character hash must wrap onto more than one line on a phone"


@pytest.mark.parametrize("width", ["320", "360"])
def test_wrapped_hash_still_copies_as_one_string(observed, width):
    copied = observed["verify"][width]["copied"]
    assert len(copied) >= 2
    for c in copied:
        assert len(c["dom"]) == 64
        assert c["clip"] == c["dom"]
        assert not any(ch.isspace() for ch in c["clip"])


@pytest.mark.parametrize("width", ["320", "360"])
def test_long_candidate_name_stays_inside_its_label(observed, width):
    b = observed["ballot"][width]
    assert b["scrollWidth"] <= b["vw"], f"ballot is {b['scrollWidth']} px wide in a {b['vw']} px viewport"
    long_rows = [s for s in b["spills"] if s["text"] == LONG_NAME]
    assert long_rows, "the long-name candidate must be on the first ballot screen"
    assert all(s["spill"] <= 0.5 for s in long_rows), long_rows


def test_shared_button_rule_renders_in_the_site_font(observed):
    assert observed["buttonFont"].startswith('"Source Sans 3"'), observed["buttonFont"]
