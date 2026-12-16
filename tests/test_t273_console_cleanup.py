"""T273: admin console cleanup round 1, site palette (Option B) and footer date removal.

Covers: unchanged voter-flow pages byte-identical to master except the removed footer date; the
three entry pages differ only by that and their body styling class; palette contrast; dashboard order
and wording; hidden dormant settings still submitted by Save Settings; collapsed blocks keep their
content and forms; audit log display.
"""
import re
from html.parser import HTMLParser
from pathlib import Path

import psycopg
import pytest

from t273_voter_page_cases import ENTRY_CASES, VOTER_FLOW_CASES, render_cases
from tests.test_admin_routes import OWNER_URL, app, client, login_admin  # noqa: F401 (fixtures)

FIXTURES = Path(__file__).parent / "fixtures" / "t273_voter_pages"
FOOTER_MASTER = "<p>Official Student Election Portal &bull; Nov 9, 2026</p>"
FOOTER_NOW = "<p>Official Student Election Portal</p>"
CSS = Path("app/static/app.css").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Voter pages against master
# ---------------------------------------------------------------------------

def _master(name):
    return (FIXTURES / f"{name}.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", [c[0] for c in VOTER_FLOW_CASES])
def test_voter_flow_page_identical_to_master_except_footer_date(app, name):  # noqa: F811
    master = _master(name)
    assert master.count(FOOTER_MASTER) == 1
    expected = master.replace(FOOTER_MASTER, FOOTER_NOW)
    assert render_cases(app, [c for c in VOTER_FLOW_CASES if c[0] == name])[name] == expected


@pytest.mark.parametrize("name", [c[0] for c in ENTRY_CASES])
def test_entry_page_changes_only_body_class_and_footer_date(app, name):  # noqa: F811
    master = _master(name)
    assert master.count(FOOTER_MASTER) == 1 and master.count("<body>") == 1
    expected = master.replace(FOOTER_MASTER, FOOTER_NOW).replace("<body>", '<body class="entry">')
    assert render_cases(app, [c for c in ENTRY_CASES if c[0] == name])[name] == expected


@pytest.mark.parametrize("name", ["closed", "closed_unpublished", "verify", "verify_closed", "not_open_scheduled"])
def test_t302_t305_changed_voter_pages_keep_their_specific_contract(app, name):  # noqa: F811
    cases = VOTER_FLOW_CASES + ENTRY_CASES
    html = render_cases(app, [case for case in cases if case[0] == name])[name]
    assert FOOTER_NOW in html and FOOTER_MASTER not in html
    if name == "closed_unpublished":
        assert "Not yet published" in html
        return
    assert "Africa/Lagos" in html
    assert "2026-11-09T" not in html and "2026-11-09 09:00:00" not in html
    if name == "closed":
        assert "Mon 9 Nov 2026, 11:00" in html
        assert "Voting ended at" in html
        assert "set from the actual opening" not in html
    elif name in ("verify", "verify_closed"):
        assert html.count("Mon 9 Nov 2026, 09:00") == 3
        assert "Mon 9 Nov 2026, 11:00" in html
        assert "Voting then runs for the full voting length" in html
        if name == "verify_closed":
            assert '<span class="badge badge-secondary">Closed</span>' in html
            assert f"<code>{'b' * 64}</code>" in html
    else:
        assert "Mon 9 Nov 2026, 09:00" in html


def test_footer_carries_no_date_on_any_page(client, app):  # noqa: F811
    base = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert '<footer class="site-footer">' in base and FOOTER_NOW in base
    assert "Nov 9" not in base and "2026</p>" not in base
    paths = ["/", "/not-open", "/closed", "/verify", "/already-voted", "/admin/login",
             "after-login", "/admin/", "/admin/roster", "/admin/ballot", "/admin/election", "/admin/settings",
             "/admin/actions", "/admin/results", "/admin/step-up"]
    for path in paths:
        if path == "after-login":
            login_admin(client, app, step_up=True)
            continue
        html = client.get(path).get_data(as_text=True)
        footer = re.search(r'<footer class="site-footer">(.*?)</footer>', html, re.S)
        assert footer, path
        assert footer.group(1).strip() == FOOTER_NOW, path


