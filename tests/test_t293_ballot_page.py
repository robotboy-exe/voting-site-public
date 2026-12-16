"""T293 and T294: Ballot Management page order, the phone-shaped preview, and the dashboard labels.

Static checks on the rendered page and the stylesheet, plus a real-browser run (headless Chromium through
node + the preinstalled playwright) at 360x800 and 390x844 with 6 positions of 1, 3, 6, 2, 6 and 6 candidates.
The browser part skips only when node or playwright is missing (NOT VERIFIED). Headless Chromium emulating a
phone is not a real phone.
"""
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from tests.test_candidate_images import _admin_token, _reset_election, web  # noqa: F401
from tests.test_t275_plain_admin_language import jargon_hits, visible_text
from tests.test_t276_ballot_editor import editor_fields
from tests.test_t291_editor_layout import _app, _playwright_available

ROOT = Path(__file__).parent.parent
SCRIPT = Path(__file__).parent / "browser" / "t293_preview.js"
NAMES = ["Adaeze Okonkwo-Bamidele", "Bola Tinubu-Adewale", "Chidi Nwosu", "Dayo", "Emeka Eze", "Folasade Adeyemi-Johnson"]
# 1, 3, 6, 2, 6 and 6 candidates; positions 2 and 6 share a screen with the position above: four screens.
SIX = [
    ("President of the Students' Union Government", False, [(NAMES[0], "", "")]),
    ("Vice President", True, [(n, "", "") for n in NAMES[:3]]),
    ("General Secretary of the Union", False, [(n, "", "") for n in NAMES]),
    ("Financial Secretary", False, [(n, "", "") for n in NAMES[:2]]),
    ("Director of Welfare, Sports and Social Affairs", False, [(n, "", "") for n in NAMES]),
    ("Public Relations Officer", True, [(n, "", "") for n in NAMES]),
]


def _page(app, client, th, layout=SIX):
    assert client.post("/admin/ballot", data=editor_fields(app, th, layout)).status_code == 303
    return client.get("/admin/ballot").get_data(as_text=True)


# --- order -------------------------------------------------------------------------------------------------

def test_cards_follow_the_required_order_in_a_draft_ballot(web):
    app, client, static = web
    th = _admin_token(app, client)
    page = _page(app, client, th)
    marks = [
        page.index("<h2>The Ballot</h2>"),
        page.index('id="editor-card"'),
        page.index('id="screens-card"'),
        page.index('id="pictures-card"'),
        page.index('id="ballot-preview"'),
        page.index('<div class="card card-warning danger-zone">'),
    ]
    assert marks == sorted(marks) and len(set(marks)) == 6
    # the Screens card is still inside the one form that has the position cards, and the sticky bar closes it
    form = page.split('id="ballot-editor"')[1].split("</form>")[0]
    assert 'id="editor-positions"' in form and 'id="screens-card"' in form and 'class="save-bar editor-bottom"' in form
    assert form.index('id="editor-positions"') < form.index('id="screens-card"') < form.index('class="save-bar')
    # freeze is last and set apart
    assert page.index("<h2>Freeze Ballot</h2>") > marks[4]
    after_freeze = page.split("<h2>Freeze Ballot</h2>")[1]
    assert not re.search(r'<div class="card[ "]', after_freeze)          # no card follows the freeze card
    css = (ROOT / "app" / "static" / "app.css").read_text()
    assert re.search(r"\.console \.danger-zone \{[^}]*margin-top: 3rem[^}]*warning-red-tint", css, re.S)
    assert '<script src="/static/ballot-preview.js" defer></script>' in page


def test_locked_ballot_shows_overview_pictures_then_preview_and_no_editor_or_freeze(web):
    app, client, static = web
    th = _admin_token(app, client)
    _page(app, client, th, SIX[:2])
    from tests.test_t276_ballot_editor import _csrf
    client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, th), "confirm_freeze": "yes"})
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert 'id="editor-card"' not in page and "Freeze Ballot Now" not in page and 'id="screens-card"' not in page
    marks = [page.index("<h2>The Ballot</h2>"), page.index('id="pictures-card"'), page.index('id="ballot-preview"')]
    assert marks == sorted(marks)
    assert "Press Save Ballot to update this preview." not in page


