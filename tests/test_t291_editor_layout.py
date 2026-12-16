"""T291: compact phone layout for the positions editor.

Static checks on the rendered page (what is merged, what stays reachable) plus a real-browser run
(headless Chromium through node + the preinstalled playwright) at 360x800 and 390x844 with 1, 3 and 6
candidates. The browser part skips only when node or playwright is missing (NOT VERIFIED). Headless
Chromium emulating a phone is not a real phone.
"""
import json
import os
import re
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
from tests.test_candidate_images import ADMIN_URL, VOTER_URL, _reset_election  # noqa: F401
from tests.test_t275_plain_admin_language import jargon_hits, visible_text
from tests.test_t276_ballot_editor import editor_fields

ROOT = Path(__file__).parent.parent
SCRIPT = Path(__file__).parent / "browser" / "t291_layout.js"
NAMES = ["Adaeze Okonkwo-Bamidele", "Bola Tinubu-Adewale", "Chidi Nwosu", "Dayo", "Emeka Eze", "Folasade Adeyemi-Johnson"]

# 1, 3 and 6 candidates, plus a second six; position 2 shares a screen with position 1.
LAYOUT = [
    ("President of the Students' Union Government", False, [(NAMES[0], "", "")]),
    ("Vice President", True, [(n, "", "") for n in NAMES[:3]]),
    ("General Secretary of the Union", False, [(n, "", "") for n in NAMES]),
    ("Director of Welfare, Sports and Social Affairs", False, [(n, "", "") for n in NAMES]),
]


def _app(tmp_path):
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    for f in (ROOT / "app" / "static").iterdir():
        if f.is_file():
            shutil.copy(f, static / f.name)
    secret = pyotp.random_base32()
    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901", database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", admin_password_hash=generate_password_hash("x", method="scrypt"),
        admin_totp_secret=secret, max_pool_conn=2, min_pool_conn=1))
    app.static_folder = str(static)
    raw = "layout-admin-" + os.urandom(8).hex()
    th = hash_token(raw)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute("SELECT admin_start_session(%s)", (th,))
        conn.execute("SELECT admin_step_up(%s)", (th,))
    client = app.test_client()
    client.set_cookie("a_session", raw, path="/admin")
    assert client.post("/admin/ballot", data=editor_fields(app, th, LAYOUT)).status_code == 303
    return app, client, raw


def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


# --- static: what the card holds ----------------------------------------------------------------------

@pytest.fixture
def page(tmp_path):
    _reset_election()
    app, client, raw = _app(tmp_path)
    return client.get("/admin/ballot").get_data(as_text=True)


def _cards(html):
    return html.split('<fieldset class="editor-position"')[1:5]


def test_card_header_has_a_read_only_screen_badge_and_a_menu_with_only_remove(page):
    cards = _cards(page)
    assert len(cards) == 4
    for n, card in zip((1, 1, 2, 3), cards):               # position 2 is joined to position 1
        head = card.split('<label class="field-label">')[0]
        assert f'class="screen-label">Screen {n}<' in head and "<input" not in head      # a badge, not a control
        assert 'aria-label="More actions for this position"' in head
        menu = head.split('role="menu"')[1]
        assert re.findall(r'data-act="([a-z-]+)"', menu) == ["remove-pos-ask", "remove-pos", "menu-cancel"]
        # removing a position asks first, and the confirm button is the red one
        assert re.search(r'btn btn-danger btn-sm" data-act="remove-pos"', menu)
        assert 'Remove this position and all its candidates?' in menu
        # T292: no screen control of any kind on the card; its link is a hidden box the server reads
        for gone in ("pos-up", "pos-down", "to-previous", "to-next", "screen-up", "screen-down", "switch-row"):
            assert gone not in card.split('<div class="editor-candidates">')[0], gone


def test_screens_card_is_the_one_control_for_order_and_screens(page):
    text = visible_text(page)
    for old in ("Move screen up", "Move screen down", "Move up on this screen", "Move down on this screen",
                "Move to previous screen", "Move to next screen", "Move whole screen", "Show on the same screen"):
        assert old not in text, old
    assert 'id="screens-card"' in page and 'id="screens-list"' in page
    # T293: after the position cards, still inside the one form (it sets the hidden join fields)
    assert page.index('id="editor-positions"') < page.index('id="screens-card"') < page.index('id="editor-totp"')
    form = page.split('id="ballot-editor"')[1].split("</form>")[0]
    assert 'id="screens-card"' in form and 'id="screens-list"' in form
    assert "screens-summary" not in page and "screens-summary" not in (ROOT / "app/static/ballot-editor.js").read_text()
    assert "<h3 id=\"screens-heading\">Screens</h3>" in page
    # the saved link is a hidden checkbox with the old field name, disabled on the first card
    boxes = re.findall(r'<input type="checkbox" name="pos_join"[^>]*>', page)
    assert len(boxes) == 5 and all(" hidden>" in b for b in boxes)                         # four cards plus the template
    assert "disabled" in boxes[0] and "checked" in boxes[1] and "checked" not in boxes[2]
    # exactly one Add candidate per position
    for card in _cards(page)[:4]:
        assert card.split('<div class="editor-candidates">')[1].count('data-act="add-cand"') == 1


