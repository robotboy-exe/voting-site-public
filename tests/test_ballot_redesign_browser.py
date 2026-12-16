"""Ballot redesign 1: real-browser check that the :has()-gated ballot styling applies to the voter ballot
page only, shows a distinct selected tile, keeps the page inside 320 and 360 px at 100% and 200% text, and
keeps the on-page review readable at 360 px and 300% text. Round 2: no button cut by the review card at
768 px and 300% text (D1), Change label inside its pill at 320 px and 300% (D2), "(Unopposed)" on one line
at 390 px (D3), check mark inside its progress segment (D4) and segments at least 44 x 44 px at 200-300%
text on 320 px (D5), with five progress segments. Round 3: every progress segment shows its number or
the check (never both), switching as screens complete, including an unopposed screen and after a changed
pick; the number fits at 320 px (200%, 300% text) and 1280 px (300%); accessible names are unchanged.

Seeds voting_dev (reset), gives one candidate a vetted picture and a 53-character unbroken name, and serves
the app in-thread. Skips only when node or the preinstalled playwright module is unavailable (reported as
NOT VERIFIED).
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

SCRIPT = Path(__file__).parent / "browser" / "ballot_redesign.js"
LONG = "Oluwaseunfunmilayoadebayoakintundeolaniyanogunleyeade"  # 53 characters, no break opportunity


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_ballot_redesign_in_a_real_browser(tmp_path):
    static = tmp_path / "static"
    shutil.copytree("app/static", static)
    (static / "candidates").mkdir(exist_ok=True)
    data = (Path(__file__).parent / "fixtures" / "candidate_images" / "lossy_400.webp").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    (static / "candidates" / f"{digest}.webp").write_bytes(data)

    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE choice SET image_path = %s, image_sha256 = %s, label = %s
                WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                            WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1);
            """, (f"candidates/{digest}.webp", digest, LONG))
            # Three more screens: an unopposed position with a picture (the review mark check needs the
            # pictured, three-column review row) and two contested ones, so the progress bar has five
            # segments and the segment and check mark sizes are tested where they are tight.
            cur.execute("""
                WITH p AS (INSERT INTO position (election_id, title, display_order)
                           SELECT id, 'Welfare Officer', 4 FROM election RETURNING id)
                INSERT INTO choice (position_id, label, display_order, image_path, image_sha256)
                SELECT id, 'Halima Musa', 1, %s, %s FROM p;
            """, (f"candidates/{digest}.webp", digest))
            for order, title in ((5, "Treasurer"), (6, "Sports Director")):
                cur.execute("""
                    WITH p AS (INSERT INTO position (election_id, title, display_order)
                               SELECT id, %s, %s FROM election RETURNING id)
                    INSERT INTO choice (position_id, label, display_order)
                    SELECT id, x.label, x.n FROM p, (VALUES ('Gbenga Ojo', 1), ('Chiamaka Eze', 2)) AS x(label, n);
                """, (title, order))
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
                             capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-800:] + run.stdout[-400:]
    o = json.loads(run.stdout.strip().splitlines()[-1])

    b = o["ballot"]
    # The gated rules apply on the ballot page.
    assert b["cardRadius"] == "24px" and b["cardTop"] == "4px" and b["headerImage"], b
    assert b["tileRadius"] == "14px" and b["tileEdgeBefore"] == "2px", b
    # Selected state: thicker violet edge and a tinted tile, so it does not rest on colour alone.
    assert b["tileEdgeAfter"] == "3px" and b["tileColorAfter"] == "rgb(65, 58, 115)", b
    assert b["tileBgAfter"] == "rgb(241, 236, 247)" and b["tileBgBefore"] == "rgb(255, 255, 255)", b
    # Next starts disabled and reads as disabled (muted plum text); buttons keep the site font.
    assert b["nextColor"] == "rgb(91, 83, 104)", b
    assert b["buttonFont"].startswith('"Source Sans 3"'), b
    for key, g in o["overflow"].items():
        assert g["scrollWidth"] == g["vw"], (key, g)
        assert g["maxSpill"] <= 0.5, (key, g)
    # The on-page review at 360 px and 300% text: rows stack, nothing leaves its row or becomes a sliver.
    rv = o["review300"]
    assert rv["scrollWidth"] == rv["vw"] and len(rv["rows"]) == 6, rv
    assert not any(r["out"] or r["sliver"] for r in rv["rows"]), rv
    # Round 2 fixes.
    # D1: 768 px, 300% text: no button passes the review card (overflow: hidden would cut it) or the ballot card.
    assert o["d1"] == {"ballotActions": 0, "reviewCard": 0}, o["d1"]
    # D2: 320 px, 300% text: each Change label inside its pill, each pill inside its row.
    assert len(o["d2"]["change"]) == 6 and all(c == {"textOut": 0, "pillOut": 0} for c in o["d2"]["change"]), o["d2"]
    # D3: 390 px, normal text: "(Unopposed)" on one line.
    assert o["d3"]["unopposedLines"] == [1], o["d3"]
    for size, segs in o["d45"].items():
        assert len(segs) == 5 and any(s["checkShown"] for s in segs), (size, segs)
        for s in segs:
            # D4: the check mark fits inside its segment.
            assert s["checkW"] <= s["inner"] + 0.5, (size, s)
            # D5: every segment is at least 44 x 44 px at 200% and 300% text on a 320 px screen.
            assert s["h"] >= 44 and s["w"] >= 44, (size, s)
    # Round 3: each progress segment shows its place (1, 2, 3...) or the check, never both and never neither.
    # The check is review.js's "completed" (before the first incomplete screen, not the current one).
    titles = ["President", "Vice President, General Secretary", "Welfare Officer", "Treasurer", "Sports Director"]
    expected = {  # per segment: the number shown, or "check"
        "initial": ["1", "2", "3", "4", "5"],
        "s1Picked": ["1", "2", "3", "4", "5"],            # the current screen keeps its number when chosen
        "onS2": ["check", "2", "3", "4", "5"],
        "s2Complete": ["check", "2", "check", "4", "5"],  # unopposed screen 3 switches once reachable
        "onS3": ["check", "check", "3", "4", "5"],
        "backOnS1": ["1", "check", "check", "4", "5"],
        "s1Changed": ["1", "check", "check", "4", "5"],   # changing a pick keeps the others' checks
        "s2Changed": ["check", "2", "check", "4", "5"],
    }
    for state, want in expected.items():
        segs = o["segNumbers"][state]
        got = ["check" if s["check"] else s["num"] for s in segs]
        assert got == want, (state, got)
        for i, s in enumerate(segs):
            assert s["check"] != (s["num"] is not None) and s["nums"] <= 1, (state, i, s)  # never both, never neither
            assert s["num"] is None or s["fits"], (state, i, s)
            # Accessible names are unchanged: titles and the status word, no number.
            status = "current" if s["current"] else ("completed" if s["check"] else "later")
            assert s["name"] == f"{titles[i]}: {status}", (state, i, s["name"])
    for key, segs in o["segFit"].items():
        assert [s["num"] for s in segs] == ["1", "2", "3", "4", "5"], (key, segs)
        assert all(s["fits"] for s in segs), (key, segs)
    # Pages without #ballot-section keep the previous look as far as the ballot block is concerned (their own
    # voter-pages-style-1 rules are set aside in the page first; there must have been some to set aside).
    aside = o["other"].pop("voterPagesRulesSetAside")
    assert len(aside) == 2 and all(n > 0 for n in aside), aside
    assert o["other"]["verify"] == {"cardRadius": "6px", "bodyBg": "rgb(247, 244, 248)"}, o["other"]
    r = o["other"]["reviewNoScript"]
    assert r["hasBallotSection"] is False and r["cardRadius"] == "6px" and r["itemDisplay"] != "grid", r
    assert r["headerImage"] == "none", r
    assert o["csp"] == [] and o["errors"] == [], (o["csp"], o["errors"])
