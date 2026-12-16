"""Voter pages style 1: real-browser check (Chromium via node + playwright) of the :has()-gated voter page
styling, driven through the real app in four states: draft, open, closed with results not shown, and
closed with results shown to voters.

Two servers share the database: A serves the stylesheet without the voter-pages block (master's
stylesheet), B the full one. The script proves, for every page it reaches:
- each restyled page (not open, closed with and without the results link, done, already voted, results,
  verify in draft, open and closed, and the no-script review) matches exactly its own guard and shows the
  new look; every other page (login, ballot with and without JavaScript, every admin page, the voter and
  admin error pages) matches no guard;
- the pages that must not change are pixel-identical with master's stylesheet and the branch's at 390 and
  1280 px, compared on one loaded page by swapping the stylesheet (the ballot's countdown is masked);
- with every :has() rule removed (what a browser without :has() does) a restyled page computes exactly the
  styles master computes;
- at 320, 360, 390, 768 and 1280 px and 100, 200 and 300% text: no sideways scroll, nothing past the
  viewport, no clipped or overlapping text, no text outside its control, card or row, every tap target at
  least 44 x 44 px and every text run at least WCAG AA contrast, measured from computed CSS;
- no CSP report and no script error.
The no-script vote goes through review, Change, review again and confirm; the stored ballot is checked.
Skips only when node or the preinstalled playwright module is unavailable (reported as NOT VERIFIED).
Headless Chromium only: not a real phone, Safari, Firefox or a screen reader.
"""
import hashlib
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import psycopg
import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app import create_app
from app.config import Config
from app.security import hash_token
from helpers import force_close_election, force_open_election
from test_voter_pages_style_guards import GUARDS, MARKER
from test_voter_routes import ADMIN_URL, OWNER_URL, VOTER_URL, reset_dev_db

SCRIPT = Path(__file__).parent / "browser" / "voter_pages_style.js"
LONG = "Oluwaseunfunmilayoadebayoakintundeolaniyanogunleyeade"  # 53 characters, no break opportunity
PICTURE = Path(__file__).parent / "fixtures" / "candidate_images" / "lossy_400.webp"

# label -> guard that must match (None: no guard may match)
RESTYLED = {
    "verify draft": "verify", "verify open": "verify", "verify closed": "verify", "verify results": "verify",
    "not open": "not_open", "login while not open": "not_open",
    "closed page while open": "closed", "closed, results not shown": "closed",
    "login after close, results not shown": "closed", "closed, results ready": "closed",
    "review without JavaScript": "review", "done": "done",
    "login after voting": "already_voted", "already voted": "already_voted", "results": "results",
}
LAID_OUT = {"verify draft", "verify open", "verify closed", "verify results", "not open", "closed page while open",
            "closed, results not shown", "closed, results ready", "review without JavaScript", "done",
            "already voted", "results"}


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


def _seed(cur, digest, audience):
    cur.execute("UPDATE election SET results_audience = %s;", (audience,))
    cur.execute("""
        UPDATE choice SET image_path = %s, image_sha256 = %s, label = %s
        WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                    WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1);
    """, (f"candidates/{digest}.webp", digest, LONG))
    cur.execute("""
        WITH p AS (INSERT INTO position (election_id, title, display_order)
                   SELECT id, 'Welfare Officer for Academic and Student Affairs', 4 FROM election RETURNING id)
        INSERT INTO choice (position_id, label, display_order, image_path, image_sha256)
        SELECT id, 'Halima Musa', 1, %s, %s FROM p;
    """, (f"candidates/{digest}.webp", digest))
    cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 3;")
    return [r[0] for r in cur.fetchall()]


def _admin_session():
    raw = "voter-pages-admin-" + os.urandom(8).hex()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        assert conn.execute("SELECT admin_start_session(%s)", (hash_token(raw),)).fetchone()[0]["status"] == "ok"
    return raw


