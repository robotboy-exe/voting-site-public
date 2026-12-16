"""T295: the authenticator-code redirect no longer drops the form on the lifecycle, settings, roster and ballot-freeze actions.

Evidence these tests encode (read before the fix, same cause as T286): login starts no fresh-code period, each
action needs one (`internal_admin_check` answers `step_up_required` once `step_up_minutes` have passed), and the
routes answered that with `redirect("/admin/step-up?next=<page>")`. The next page is a plain GET, so the posted
values (opening time, voting window, a typed reason, the settings, a chosen file) were thrown away, nothing was
written, and the page showed the old stored values with no message. The tests assert the repaired behaviour: the
refused action shows the same page again with what was typed, says "Enter your authenticator code to <do this>",
and a code typed beside the button finishes the job in one press, with the saved value read back.
"""
import io
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from tests.helpers import force_open_election
from tests.test_candidate_images import ADMIN_URL, OWNER_URL, _admin_token, _reset_election, web  # noqa: F401
from pathlib import Path

from tests.test_t286_save_paths import stale, with_totp
from tests.test_t291_editor_layout import _playwright_available


def csrf(app, th, area):
    with app.app_context():
        return app.csrf_manager.generate_token(f"admin_{area}_{th.hex()}")


def one(sql, args=()):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute(sql, args).fetchone()[0]


def election_state():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute("SELECT status, roster_frozen, ballot_frozen, window_minutes, session_minutes, "
                            "step_up_minutes, closes_at FROM election").fetchone()


def alerts(page):
    """The text of every alert box on the page (shown in failure messages)."""
    return [re.sub(r"\s+", " ", a).strip() for a in re.findall(r'role="alert">(.*?)</(?:div|p)>', page, re.S)]


def form_of(page, action):
    """The text of the <form> that posts to `action`."""
    return page.split(f'action="{action}"')[1].split("</form>")[0]


def asks_for_code(page, action, what):
    """The page says what to do, and the code box beside that action's button is the one that has focus."""
    assert f"Enter your authenticator code to {what}" in page
    form = form_of(page, action)
    assert 'name="totp"' in form and "autofocus" in form
    for other in re.findall(r'action="(/admin/[a-z/-]+)"', page):
        if other != action and other not in ("/admin/logout",):
            assert "autofocus" not in form_of(page, other), other


def checkbox_unticked(page, action, name):
    box = re.search(rf'<input type="checkbox" name="{name}"[^>]*>', form_of(page, action)).group(0)
    assert "checked" not in box


# --- lifecycle: schedule -------------------------------------------------------------------------------------------

_FUTURE_DT = (datetime.now(ZoneInfo("Africa/Lagos")).replace(hour=9, minute=30, second=0, microsecond=0)
              + timedelta(days=7))
_FUTURE_ISO = _FUTURE_DT.strftime("%Y-%m-%dT%H:%M")
_FUTURE_DB = _FUTURE_DT.strftime("%Y-%m-%d %H:%M")
SCHEDULE = {"scheduled_opens_at": _FUTURE_ISO, "window_minutes": "120"}


def test_schedule_with_a_lapsed_code_keeps_the_typed_time_and_window_and_asks_for_the_code(web):
    app, client, static = web
    th = _admin_token(app, client)
    stale(th)
    before = election_state()
    res = client.post("/admin/election/schedule", data={"csrf_token": csrf(app, th, "election"), **SCHEDULE})
    page = res.get_data(as_text=True)
    assert res.status_code == 200                                  # not a redirect to another page
    asks_for_code(page, "/admin/election/schedule", "save the schedule")
    assert f'value="{_FUTURE_ISO}"' in page and 'name="window_minutes" value="120"' in page
    assert election_state() == before                              # nothing was written