# ---------------------------------------------------------------------------
# Palette
# ---------------------------------------------------------------------------

PALETTE = {
    "--uniben-purple": "#88088F", "--convocation-violet": "#413A73", "--academic-gold": "#E9CF92",
    "--signboard-green": "#26483F", "--gate-terracotta": "#E1966D", "--soft-lavender": "#F7F4F8",
    "--white": "#FFFFFF", "--ink": "#1F1A2B", "--muted-plum": "#5B5368", "--warning-red": "#B3261E",
    "--warning-red-tint": "#FDF2F1",
}


def _var(name):
    m = re.search(rf"{re.escape(name)}:\s*(#[0-9A-Fa-f]{{6}})\s*;", CSS)
    assert m, name
    return m.group(1)


def _luminance(hex_color):
    def chan(v):
        c = int(v, 16) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    h = hex_color.lstrip("#")
    r, g, b = chan(h[0:2]), chan(h[2:4]), chan(h[4:6])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(fg, bg):
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_palette_variables_hold_the_exact_section_g_values():
    for name, value in PALETTE.items():
        assert _var(name).upper() == value, name


# Section G pairs, plus the text-on-background pairs this stylesheet adds.
SECTION_G_PAIRS = [
    ("--white", "--uniben-purple"), ("--white", "--convocation-violet"), ("--white", "--signboard-green"),
    ("--white", "--warning-red"), ("--ink", "--white"), ("--ink", "--soft-lavender"),
    ("--ink", "--academic-gold"), ("--uniben-purple", "--white"), ("--convocation-violet", "--white"),
    ("--muted-plum", "--white"),
]
ADDED_PAIRS = [
    ("--warning-red", "--warning-red-tint"), ("--ink", "--warning-red-tint"), ("--white", "--violet-hover"),
    ("--white", "--red-hover"), ("--muted-plum", "--soft-lavender"), ("--signboard-green", "--green-tint"),
    ("--convocation-violet", "--lavender-tint"), ("--violet-hover", "--lavender-tint"),
    ("--ink", "--lavender-tint"), ("--white", "--muted-plum"), ("--uniben-purple", "--soft-lavender"),
    ("--warning-red", "--white"), ("--muted-plum", "--warning-red-tint"),
]


@pytest.mark.parametrize("fg,bg", SECTION_G_PAIRS + ADDED_PAIRS)
def test_text_contrast_meets_wcag_aa(fg, bg):
    assert contrast(_var(fg), _var(bg)) >= 4.5, (fg, bg, round(contrast(_var(fg), _var(bg)), 2))


def test_section_g_published_ratios_match():
    published = [8.5, 10.1, 10.1, 6.5, 16.9, 15.5, 11.1, 8.5, 10.1, 7.3]
    for (fg, bg), ratio in zip(SECTION_G_PAIRS, published):
        assert abs(contrast(_var(fg), _var(bg)) - ratio) < 0.15, (fg, bg)


def test_stylesheet_is_self_contained():
    # Site font decision: exactly one @font-face, whose only url() is the self-hosted file under
    # /static/fonts/. Outside that one block the stylesheet still has no @font-face and no url().
    blocks = re.findall(r"@font-face\s*\{[^}]*\}", CSS)
    assert len(blocks) == 1
    assert re.findall(r"url\(([^)]*)\)", blocks[0]) == ["'/static/fonts/SourceSans3-Variable.19143dca.woff2'"]
    lowered = CSS.replace(blocks[0], "").lower()
    for forbidden in ("@import", "url(", "http:", "https:", "@font-face"):
        assert forbidden not in lowered, forbidden
    assert "http:" not in blocks[0].lower() and "https:" not in blocks[0].lower()


# ---------------------------------------------------------------------------
# Admin pages
# ---------------------------------------------------------------------------

def _row_labels(html):
    return re.findall(r'<th scope="row">([^<]*)</th>', html)


def test_readable_time_filter(app):  # noqa: F811
    f = app.jinja_env.filters["readable_time"]
    with app.app_context():
        assert f("2026-11-09T11:08:09.674462+01:00") == "Mon 9 Nov 2026, 11:08"
        assert f("2026-11-09T10:08:09.409034+00:00", with_year=False, with_seconds=True) == "Mon 9 Nov, 11:08:09"
        assert f("not a time") == "not a time" and f(None) == "" and f("") == ""


