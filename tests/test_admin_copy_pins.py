"""Admin wording pins for text no other test held exactly (admin-copy-2)."""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from tests.helpers import OWNER_URL, force_open_election
from tests.test_admin_routes import app, client, login_admin  # noqa: F401 (fixtures)


def test_extend_button_says_what_its_heading_says(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        force_open_election(cur)
    html = client.get("/admin/election").get_data(as_text=True)
    card = re.search(r"<h2>Extend Voting Time</h2>(.*?)</form>", html, re.S)
    assert card, "extend card missing"
    assert '<button type="submit" class="btn btn-primary">Extend Voting Time</button>' in card.group(1)
    assert "Extend Closing Time" not in html


# --- "Roster" instead of "voter list" on the admin side ----------------------------------------------

def test_roster_wording_replaces_voter_list_on_the_admin_side(client, app):  # noqa: F811
    from app.admin import routes
    assert routes.STATUS_TEXT["duplicate_matric"] == "that matric number is already on the roster"
    login_admin(client, app, step_up=False)
    roster = client.get("/admin/roster").get_data(as_text=True)
    assert '<th scope="row">Roster Status:</th>' in roster
    assert "<h2>Import Roster (CSV File)</h2>" in roster
    election = client.get("/admin/election").get_data(as_text=True)
    assert '<th scope="row">Roster:</th>' in election
    for page in (roster, election):
        assert "Voter List" not in page and "voter list" not in page.lower()


def test_repeated_matric_numbers_are_named_as_already_on_the_roster(client, app):  # noqa: F811
    import io
    _, th = login_admin(client, app, step_up=True)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{th.hex()}")
    csv = b"matric_number,name\nRUN/2026/4401,Synthetic Twice\nRUN/2026/4401,Synthetic Twice Again\n"
    res = client.post("/admin/roster", data={"csrf_token": csrf, "action": "import",
                                             "roster_file": (io.BytesIO(csv), "roster.csv")},
                      content_type="multipart/form-data")
    page = res.get_data(as_text=True)
    assert "matric number(s) are already on the roster or appear twice in the file:" in page
    assert "already on the list" not in page


# --- Item 111, 138 and 71: text that only a loose check held ------------------------------------------

def test_voting_controls_page_title_and_header_band(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    html = client.get("/admin/election").get_data(as_text=True)
    assert "<title>Voting Controls - Student Election</title>" in html
    band = re.search(r'<div class="site-title">.*?<span>([^<]*)</span>', html, re.S).group(1)
    assert band == "Voting Controls"
    assert "Lifecycle" not in html


def test_schedule_saved_message_is_the_whole_approved_sentence(client, app):  # noqa: F811
    from app.admin.routes import readable_time

    future_dt = (datetime.now(ZoneInfo("Africa/Lagos")).replace(hour=9, minute=30, second=0, microsecond=0)
                 + timedelta(days=7))
    _, th = login_admin(client, app, step_up=True)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{th.hex()}")
        expected_time = readable_time(future_dt)
    res = client.post("/admin/election/schedule", data={
        "csrf_token": csrf, "scheduled_opens_at": future_dt.strftime("%Y-%m-%dT%H:%M"), "window_minutes": "120"})
    page = res.get_data(as_text=True)
    alerts = [re.sub(r"\s+", " ", a).strip()
              for a in re.findall(r'<div class="alert alert-success"[^>]*>(.*?)</div>', page, re.S)]
    assert alerts == [f"Schedule saved. You can open the election from {expected_time}. "
                      "Voting will last 120 minutes from the moment you open it. The closing time is set then."], alerts


def test_ballot_editor_script_labels_the_live_usage_line_editor():
    from pathlib import Path
    js = Path("app/static/ballot-editor.js").read_text(encoding="utf-8")
    assert 'line.textContent = "Editor: " + (mine.length ?' in js
    assert "Draft editor" not in js
    template = Path("app/templates/admin/ballot.html").read_text(encoding="utf-8")
    assert "data-draft-use>Editor: not used</p>" in template  # the line the script rewrites starts the same way