def test_schedule_with_the_code_beside_the_button_saves_and_reads_the_window_back(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/election/schedule", data={"csrf_token": csrf(app, th, "election"), "totp": totp.now(), **SCHEDULE})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    assert "Schedule saved." in page and "Voting will last 120 minutes" in page
    assert "The closing time is set then." in page
    assert election_state()[3] == 120                              # the database holds it
    assert one("SELECT to_char(scheduled_opens_at AT TIME ZONE 'Africa/Lagos', 'YYYY-MM-DD HH24:MI') FROM election") == _FUTURE_DB
    assert 'name="window_minutes" value="120"' in page             # the form shows the stored value


def test_schedule_with_a_wrong_code_keeps_the_values_says_so_and_saves_nothing(web):
    app, client, static = web
    with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    before = election_state()
    res = client.post("/admin/election/schedule", data={"csrf_token": csrf(app, th, "election"), "totp": "000000", **SCHEDULE})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "That code did not work." in page
    assert 'name="window_minutes" value="120"' in page and f'value="{_FUTURE_ISO}"' in page
    assert election_state() == before


# --- lifecycle: open -----------------------------------------------------------------------------------------------

def _ready_to_open(app, client):
    """Roster and ballot frozen with a fresh code, opening time in the past; then the code lapses."""
    th = _admin_token(app, client)
    assert client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "confirm_freeze": "yes"}).status_code == 200
    assert client.post("/admin/ballot/freeze", data={"csrf_token": csrf(app, th, "ballot"), "confirm_freeze": "yes"}).status_code == 303
    one("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute' RETURNING 1")
    stale(th)
    return th


def test_open_with_a_lapsed_code_asks_on_the_same_page_and_the_box_must_be_ticked_again(web):
    app, client, static = web
    th = _ready_to_open(app, client)
    res = client.post("/admin/election/open", data={"csrf_token": csrf(app, th, "election"), "confirm_open": "yes"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/election/open", "open the election")
    checkbox_unticked(page, "/admin/election/open", "confirm_open")     # an irreversible step is confirmed again
    assert election_state()[0] == "draft"


def test_open_with_the_code_beside_the_button_opens_and_says_when(web):
    app, client, static = web
    totp = with_totp(app)
    th = _ready_to_open(app, client)
    res = client.post("/admin/election/open", data={"csrf_token": csrf(app, th, "election"), "confirm_open": "yes", "totp": totp.now()})
    assert res.status_code == 200 and "Election opened " in res.get_data(as_text=True)
    assert election_state()[0] == "open"


def test_open_still_needs_the_confirmation_box_even_with_a_valid_code(web):
    app, client, static = web
    totp = with_totp(app)
    th = _ready_to_open(app, client)
    res = client.post("/admin/election/open", data={"csrf_token": csrf(app, th, "election"), "totp": totp.now()})
    assert res.status_code == 400 and "Tick the box to open the election." in res.get_data(as_text=True)
    assert election_state()[0] == "draft"


# --- lifecycle: extend and close (open election) ----------------------------------------------------------------------

def _open_election(app, client):
    th = _admin_token(app, client)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        force_open_election(cur, 480)
    stale(th)
    return th


def _open_past_closing(app, client):
    """A full one-minute test window opened 30 minutes ago, so emergency close is due."""
    th = _admin_token(app, client)
    assert client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "confirm_freeze": "yes"}).status_code == 200
    assert client.post("/admin/ballot/freeze", data={"csrf_token": csrf(app, th, "ballot"), "confirm_freeze": "yes"}).status_code == 303
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        force_open_election(cur, 1, opened_minutes_ago=30)
    stale(th)
    return th


def _later_local(hours):
    return one("SELECT to_char((closes_at + make_interval(hours => %s)) AT TIME ZONE 'Africa/Lagos', 'YYYY-MM-DD HH24:MI:SS') FROM election", (hours,))