def test_success_message_sits_at_the_top_of_the_preview_and_the_redirect_has_the_anchor(web):
    app, client, static = web
    th = _admin_token(app, client)
    res = client.post("/admin/ballot", data=editor_fields(app, th, SIX))
    assert res.status_code == 303 and res.headers["Location"] == "/admin/ballot?saved=1#ballot-preview"
    page = client.get("/admin/ballot?saved=1").get_data(as_text=True)
    card = page.split('id="ballot-preview"')[1].split("</h2>")[1]
    assert card.lstrip().startswith('<div class="alert alert-success"')
    assert "Ballot saved. It now has 6 positions, 24 candidates and 4 voter screens." in card
    assert page.count('class="alert alert-success"') == 1                   # shown once, in the preview
    assert 'class="alert alert-success"' not in page.split('id="ballot-preview"')[0]
    plain = client.get("/admin/ballot").get_data(as_text=True)
    assert 'class="alert alert-success"' not in plain


# --- summary and dropdown removal ----------------------------------------------------------------------------

def test_screens_card_has_no_summary_text_and_the_dropdown_list_is_gone(web):
    app, client, static = web
    th = _admin_token(app, client)
    page = _page(app, client, th)
    screens = page.split('id="screens-card"')[1].split("</section>")[0]
    assert "screens-summary" not in page and "Screen 1:" not in screens
    assert "Voter Screen Preview" not in page and "screen-index" not in page and "screen-preview" not in page
    assert 'href="#voter-screen-' not in page
    js = (ROOT / "app" / "static" / "ballot-editor.js").read_text()
    model = (ROOT / "app" / "static" / "ballot-screens-model.js").read_text()
    assert "summary" not in js.lower() and "summary" not in model.lower()
    css = (ROOT / "app" / "static" / "app.css").read_text()
    for gone in ("screens-summary", ".screen-index", ".screen-preview", ".screen-strip"):
        assert gone not in css, gone


# --- the preview frame ------------------------------------------------------------------------------------------

def test_preview_markup_heading_text_and_controls(web):
    app, client, static = web
    th = _admin_token(app, client)
    page = _page(app, client, th)
    assert "<h2>Preview of the saved ballot</h2>" in page and "Positions and Candidates" not in page
    card = page.split('id="ballot-preview"')[1]
    assert "Press Save Ballot to update this preview." in card
    assert "This is how voters will see the saved ballot, one screen at a time. Use Previous and Next, or swipe sideways, to move between screens." in card
    assert 'data-total="4"' in card and card.count('class="screen-slide"') == 4
    assert 'data-preview-step="-1"' in card and 'data-preview-step="1"' in card and 'aria-label="Previous screen"' in card
    assert card.count('<span class="phone-dot') == 4 and 'class="phone-dot is-on"' in card
    assert '<div class="phone-band">Student Election 2026</div>' in card
    assert card.count('<li class="chip">') == 24
    assert not jargon_hits(visible_text(page))


def test_every_new_preview_rule_is_scoped_to_the_admin_console():
    css = (ROOT / "app" / "static" / "app.css").read_text()
    block = css.split("preview of the saved ballot as a voter's phone (T293")[1].split("/* ---")[0]
    block = re.sub(r"/\*.*?\*/", "", block.split("*/", 1)[1], flags=re.S)
    selectors = [sel.strip() for group in re.findall(r"([^{}]+)\{", block) for sel in group.split(",") if sel.strip()]
    assert selectors and all(sel.startswith(".console ") for sel in selectors), selectors
    # nothing the voter pages use is redefined without the admin-only prefix
    for name in (".phone-", ".screen-slide", ".screen-cue", ".position-row", ".chip"):
        for line in re.findall(rf"(?m)^([^\n{{}}]*{re.escape(name)}[^\n{{}}]*)\{{", css):
            assert line.strip().startswith(".console ") or line.strip().startswith("@"), (name, line)


def test_preview_script_is_self_hosted_and_builds_no_html():
    js = (ROOT / "app" / "static" / "ballot-preview.js").read_text()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "http://", "https://", "location.reload"):
        assert banned not in js, banned


# --- T294: dashboard labels ---------------------------------------------------------------------------------------