def test_candidate_row_is_tile_name_and_menu_only(page):
    row = page.split('<div class="editor-candidate">')[1].split('<p class="editor-note"')[0]
    assert row.count("<button") == 7                    # the menu toggle plus its six items, nothing else
    for label in ("Move up", "Move down", "Use a picture already on the server", "Replace picture", "Remove picture", "Remove candidate"):
        assert f">{label}</button>" in row, label
    assert 'aria-label="More actions for this candidate"' in row
    assert 'class="editor-pick editor-tile"' in row and 'type="file"' in row and 'name="cand_label"' in row
    # field names and ids the other tests and the server rely on are unchanged
    for name in ("cand_label", "cand_image_path", "cand_image_sha256", "pos_title", "pos_join", "pos_count", "totp", "csrf_token"):
        assert f'name="{name}"' in page, name
    for ident in ("ballot-editor", "editor-positions", "editor-totp", "editor-card", "pictures-card", "tpl-position", "tpl-candidate"):
        assert f'id="{ident}"' in page, ident


def test_save_ballot_and_code_field_share_the_bottom_bar_and_still_post_the_same_form(page):
    bar = page.split('<div class="save-bar editor-bottom">')[1].split("</form>")[0]
    assert 'id="editor-totp"' in bar and 'name="totp"' in bar and 'type="submit" class="btn btn-primary">Save Ballot<' in bar
    # The ballot text box's own button also reads "Save Ballot" (wording item 62); the editor has exactly one.
    assert bar.count('class="btn btn-primary">Save Ballot<') == 1
    assert page.count('class="btn btn-primary">Save Ballot<') == 2
    text_form = page.split('name="ballot_json"')[1].split("</form>")[0]
    assert text_form.count('class="btn btn-primary">Save Ballot<') == 1


def test_the_page_stays_plain_language(page):
    assert not jargon_hits(visible_text(page))


def test_stylesheet_and_script_follow_the_button_rules():
    css = (ROOT / "app" / "static" / "app.css").read_text()
    js = (ROOT / "app" / "static" / "ballot-editor.js").read_text()
    icon = re.search(r"\.console \.icon-btn \{(.*?)\}", css, re.S).group(1)
    assert "width: 44px" in icon and "height: 44px" in icon
    assert re.search(r"\.console \.menu-item \{[^}]*min-height: 44px", css, re.S)
    assert re.search(r"\.console \.btn-add \{[^}]*min-height: 44px", css, re.S)
    assert re.search(r"\.console \.menu-item\.menu-danger \{[^}]*warning-red", css, re.S)
    assert "position: sticky" in css.split("T291")[1] and "env(safe-area-inset-bottom" in css
    # the swipe strip from T289 is gone
    assert "position-strip" not in css and "position-bar" not in css and "strip-next" not in js
    assert "switch-row" not in css and "moveToScreen" not in js and "model.step(" in js and "model.toggleJoin(" in js
    assert re.search(r"\.console \.link-toggle \{[^}]*min-height: 44px", css, re.S)
    assert "scroll-snap-type: x mandatory" not in css.split("T291")[1]
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "http://", "https://", "location.reload"):
        assert banned not in js, banned


# --- real browser ---------------------------------------------------------------------------------------

@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_no_sideways_overflow_nothing_clipped_and_targets_are_big_enough_at_360_and_390(tmp_path):
    _reset_election()
    app, client, raw = _app(tmp_path)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(["node", str(SCRIPT), f"http://localhost:{server.server_port}", raw],
                             capture_output=True, text=True, timeout=180)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-1500:] + run.stdout[-500:]
    views = json.loads(run.stdout.strip().splitlines()[-1])
    assert [(v["width"], v["height"]) for v in views] == [(360, 800), (390, 844)]
    for v in views:
        at = f'{v["width"]}px'
        assert v["candidateCounts"] == [1, 3, 6, 6], at
        assert v["pageOverflows"] is False, at
        assert v["offscreen"] == [], (at, v["offscreen"])
        assert v["clipped"] == [], (at, v["clipped"])
        assert v["small"] == [], (at, v["small"])
        assert v["tileSize"] == [48, 48], at
        assert v["iconButtons"] >= 4 + 16 + 8 and v["iconButtonsWithoutName"] == 0, at
        assert 0 < v["tallestCardScreens"] <= 1.5, (at, v["tallestCardScreens"])
        sc = v["screens"]
        assert sc["rows"] == 4 and sc["rowsHeight"] >= 43.5 and sc["rowButtonsNamed"] is True, at
        assert sc["links"] == ["Split from", "Join with", "Join with"], (at, sc["links"])
        assert sc["boxes"] == [{"label": "Screen 1", "rows": 2}, {"label": "Screen 2", "rows": 1}, {"label": "Screen 3", "rows": 1}], at
        assert sc["cardHeightScreens"] <= 1.5, at
        assert v["barAtBottomEdge"] is True and v["barHoldsCodeAndSave"] is True, at
        assert v["barOverlaps"] == [], (at, v["barOverlaps"])
        assert len(v["menus"]) == 3
        for m in v["menus"]:
            assert m["inView"] is True and m["items"] >= 1 and m["minItem"] >= 43.5 and m["clipped"] == 0, (at, m)