def test_extend_with_a_lapsed_code_keeps_the_new_time_and_the_reason(web):
    app, client, static = web
    th = _open_election(app, client)
    later = _later_local(2)
    before = election_state()
    res = client.post("/admin/election/extend", data={"csrf_token": csrf(app, th, "election"), "new_closes_at": later,
                                                      "reason": "Network outage on campus"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/election/extend", "extend the closing time")
    assert f'name="new_closes_at" value="{later}"' in page and 'value="Network outage on campus"' in page
    assert election_state() == before


def test_extend_with_the_code_beside_the_button_extends_and_reads_the_window_back(web):
    app, client, static = web
    totp = with_totp(app)
    th = _open_election(app, client)
    later = _later_local(2)
    res = client.post("/admin/election/extend", data={"csrf_token": csrf(app, th, "election"), "new_closes_at": later,
                                                      "reason": "Network outage", "totp": totp.now()})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "Extended. Closing time is now " in page and ". Voting lasts 600 minutes." in page
    assert election_state()[3] == 600


def test_close_with_a_lapsed_code_keeps_the_reason_and_closes_nothing(web):
    app, client, static = web
    th = _open_past_closing(app, client)
    res = client.post("/admin/election/close", data={"csrf_token": csrf(app, th, "election"), "reason": "The automatic close did not run"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/election/close", "close the election")
    assert 'value="The automatic close did not run"' in page
    assert election_state()[0] == "open"


def test_close_with_the_code_beside_the_button_closes_it(web):
    app, client, static = web
    totp = with_totp(app)
    th = _open_past_closing(app, client)
    res = client.post("/admin/election/close", data={"csrf_token": csrf(app, th, "election"), "reason": "Emergency", "totp": totp.now()})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "Election closed at" in page, alerts(page)
    assert election_state()[0] == "closed"


# --- settings ----------------------------------------------------------------------------------------------------------

SETTINGS = {"session_minutes": "25", "admin_idle_minutes": "40", "step_up_minutes": "7", "dispute_window_days": "20",
            "results_audience": "admin_only"}


def test_settings_with_a_lapsed_code_keep_every_typed_value_and_save_nothing(web):
    app, client, static = web
    th = _admin_token(app, client)
    stale(th)
    before = election_state()
    res = client.post("/admin/settings", data={"csrf_token": csrf(app, th, "settings"), **SETTINGS})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/settings", "save the settings")
    for field, value in (("session_minutes", "25"), ("admin_idle_minutes", "40"), ("step_up_minutes", "7"), ("dispute_window_days", "20")):
        assert f'name="{field}" value="{value}"' in page, field
    assert re.search(r'<option value="admin_only"\s+selected', page)
    assert election_state() == before


def test_settings_with_the_code_beside_the_button_save_and_read_the_values_back(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/settings", data={"csrf_token": csrf(app, th, "settings"), "totp": totp.now(), **SETTINGS})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "Settings saved." in page
    assert "Time per voter is now 25 minutes." in page
    state = election_state()
    assert state[4] == 25 and state[5] == 7
    assert 'name="session_minutes" value="25"' in page


def test_settings_with_a_wrong_code_keep_the_values_and_save_nothing(web):
    app, client, static = web
    with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    before = election_state()
    res = client.post("/admin/settings", data={"csrf_token": csrf(app, th, "settings"), "totp": "000000", **SETTINGS})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "That code did not work." in page and 'name="session_minutes" value="25"' in page
    assert election_state() == before


# --- roster ------------------------------------------------------------------------------------------------------------

CSV = b"matric_number,name\nRUN/2026/9001,Test One\nRUN/2026/9002,Test Two\n"


def _import(client, app, th, **extra):
    data = {"csrf_token": csrf(app, th, "roster"), "action": "import", "roster_file": (io.BytesIO(CSV), "roster.csv"), **extra}
    return client.post("/admin/roster", data=data, content_type="multipart/form-data")


def test_import_with_a_lapsed_code_says_to_choose_the_file_again_and_imports_nothing(web):
    app, client, static = web
    th = _admin_token(app, client)
    stale(th)
    voters = one("SELECT count(*) FROM voter")
    res = _import(client, app, th)
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/roster", "import the roster")
    assert "choose it again" in page.lower()                    # a file cannot be kept by the page
    assert one("SELECT count(*) FROM voter") == voters


def test_import_with_the_code_beside_the_button_imports_and_reads_the_count_back(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    voters = one("SELECT count(*) FROM voter")
    res = _import(client, app, th, totp=totp.now())
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "Imported 2 voters. The roster now has" in page
    assert one("SELECT count(*) FROM voter") == voters + 2


def test_freeze_roster_with_a_lapsed_code_asks_and_the_box_must_be_ticked_again(web):
    app, client, static = web
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "confirm_freeze": "yes"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/roster/freeze", "freeze the roster")
    checkbox_unticked(page, "/admin/roster/freeze", "confirm_freeze")
    assert election_state()[1] is False


def test_freeze_roster_with_the_code_beside_the_button_freezes_it(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "confirm_freeze": "yes", "totp": totp.now()})
    assert res.status_code == 200 and "Roster frozen." in res.get_data(as_text=True)
    assert election_state()[1] is True


def test_freeze_roster_still_needs_the_box_with_a_valid_code(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "totp": totp.now()})
    assert res.status_code == 400 and "Tick the box to freeze the roster." in res.get_data(as_text=True)
    assert election_state()[1] is False


ADD = {"matric_number": "RUN/2026/9100", "name": "Late Voter", "authorization_reference": "Senate letter A12", "confirm_add": "yes"}


def _frozen_roster(app, client):
    th = _admin_token(app, client)
    assert client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "confirm_freeze": "yes"}).status_code == 200
    stale(th)
    return th


def test_add_voter_with_a_lapsed_code_keeps_what_was_typed(web):
    app, client, static = web
    th = _frozen_roster(app, client)
    voters = one("SELECT count(*) FROM voter")
    res = client.post("/admin/roster/add-voter", data={"csrf_token": csrf(app, th, "roster"), **ADD})
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    asks_for_code(page, "/admin/roster/add-voter", "add the voter")
    for value in ("RUN/2026/9100", "Late Voter", "Senate letter A12"):
        assert f'value="{value}"' in page
    checkbox_unticked(page, "/admin/roster/add-voter", "confirm_add")
    assert one("SELECT count(*) FROM voter") == voters


def test_add_voter_with_the_code_beside_the_button_adds_the_voter(web):
    app, client, static = web
    totp = with_totp(app)
    th = _frozen_roster(app, client)
    voters = one("SELECT count(*) FROM voter")
    res = client.post("/admin/roster/add-voter", data={"csrf_token": csrf(app, th, "roster"), "totp": totp.now(), **ADD})
    assert res.status_code == 200 and "The roster now has" in res.get_data(as_text=True)
    assert one("SELECT count(*) FROM voter") == voters + 1


# --- ballot freeze -----------------------------------------------------------------------------------------------------

def test_freeze_ballot_with_a_lapsed_code_asks_on_the_ballot_page_and_the_box_must_be_ticked_again(web):
    app, client, static = web
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/ballot/freeze", data={"csrf_token": csrf(app, th, "ballot"), "confirm_freeze": "yes"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200                                      # not a redirect
    asks_for_code(page, "/admin/ballot/freeze", "freeze the ballot")
    checkbox_unticked(page, "/admin/ballot/freeze", "confirm_freeze")
    assert election_state()[2] is False
    # the editor's own code box is not the one that takes focus
    assert "autofocus" not in form_of(page, "/admin/ballot").split('<button type="submit"')[0]


def test_freeze_ballot_with_the_code_beside_the_button_freezes_it(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/ballot/freeze", data={"csrf_token": csrf(app, th, "ballot"), "confirm_freeze": "yes", "totp": totp.now()})
    assert res.status_code == 303 and res.headers["Location"] == "/admin/ballot"
    assert election_state()[2] is True


def test_freeze_ballot_with_a_wrong_code_says_so_and_freezes_nothing(web):
    app, client, static = web
    with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/ballot/freeze", data={"csrf_token": csrf(app, th, "ballot"), "confirm_freeze": "yes", "totp": "000000"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "That code did not work." in page
    assert election_state()[2] is False


# --- the code box is on every one of these forms, and the old redirect is gone from them ------------------------------

def test_every_action_form_has_a_code_box_beside_its_button(web):
    app, client, static = web
    th = _admin_token(app, client)
    pages = {
        "/admin/election": ["/admin/election/schedule", "/admin/election/open"],
        "/admin/settings": ["/admin/settings"],
        "/admin/roster": ["/admin/roster", "/admin/roster/freeze"],
        "/admin/ballot": ["/admin/ballot/freeze"],
    }
    for path, actions in pages.items():
        page = client.get(path).get_data(as_text=True)
        for action in actions:
            form = form_of(page, action)
            assert 'name="totp"' in form and "Authenticator code" in form, (path, action)
            assert "autofocus" not in form, (path, action)               # only a refused action takes focus
    assert client.post("/admin/roster/freeze", data={"csrf_token": csrf(app, th, "roster"), "confirm_freeze": "yes"}).status_code == 200
    assert 'name="totp"' in form_of(client.get("/admin/roster").get_data(as_text=True), "/admin/roster/add-voter")   # shown once frozen
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        force_open_election(cur, 480)                                                  # open-state forms
    page = client.get("/admin/election").get_data(as_text=True)
    for action in ("/admin/election/extend", "/admin/election/close"):
        assert 'name="totp"' in form_of(page, action), action


# --- real browser: the whole round trip on a phone-sized window ------------------------------------------------------------

@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_a_refused_save_keeps_the_typed_values_focuses_the_code_box_and_the_same_button_finishes_it(tmp_path):
    """Headless Chromium emulating a phone at 360 and 390 px (not a real phone)."""
    import json
    import os
    import subprocess
    import threading
    from werkzeug.serving import make_server
    from app.security import hash_token
    from tests.test_t291_editor_layout import _app

    _reset_election()
    app, client, raw = _app(tmp_path)
    secret_totp = with_totp(app)                       # the app now checks codes against this secret
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    results = []
    try:
        for width, height in ((360, 800), (390, 844)):
            for flow in ("schedule", "settings"):
                token = "t295-admin-" + os.urandom(8).hex()   # a fresh login: no fresh-code period yet
                with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
                    conn.execute("SELECT admin_start_session(%s)", (hash_token(token),))
                run = subprocess.run(["node", str(Path(__file__).parent / "browser" / "t295_codebox.js"),
                                      f"http://localhost:{server.server_port}", secret_totp.now(), token, str(width), str(height), flow, _FUTURE_ISO],
                                     capture_output=True, text=True, timeout=120)
                assert run.returncode == 0, run.stderr[-1500:] + run.stdout[-500:]
                results += json.loads(run.stdout.strip().splitlines()[-1])
    finally:
        server.shutdown()
    assert [(r["width"], r["flow"]) for r in results] == [(360, "schedule"), (360, "settings"), (390, "schedule"), (390, "settings")]
    for r in results:
        at = f'{r["width"]}px {r["flow"]}'
        assert r["note"].startswith("Enter your authenticator code to save the "), (at, r["note"])
        assert r["focusedId"] == f'{r["flow"]}-totp', at                              # the box beside the button has focus
        assert r["kept"] == ([_FUTURE_ISO, "120"] if r["flow"] == "schedule" else ["25", "40"]), (at, r["kept"])
        assert r["pageOverflows"] is False, at
        assert r["box"]["h"] >= 43.5 and r["box"]["inView"] is True and r["button"]["h"] >= 43.5, (at, r["box"], r["button"])
        assert r["noMoreNote"] is True and r["kept"] == r["keptAfter"], at
    assert all("Voting will last 120 minutes" in r["success"] for r in results if r["flow"] == "schedule")
    assert all("Time per voter is now 25 minutes." in r["success"] for r in results if r["flow"] == "settings")