def test_dashboard_and_lifecycle_use_ballot_status_and_current_time(web):
    app, client, static = web
    _admin_token(app, client)
    for path in ("/admin/", "/admin/election"):
        html = client.get(path).get_data(as_text=True)
        labels = re.findall(r'<th scope="row">([^<]*)</th>', html)
        assert "Ballot Status:" in labels and "Current Time:" in labels, (path, labels)
        assert "Ballot:" not in labels and "Server Time:" not in labels, (path, labels)
        assert "Server Time" not in html
        value = re.search(r'<th scope="row">Current Time:</th>\s*<td>([^<]*)</td>', html).group(1)
        assert re.fullmatch(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}", value), value
        status = re.search(r'<th scope="row">Ballot Status:</th>\s*<td>(.*?)</td>', html, re.S).group(1)
        assert "Not frozen" in status
        assert not jargon_hits(visible_text(html))
    for path in ("/admin/results", "/admin/roster", "/admin/settings", "/admin/actions"):
        assert "Server Time" not in client.get(path).get_data(as_text=True), path


# --- real browser -------------------------------------------------------------------------------------------------------

@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_phone_frame_order_and_stepper_at_360_and_390(tmp_path):
    import os
    import shutil
    _reset_election()
    app, client, raw = _app(tmp_path)
    from app.security import hash_token
    th = hash_token(raw)
    assert client.post("/admin/ballot", data=editor_fields(app, th, SIX)).status_code == 303
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(["node", str(SCRIPT), f"http://localhost:{server.server_port}", raw],
                             capture_output=True, text=True, timeout=240)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-1500:] + run.stdout[-500:]
    views = json.loads(run.stdout.strip().splitlines()[-1])
    assert [(v["width"], v["height"]) for v in views] == [(360, 800), (390, 844)]
    for v in views:
        at = f'{v["width"]}px'
        assert v["errors"] == [], (at, v["errors"])
        o = v["order"]
        assert o["overviewHeading"] == "The Ballot"
        assert o["overview"] < o["editor"] < o["screens"] < o["pictures"] < o["preview"] < o["freeze"], (at, o)
        assert o["freezeIsLastCard"] is True and o["screensInsideForm"] is True and o["saveBarInForm"] is True, (at, o)
        assert v["noOldList"] is True and v["noSummary"] is True, (at, v["noOldList"], v["noSummary"])
        assert v["pageOverflows"] is False, (at, "page wider than the window")
        f = v["frame"]
        assert f["w"] <= 320.5 and f["left"] >= 0 and f["right"] <= v["width"] and f["centred"] is True, (at, f)
        assert 1.6 <= f["h"] / f["w"] <= 1.85, (at, f)                              # portrait, about 9:16
        assert f["h"] <= 0.75 * v["height"] + 1, (at, f)
        assert v["band"]["text"] == "Student Election 2026" and v["band"]["bg"] == "rgb(136, 8, 143)", (at, v["band"])
        assert v["total"] == 4 and len(v["screens"]) == 4
        for k, s in enumerate(v["screens"]):
            assert s["count"] == f"Screen {k + 1} of 4" and s["at"] == k, (at, s)
            assert s["dotsOn"] == [i == k for i in range(4)], (at, s)
            assert s["prevDisabled"] is (k == 0) and s["nextDisabled"] is (k == 3), (at, s)
            for b in (s["prev"], s["next"]):
                assert b["h"] >= 43.5 and b["w"] >= 43.5 and b["inView"] is True, (at, b)
            assert s["slideInsideFrame"] is True and s["scrollsInside"] is True and s["chipsClipped"] == 0, (at, k, s)
            assert s["pageOverflows"] is False, (at, k)
        assert [len(s["titles"]) for s in v["screens"]] == [2, 1, 1, 2]
        assert [s["chipCount"] for s in v["screens"]] == [4, 6, 2, 12]               # 1+3, 6, 2, 6+6 candidates
        assert v["screens"][3]["overflows"] is True, at                                # the long screen scrolls inside the frame
        assert v["backOne"] == "Screen 3 of 4", at
        assert v["afterSwipe"]["count"] == "Screen 3 of 4" and v["afterSwipe"]["dotsOn"] == [False, False, True, False], at