def test_dashboard_order_wording_and_no_email_block(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    html = client.get("/admin/").get_data(as_text=True)
    assert '<meta http-equiv="refresh" content="45">' in html
    assert _row_labels(html) == [
        "Election Status:", "Closing time:", "Voting length:", "Registered Voters:", "Votes Cast:",
        "% Who Have Voted:", "Voter Roster:", "Ballot Status:", "Current Time:",
    ]
    assert html.index("Election Status:") < html.index("Candidate Results") < html.index("Go to:")
    for old in ("Published Closing Time", "Published Window", "Ballots Cast (Voted)", "Turnout Percentage",
                "Roster Hash", "Ballot Hash", "Emails Sent", "Rolling 24h", "Auto-refreshes"):
        assert old not in html, old
    assert "Updates every 45 seconds and keeps you signed in." in html
    assert html.count("Not frozen") == 2
    server = re.search(r'<th scope="row">Current Time:</th>\s*<td>([^<]*)</td>', html).group(1)
    assert re.fullmatch(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}", server), server
    for href in ("/admin/roster", "/admin/ballot", "/admin/election", "/admin/settings", "/admin/actions",
                 "/admin/results"):
        assert f'href="{href}"' in html, href
    logout = re.search(r'<form method="POST" action="/admin/logout">(.*?)</form>', html, re.S).group(1)
    assert 'name="csrf_token"' in logout and "Log Out" in logout


def test_dashboard_shows_locked_after_freezes(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE election SET roster_hash = %s, ballot_hash = %s", ("d" * 64, "e" * 64))
    html = client.get("/admin/").get_data(as_text=True)
    assert html.count('<span class="badge badge-success">Frozen</span>') == 2 and "Not frozen" not in html
    assert "d" * 64 not in html and "e" * 64 not in html  # values stay on the roster, ballot and /verify pages


class _FormParser(HTMLParser):
    """Collects what a browser would submit for the form posting to `action`."""

    def __init__(self, action):
        super().__init__()
        self.action, self.inside, self.select = action, False, None
        self.fields, self.types = {}, {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.inside = a.get("action") == self.action
        elif self.inside and tag == "input" and a.get("name"):
            kind = a.get("type", "text")
            self.types[a["name"]] = kind
            if kind not in ("checkbox", "radio", "submit") or "checked" in a:
                self.fields[a["name"]] = a.get("value", "")
        elif self.inside and tag == "select":
            self.select = a.get("name")
        elif self.inside and tag == "option" and self.select and ("selected" in a or self.select not in self.fields):
            self.fields[self.select] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
        elif tag == "select":
            self.select = None


def _settings_form(html):
    p = _FormParser("/admin/settings")
    p.feed(html)
    return p


DORMANT = ("max_wrong_attempts", "cooldown_minutes", "helpdesk_code_minutes")


def _db_settings():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return dict(zip(DORMANT + ("session_minutes", "admin_idle_minutes"), conn.execute(
            "SELECT max_wrong_attempts, cooldown_minutes, helpdesk_code_minutes, session_minutes, "
            "admin_idle_minutes FROM election").fetchone()))


def test_save_settings_submits_hidden_dormant_fields_unchanged(client, app):  # noqa: F811
    login_admin(client, app, step_up=True)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE election SET max_wrong_attempts = 7, cooldown_minutes = 21, helpdesk_code_minutes = 33")

    html = client.get("/admin/settings").get_data(as_text=True)
    for label in ("Max Wrong Login Attempts", "Cooldown Window", "Help Desk Code Lifetime", "Max wrong attempts",
                  "Cooldown duration", "Help desk code validity"):
        assert label not in html, label
    form = _settings_form(html)
    assert {k: (form.types[k], form.fields[k]) for k in DORMANT} == {
        "max_wrong_attempts": ("hidden", "7"), "cooldown_minutes": ("hidden", "21"),
        "helpdesk_code_minutes": ("hidden", "33")}
    # T295: the code box beside Save Settings is the one added field
    assert set(form.fields) == {"csrf_token", "session_minutes", *DORMANT, "admin_idle_minutes",
                                "step_up_minutes", "dispute_window_days", "results_audience", "totp"}

    # Submit exactly what the browser would, with one visible value changed.
    data = dict(form.fields, session_minutes="13")
    res = client.post("/admin/settings", data=data)
    assert res.status_code == 200 and b"Settings saved." in res.data
    assert _db_settings() == {"max_wrong_attempts": 7, "cooldown_minutes": 21, "helpdesk_code_minutes": 33,
                              "session_minutes": 13, "admin_idle_minutes": 15}
    # The re-rendered form still carries the stored dormant values.
    again = _settings_form(res.get_data(as_text=True))
    assert [again.fields[k] for k in DORMANT] == ["7", "21", "33"]

    # Second save from the re-rendered page keeps them again.
    res2 = client.post("/admin/settings", data=dict(_settings_form(client.get("/admin/settings")
                                                                    .get_data(as_text=True)).fields))
    assert b"Settings saved." in res2.data
    assert _db_settings()["max_wrong_attempts"] == 7 and _db_settings()["helpdesk_code_minutes"] == 33


def test_settings_wording_and_danger_save(client, app):  # noqa: F811
    login_admin(client, app, step_up=True)
    html = client.get("/admin/settings").get_data(as_text=True)
    for new in ("Time Per Voter:", "Time Per Voter (Minutes)", "Extra Time After Closing (same as Time Per Voter)",
                "Sign Out When Idle (Minutes)", "Code Counts For (Minutes)",
                "Dispute Period (Days)", "Voter names are deleted after this.", "Who Sees Results After Close"):
        assert new in html, new
    for old in ("Voter Session Duration", "Post-Closing Grace Window", "Admin Session Idle Timeout",
                "Dispute Window / Retention", "Post-Close Results Visibility Audience", "Individual Session Window:"):
        assert old not in html, old
    actions = re.search(r'<div class="form-actions danger-actions">(.*?)</div>', html, re.S).group(1)
    assert '<button type="submit" class="btn btn-danger">Save Settings</button>' in actions
    grace = re.search(r'<details class="detail-collapsible">(.*?)</details>', html, re.S).group(1)
    assert "Extra Time After Closing:" in grace


def test_draft_dangerous_actions_keep_forms_checkboxes_and_red_buttons(client, app):  # noqa: F811
    login_admin(client, app, step_up=True)
    pages = {
        "/admin/roster": ("/admin/roster/freeze", "confirm_freeze", "Freeze Roster Now"),
        "/admin/ballot": ("/admin/ballot/freeze", "confirm_freeze", "Freeze Ballot Now"),
        "/admin/election": ("/admin/election/open", "confirm_open", "Open Election Now"),
    }
    for path, (action, box, button) in pages.items():
        html = client.get(path).get_data(as_text=True)
        zone = re.search(r'<div class="card card-warning danger-zone">(.*?)\n</div>', html, re.S)
        assert zone, path
        body = zone.group(1)
        assert "You cannot undo this." in body and "CONSEQUENCE" not in html
        assert f'<form method="POST" action="{action}"' in body
        assert f'<input type="checkbox" name="{box}" value="yes" required>' in body
        assert f'<button type="submit" class="btn btn-danger">{button}</button>' in body
        assert 'name="csrf_token"' in body
        assert "canonical" not in html.lower()
    roster = client.get("/admin/roster").get_data(as_text=True)
    assert 'action="/admin/roster" enctype="multipart/form-data"' in roster and 'name="roster_file"' in roster
    assert "The public sees the voter count and a fingerprint." in roster
    ballot = client.get("/admin/ballot").get_data(as_text=True)
    assert "The ballot's fingerprint is saved." in ballot and 'name="ballot_json"' in ballot
    election = client.get("/admin/election").get_data(as_text=True)
    assert '<button type="submit" class="btn btn-primary">Save Schedule</button>' in election


def test_collapsed_blocks_keep_their_content(client, app):  # noqa: F811
    import json
    raw, token_hash = login_admin(client, app, step_up=True)
    def preview_card(page):
        return re.search(r'<div class="card preview-card" id="ballot-preview">(.*?)\n</div>\n', page, re.S).group(1)

    draft = client.get("/admin/ballot").get_data(as_text=True)
    assert "<h2>Preview of the saved ballot</h2>" in preview_card(draft) and "Screen 1 of" in preview_card(draft)
    assert "Voter Screen Preview" not in draft and "screen-index" not in draft     # the dropdown list is gone (T293)

    with open("db/seed/test_ballot.json") as f:
        ballot = json.load(f)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    assert client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": json.dumps(ballot)}).status_code == 303
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    assert client.post("/admin/ballot/freeze", data={"csrf_token": csrf, "confirm_freeze": "yes"}).status_code == 303

    html = client.get("/admin/ballot").get_data(as_text=True)
    frozen = preview_card(html)
    assert "<h2>Preview of the saved ballot</h2>" in frozen and "President" in frozen
    assert "Press Save Ballot to update this preview." not in frozen              # a locked ballot cannot be saved
    assert "Ballot Status:" in html and "Ballot Freeze State" not in html

    for path in ("/admin/election", "/admin/settings"):
        page = client.get(path).get_data(as_text=True)
        grace = re.search(r'<details class="detail-collapsible">\s*<summary>More details</summary>'
                          r'(.*?)</details>', page, re.S)
        assert grace and "Extra Time After Closing:" in grace.group(1) and "minutes" in grace.group(1), path


def test_roster_and_lifecycle_wording(client, app):  # noqa: F811
    login_admin(client, app, step_up=True)
    roster = client.get("/admin/roster").get_data(as_text=True)
    assert _row_labels(roster) == ["Roster Status:", "Initial Voters:", "Voters Now:", "Added After Freeze:"]
    assert "None" not in roster
    election = client.get("/admin/election").get_data(as_text=True)
    labels = _row_labels(election)
    assert labels[:10] == ["Election Status:", "Roster:", "Ballot Status:", "Scheduled Opening:",
                           "Actual Opening:", "Planned length:", "Time Per Voter:", "Closes by itself:",
                           "Closing time:", "Voting length:"]
    assert labels[10:] == ["Current Time:", "Extra Time After Closing:"]
    for old in ("Total Voting Window", "Individual Session Window", "Automatic Close (T", "Published Closing",
                "Published Window"):
        assert old not in election, old
    assert re.search(r"<th scope=\"row\">Voting length:</th>\s*<td>Set when voting opens</td>", election)
    results = client.get("/admin/results").get_data(as_text=True)
    assert _row_labels(results) == ["Election Status:", "Registered Voters:", "Votes Cast:", "% Who Have Voted:"]
    assert '<th scope="row">Election Status:</th>\n        <td>Draft</td>' in results


def test_audit_log_fits_phone_and_reads_plainly(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    html = client.get("/admin/actions").get_data(as_text=True)
    assert "Admin Activity Log" in html and "Append-Only Audit Log" not in html
    assert re.findall(r'<th scope="col">([^<]*)</th>', html) == ["Time", "Actor", "Action", "Record"]
    assert "Details" not in html and "Timestamp" not in html
    assert "<strong>Signed in</strong>" in html
    when = re.search(r'<td data-label="Time"><small>([^<]*)</small></td>', html).group(1)
    assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2} [A-Z][a-z]{2}, \d{2}:\d{2}:\d{2}", when), when
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:  # stored log unchanged
        assert conn.execute("SELECT count(*) FROM admin_action WHERE action = 'login'").fetchone()[0] >= 1
    assert ".console .log-table td::before" in CSS and "attr(data-label)" in CSS


def test_every_admin_page_uses_console_class_and_entry_pages_use_entry(client, app):  # noqa: F811
    login_admin(client, app, step_up=True)
    for path in ("/admin/", "/admin/roster", "/admin/ballot", "/admin/election", "/admin/settings",
                 "/admin/actions", "/admin/results"):
        assert '<body class="console">' in client.get(path).get_data(as_text=True), path
    for path in ("/", "/not-open", "/admin/step-up"):
        assert '<body class="entry">' in client.get(path).get_data(as_text=True), path
    for path in ("/closed", "/verify", "/already-voted"):
        assert "<body>" in client.get(path).get_data(as_text=True), path


# ---------------------------------------------------------------------------
# Follow-up: plain wording, approval reference, centred single-form pages, ballot by voter screen
# ---------------------------------------------------------------------------

JARGON = ("canonical", "t116", "length-prefixed", "ledger", "consequence warning", "consequence notice",
          "immutable", "irreversible")


def _outside_more_details(html):
    """Page text with every collapsed "More details" block and the JSON editor removed."""
    html = re.sub(r'<details class="detail-collapsible">\s*<summary>More details</summary>.*?</details>', "",
                  html, flags=re.S)
    html = re.sub(r"<textarea.*?</textarea>", "", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)  # visible text only (no attribute values such as CSRF tokens)


def _main(html):
    return html.split('<main class="main-content">')[1].split("</main>")[0]


def _freeze_roster(client, app, token_hash):
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res = client.post("/admin/roster/freeze", data={"csrf_token": csrf, "confirm_freeze": "yes"})
    assert res.status_code == 200 and b"Roster frozen." in res.data


def test_admin_prose_has_no_jargon_outside_more_details(client, app):  # noqa: F811
    _, token_hash = login_admin(client, app, step_up=True)
    pages = ("/admin/", "/admin/roster", "/admin/ballot", "/admin/election", "/admin/settings", "/admin/results")
    for path in pages:
        text = _outside_more_details(_main(client.get(path).get_data(as_text=True))).lower()
        for word in JARGON + ("hash",):
            assert word not in text, (path, word)
    _freeze_roster(client, app, token_hash)
    for path in ("/admin/roster", "/admin/election"):
        html = _main(client.get(path).get_data(as_text=True))
        text = _outside_more_details(html).lower()
        for word in JARGON + ("hash",):
            assert word not in text, (path, word)
    roster = client.get("/admin/roster").get_data(as_text=True)
    more = re.search(r'<summary>More details</summary>(.*?)</details>', roster, re.S).group(1)
    assert "Roster fingerprint (roster hash):" in more  # still reachable, only collapsed


def test_irreversible_warnings_keep_their_meaning(client, app):  # noqa: F811
    _, token_hash = login_admin(client, app, step_up=True)
    roster = client.get("/admin/roster").get_data(as_text=True)
    for phrase in ("You cannot undo this.", "No more file imports.",
                   "The public sees the voter count and a fingerprint."):
        assert phrase in roster, phrase
    ballot = client.get("/admin/ballot").get_data(as_text=True)
    for phrase in ("You cannot undo this.", "Nobody can change them.",
                   "The ballot's fingerprint is saved."):
        assert phrase in ballot, phrase
    election = client.get("/admin/election").get_data(as_text=True)
    for phrase in ("You cannot undo this.", "Voting starts. Voters can log in and vote straight away.",
                   "It is refused before the scheduled time.",
                   "Settings and both lengths are fixed. Only the voting length can still be extended.",
                   "I understand, and I want to open the election now."):
        assert phrase in election, phrase
    _freeze_roster(client, app, token_hash)
    added = client.get("/admin/roster").get_data(as_text=True)
    assert "You cannot undo this." in added and "stays on the roster for good" in added


def test_approval_reference_relabelled_with_same_field(client, app):  # noqa: F811
    _, token_hash = login_admin(client, app, step_up=True)
    _freeze_roster(client, app, token_hash)
    html = client.get("/admin/roster").get_data(as_text=True)
    field = re.search(r'<label for="authorization_reference">([^<]*)</label>\s*(<input[^>]*>)\s*<small[^>]*>([^<]*)'
                      r'</small>', html)
    assert field.group(1) == "Approval Reference"
    assert 'name="authorization_reference"' in field.group(2) and "required" in field.group(2)
    assert "registry or chairman letter" in field.group(3)
    assert "Registry / Chairman Authorization Reference" not in html
    # Same field name still reaches admin_add_voter and is stored with the addition.
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res = client.post("/admin/roster/add-voter", data={
        "csrf_token": csrf, "matric_number": "RUN/2026/9091", "name": "Synthetic Late",
        "authorization_reference": "Registry letter 2026-T274", "confirm_add": "yes"})
    assert b"Added RUN/2026/9091." in res.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        ref = conn.execute("SELECT details->>'authorization_reference' FROM admin_action "
                           "WHERE action = 'add_voter'").fetchone()[0]
    assert ref == "Registry letter 2026-T274"


SINGLE_FORM_ENTRY = ("/", "/not-open", "/admin/login", "/admin/step-up")


def test_single_form_pages_are_centred_entry_pages_with_unchanged_forms(client, app):  # noqa: F811
    for rule in ("body.entry {", "min-height: 100vh;", "justify-content: center;", "max-width: 420px;"):
        assert rule in CSS, rule
    centred = CSS.split("body.entry {")[1].split("/* --- Console: status")[0]
    assert ".entry .main-content" in centred and "margin: 0 auto;" in centred
    anonymous = app.test_client()
    for path in ("/", "/not-open", "/admin/login"):
        assert '<body class="entry">' in anonymous.get(path).get_data(as_text=True), path
    login_admin(client, app, step_up=False)
    step = client.get("/admin/step-up?next=/admin/settings").get_data(as_text=True)
    assert '<body class="entry">' in step
    form = re.search(r'<form method="POST" action="/admin/step-up" class="form-standard">(.*?)</form>', step, re.S)
    names = re.findall(r'name="([^"]+)"', form.group(1))
    assert names == ["csrf_token", "next", "totp"]
    assert 'value="/admin/settings"' in form.group(1)
    assert 'pattern="[0-9]{6}" autocomplete="one-time-code" required autofocus' in form.group(1)


FOUR_SCREENS = [
    {"title": "President", "display_order": 1,
     "choices": [{"label": "Cand A1", "display_order": 1}, {"label": "Cand A2", "display_order": 2}]},
    {"title": "Vice President", "display_order": 2, "group": 1,
     "choices": [{"label": "Cand B1", "display_order": 1}, {"label": "Cand B2", "display_order": 2}]},
    {"title": "General Secretary", "display_order": 3, "group": 1,
     "choices": [{"label": "Cand C1", "display_order": 1}]},
    {"title": "Treasurer", "display_order": 4,
     "choices": [{"label": f"Cand D{i}", "display_order": i} for i in range(1, 13)]},
    {"title": "Social Director", "display_order": 5, "group": 2,
     "choices": [{"label": "Cand E1", "display_order": 1}, {"label": "Cand E2", "display_order": 2}]},
    {"title": "Sports Director", "display_order": 6, "group": 2,
     "choices": [{"label": "Cand F1", "display_order": 1}, {"label": "Cand F2", "display_order": 2}]},
]


def _save_ballot(client, app, token_hash, ballot):
    import json
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res = client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": json.dumps(ballot)})
    assert res.status_code == 303


def _slides(html):
    strip = re.search(r'<ol class="phone-screens"[^>]*>(.*?)</ol>\s*</div>', html, re.S).group(1)
    return re.findall(r'<li class="screen-slide" id="voter-screen-(\d+)">(.*?)</li>\s*(?=<li class="screen-slide"|$)',
                      strip.strip() + "\n", re.S)


def test_ballot_positions_grouped_by_voter_screen_four_screens(client, app):  # noqa: F811
    from app import ballot_screens
    _, token_hash = login_admin(client, app, step_up=True)
    _save_ballot(client, app, token_hash, FOUR_SCREENS)
    html = client.get("/admin/ballot").get_data(as_text=True)

    slides = _slides(html)
    assert [n for n, _ in slides] == ["1", "2", "3", "4"]
    titles = [re.findall(r"<h3>Position \d+: ([^<]*)</h3>", body) for _, body in slides]
    assert titles == [["President"], ["Vice President", "General Secretary"], ["Treasurer"],
                      ["Social Director", "Sports Director"]]
    # Same grouping as the voter pages compute.
    expected = [[p["title"] for p in s] for s in ballot_screens.build_screens(
        [dict(p, id=str(i)) for i, p in enumerate(FOUR_SCREENS)])]
    assert titles == expected
    for n, body in slides:
        assert f"<strong>Screen {n} of 4</strong>" in body
    assert "2 positions together" in slides[1][1] and "2 positions together" in slides[3][1]
    assert "positions together" not in slides[0][1]
    # A many-candidate position stays compact: one chip per candidate, no large picture markup.
    assert slides[2][1].count('<li class="chip">') == 12
    assert "candidate-img" not in html.split('<ol class="phone-screens"')[1].split("</ol>")[0]
    # The one-candidate position is flagged inside its own screen only.
    assert "Unopposed: the only candidate" in slides[1][1] and "Unopposed" not in slides[2][1]
    # T293: the list of links is gone; the stepper replaces it. The intro and the Save line are new.
    assert "Voter Screen Preview" not in html and 'class="screen-preview"' not in html and 'href="#voter-screen-' not in html
    assert "<h2>Preview of the saved ballot</h2>" in html and "Positions and Candidates" not in html
    assert "This is how voters will see the saved ballot, one screen at a time. Use Previous and Next, or swipe sideways, to move between screens." in html
    assert "Press Save Ballot to update this preview." in html
    assert 'data-preview-step="-1"' in html and 'data-preview-step="1"' in html and 'id="phone-count"' in html
    from tests.test_t275_plain_admin_language import visible_text
    assert "group" not in visible_text(html).lower()  # no "group" in anything an administrator reads
    # The JSON editor and the Save Ballot button stay as they were.
    assert '<textarea id="ballot_json" name="ballot_json" rows="12" class="textarea-monospace-full" required>' in html
    assert '<button type="submit" class="btn btn-primary">Save Ballot</button>' in html
    for rule in ("scroll-snap-type: x mandatory;", "scroll-snap-align: start;", ".console .chip {"):
        assert rule in CSS, rule


def test_ballot_single_screen_has_no_swipe_hint(client, app):  # noqa: F811
    _, token_hash = login_admin(client, app, step_up=True)
    _save_ballot(client, app, token_hash, [dict(p, group=1) for p in FOUR_SCREENS[:2]])
    html = client.get("/admin/ballot").get_data(as_text=True)
    slides = _slides(html)
    assert len(slides) == 1 and "<strong>Screen 1 of 1</strong>" in slides[0][1]
    assert "This is how voters will see the saved ballot, one screen at a time." in html
    assert "swipe sideways" not in html and "Use Previous and Next" not in html


def test_activity_log_shows_approval_reference_for_add_voter_only(client, app):  # noqa: F811
    """T274: the add_voter row carries a short "Reference: ..." line read from the stored record; no other
    row shows details, and the Details column stays removed."""
    _, token_hash = login_admin(client, app, step_up=True)
    _freeze_roster(client, app, token_hash)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res = client.post("/admin/roster/add-voter", data={
        "csrf_token": csrf, "matric_number": "RUN/2026/9092", "name": "Synthetic Logged",
        "authorization_reference": "Senate letter <b>A12</b>", "confirm_add": "yes"})
    assert b"Added RUN/2026/9092." in res.data

    html = client.get("/admin/actions").get_data(as_text=True)
    refs = re.findall(r'<small class="log-ref">([^<]*)</small>', html)
    assert refs == ["Reference: Senate letter &lt;b&gt;A12&lt;/b&gt;"]  # one row, autoescaped
    row = re.search(r'<td data-label="Action"><span class="log-action"><strong>Added a voter</strong>\s*'
                    r'<small class="log-ref">Reference: ([^<]*)</small></span></td>', html)
    assert row, "reference sits under the add_voter action"
    for action in ("Signed in", "Froze the roster"):
        cell = re.search(rf'<span class="log-action"><strong>{action}</strong>(.*?)</span>', html, re.S)
        assert cell and "Reference" not in cell.group(1), action
    assert re.findall(r'<th scope="col">([^<]*)</th>', html) == ["Time", "Actor", "Action", "Record"]
    assert "Synthetic Logged" not in html and "RUN/2026/9092" not in html  # still no identity
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        stored = conn.execute("SELECT details->>'authorization_reference' FROM admin_action "
                              "WHERE action = 'add_voter'").fetchone()[0]
    assert stored == "Senate letter <b>A12</b>"
    assert ".console .log-ref {" in CSS