def _serve(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_voter_pages_style_in_a_real_browser(tmp_path):
    data = PICTURE.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    css = Path("app/static/app.css").read_text(encoding="utf-8")
    cut = css.rindex("/*", 0, css.index(MARKER))
    statics = {}
    for name, text in (("A", css[:cut]), ("B", css)):
        static = tmp_path / name
        shutil.copytree("app/static", static)
        (static / "candidates").mkdir(exist_ok=True)
        (static / "candidates" / f"{digest}.webp").write_bytes(data)
        (static / "app.css").write_text(text, encoding="utf-8")
        (static / "app-master.css").write_text(css[:cut], encoding="utf-8")  # for the same-page swap
        statics[name] = static
    assert "VOTER BALLOT restyle" in css[:cut] and "--vp-" not in css[:cut]

    config = Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL, election_timezone="Africa/Lagos",
        admin_password_hash=generate_password_hash("x", method="scrypt"), admin_totp_secret="JBSWY3DPEHPK3PXP",
        max_pool_conn=4, min_pool_conn=1,
    )
    servers, bases = [], {}
    for name in ("A", "B"):
        app = create_app(config)
        app.static_folder = str(statics[name])
        server = _serve(app)
        servers.append(server)
        bases[name] = f"http://localhost:{server.server_port}"

    def run(phase, matrics, admin):
        # Optional evidence: VOTER_PAGES_SHOTS=<dir> saves a full-page screenshot of every restyled view and
        # VOTER_PAGES_EVIDENCE=<file> the measurements (neither changes what is asserted).
        shots = os.environ.get("VOTER_PAGES_SHOTS")
        arg = json.dumps({"A": bases["A"], "B": bases["B"], "phase": phase, "matrics": matrics,
                          "adminToken": admin, "guards": GUARDS, "shots": shots})
        proc = subprocess.run(["node", str(SCRIPT), arg], capture_output=True, text=True, timeout=900)
        assert proc.returncode == 0, proc.stderr[-1500:] + proc.stdout[-500:]
        return json.loads(proc.stdout.strip().splitlines()[-1])

    results = []
    try:
        reset_dev_db()
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                matrics = _seed(cur, digest, "admin_only")
        admin = _admin_session()
        results.append(run("draft", matrics, admin))
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                force_open_election(cur)
        results.append(run("open", matrics, admin))
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                # The no-script vote was stored once: one row per position, the picks shown on the review.
                cur.execute("SELECT has_voted FROM voter WHERE matric_number = %s;", (matrics[1],))
                assert cur.fetchone() == (True,)
                cur.execute("SELECT count(*), count(DISTINCT position_id), (SELECT count(*) FROM position) FROM selection;")
                total, distinct, positions = cur.fetchone()
                assert total == distinct == positions == 4, (total, distinct, positions)
                cur.execute("SELECT 'choice_' || position_id || '=' || choice_id FROM selection;")
                stored = sorted(r[0] for r in cur.fetchall())
                force_close_election(cur)
        review = next(p for p in results[1]["pages"] if p["label"] == "review without JavaScript")
        assert sorted(review["stored"]) == stored
        results.append(run("closed", matrics, admin))

        reset_dev_db()
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                matrics = _seed(cur, digest, "voters")
                force_open_election(cur)
                cur.execute("""
                    INSERT INTO selection (election_id, position_id, choice_id)
                    SELECT p.election_id, p.id, (SELECT c.id FROM choice c WHERE c.position_id = p.id
                                                 ORDER BY c.display_order LIMIT 1)
                    FROM position p;
                """)
                cur.execute("UPDATE voter SET has_voted = true WHERE matric_number = %s;", (matrics[2],))
                force_close_election(cur)
        results.append(run("results", matrics, _admin_session()))
    finally:
        for server in servers:
            server.shutdown()

    if os.environ.get("VOTER_PAGES_EVIDENCE"):
        Path(os.environ["VOTER_PAGES_EVIDENCE"]).write_text(json.dumps(results), encoding="utf-8")
    seen = set()
    for res in results:
        assert res["csp"] == [] and res["errors"] == [], (res["phase"], res["csp"], res["errors"])
        for page in res["pages"]:
            label = page["label"]
            seen.add(label)
            want = RESTYLED.get(label)
            if label == "login refused":  # the state page outside voting, the login form with its error while open
                want = {"draft": "not_open", "closed": "closed"}.get(res["phase"])  # open, results: login form
            assert page["guards"] == ([want] if want else []), (res["phase"], label, page["path"], page["guards"])
            if want is None:
                # Must not change: identical pixels from master's stylesheet and the branch's.
                if "pixel" in page:
                    assert page["pixel"] == {"390": True, "1280": True}, (res["phase"], label, page["pixel"])
                continue
            if label in LAID_OUT:
                assert page["noHasSame"] and page["noHasElements"] > 10, (res["phase"], label)
                assert page["look"] == {"cardRadius": "24px", "headerImage": True, "bodyBg": "rgb(235, 234, 240)"}, \
                    (label, page["look"])
                assert len(page["views"]) == 15, label
                for key, v in page["views"].items():
                    where = (res["phase"], label, key)
                    assert v["scrollWidth"] == v["vw"], (where, v["scrollWidth"], v["vw"])
                    for finding in ("overflow", "clipped", "textOut", "overlap", "tap", "contrast"):
                        assert v[finding] == [], (where, finding, v[finding])
                    assert v["minContrast"] >= 4.5 or v["contrast"] == [], where
                    x = v["extras"]
                    if label == "closed, results ready":
                        # The full stop after the link stays on the link's last line, right after it.
                        fs = x["fullStop"]
                        assert fs["text"] == "." and fs["sameLine"] and -0.5 <= fs["gap"] <= 1, (where, fs)
                        assert -0.5 <= fs["fromText"] <= 1, (where, fs)  # right after "number", not after a box
                    if label == "review without JavaScript":
                        # Change controls are pills that keep their own width, never the row's.
                        assert len(x["change"]) == 4, (where, x)
                        for c in x["change"]:
                            assert c["radius"] == "999px" and c["edge"] == "2px", (where, c)
                            assert c["w"] < c["inner"] - 8, (where, c)
    assert set(RESTYLED) <= seen, set(RESTYLED) - seen
    # The stale review, vote and logout forms: their 400 page, untouched by the voter-pages rules.
    stale = {p["label"]: p for p in results[1]["pages"] if p["label"].startswith("stale ")}
    assert set(stale) == {"stale review form", "stale vote form", "stale logout form"}, set(stale)
    for label, p in stale.items():
        assert p["status"] == 400 and p["alert"] == "This page is out of date." and p["startAgain"] == 1, (label, p)
        assert p["guards"] == [] and p["ownRules"]["removed"] > 0 and p["ownRules"]["same"], (label, p)
    for res in results:
        pages = {p["label"]: p for p in res["pages"]}
        assert pages["admin login form"]["path"] == "/admin/login" and pages["admin login form"]["pixel"], res["phase"]
        assert pages["admin /admin/"]["path"] == "/admin/", res["phase"]  # a real admin session, not the login form
        assert pages["login refused"]["path"] == "/login", res["phase"]
    # Every admin GET page and both error pages were reached and compared in every state.
    for res in results:
        labels = {p["label"] for p in res["pages"]}
        assert {"login", "login refused", "error 404 (voter)", "admin login form", "admin /admin/", "admin /admin/ballot",
                "admin /admin/results", "admin /admin/no-such-page"} <= labels, res["phase"]
    assert any(p["label"] == "ballot" and p["pixel"] == {"390": True, "1280": True}
               for res in results for p in res["pages"])
