"""T275: plain language on every admin page and in every admin message, plus the opening-time picker.

The jargon scan reads what a person sees: page text and the placeholder, title, alt and aria-label
attributes. Text inside <code> (a literal the administrator types or compares, such as a CSV header or a
fingerprint value) and inside the ballot <textarea> is exempt. "hash" is allowed only in a sentence that
also says "fingerprint", because the public verification page names the values "hashes".
"""
import ast
import json
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

import psycopg
import pytest
from flask import render_template

from tests.test_admin_routes import (  # noqa: F401 (fixtures)
    OWNER_URL, _close_now, _seed_open_with_two_ballots, app, client, login_admin,
)

ID_PATTERNS = [
    re.compile(r"\bT\d{2,3}\b"),          # task IDs such as T116
    re.compile(r"\bFR-\d"),               # functional requirements
    re.compile(r"\bSC-\d"),               # success criteria
    re.compile(r"\bUS\d"),                # user stories
]
BANNED_WORDS = [
    "canonical", "immutable", "ledger", "step-up", "step up", "stepped up", "derived", "grace",
    "session window", "audit entry", "audit action", "transition", "json", "payload", "redacted",
    "sha-256", "sha256", "assertion", "attest", "addendum", "snapshot", "discrepanc", "reconciliation",
    "bulk", "recovery path", "systemd", "scheduler", "draft status", "explicit", "ballot rows",
    "length-prefixed", "count-only", "consequence", "mins.",
]
CODE_LIKE = [
    re.compile(r"\b[a-z0-9]+_[a-z0-9_]+\b"),                 # snake_case: JSON keys, columns, status codes
    re.compile(r"(?<![\w-])T(?![\w-])"),                      # the bare letter T ("closing time T")
    re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"),            # raw ISO timestamps
]


class _Visible(HTMLParser):
    """Collects visible text and person-facing attributes; skips <code>, <textarea>, <script>, <style>."""
    SKIP = {"code", "textarea", "script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth, self.parts = 0, []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.depth += 1
        for name, value in attrs:
            if name in ("placeholder", "title", "alt", "aria-label") and value:
                self.parts.append(value)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if not self.depth:
            self.parts.append(data)


def visible_text(html):
    p = _Visible()
    p.feed(html)
    return re.sub(r"\s+", " ", " ".join(p.parts))


def jargon_hits(text):
    # A short quoted literal with no spaces ('matric_number,name') is something to type exactly: allowed.
    text = re.sub(r"'[^'\s]+'", "''", text)
    hits = []
    for pat in ID_PATTERNS + CODE_LIKE:
        hits += [m.group(0) for m in pat.finditer(text)]
    lowered = text.lower()
    hits += [w for w in BANNED_WORDS if w in lowered]
    for sentence in re.split(r"(?<=[.!?:])\s+", text):
        if re.search(r"\bhash", sentence, re.I) and "fingerprint" not in sentence.lower():
            hits.append(f"hash without explanation: {sentence.strip()[:80]}")
    return hits


def _assert_plain(label, html):
    hits = jargon_hits(visible_text(html))
    assert not hits, f"{label}: {hits}"


# ---------------------------------------------------------------------------
# Unit checks of the scanner itself
# ---------------------------------------------------------------------------

def test_scanner_catches_ids_jargon_codes_and_unexplained_hash():
    for bad in ("See T116.", "Per FR-001 rule", "SC-3 met", "US1 story", "This is immutable",
                "Rejected: invalid_ballot", "closing time T plus 10", "at 2026-11-09T09:00:00+01:00",
                "Roster hash: abc", "Step-up required"):
        assert jargon_hits(bad), bad
    for ok in ("Voters can log in now.", "Roster hash (a fingerprint of the voter list): see below.",
               "The first line must be exactly 'matric_number,name'.",
               "Mon 9 Nov 2026, 09:00", "A T-shirt"):
        assert not jargon_hits(ok), ok
    assert visible_text("<p>Header <code>matric_number,name</code></p>") == "Header "


# ---------------------------------------------------------------------------
# Every message string built in app/admin/routes.py
# ---------------------------------------------------------------------------

MESSAGE_KEYWORDS = {"error_message", "success_message", "message"}
MESSAGE_NAMES = {"msg", "err", "crafted_messages", "texts", "STATUS_TEXT", "RECONCILIATION_CHECKS",
                 "ACTION_LABELS", "ADMIN_LOGIN_ERROR", "PLAIN_REASON", "PLAIN_REASON_FALLBACK"}
# PLAIN_REASON (the picture-check phrases) lives next to the codes in app/candidate_images.py.
SCANNED_FILES = ("app/admin/routes.py", "app/candidate_images.py")


def _strings(node):
    """Constant text of a node: plain strings and the literal parts of f-strings. Code inside an f-string
    placeholder (dictionary keys such as res.get('voter_count')) is not shown text and is skipped."""
    out = []

    def walk(n):
        if isinstance(n, ast.FormattedValue):
            return
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
            return
        for child in ast.iter_child_nodes(n):
            walk(child)
    walk(node)
    return out


def routes_message_strings():
    found = []
    for path in SCANNED_FILES:
        found += _message_strings(ast.parse(Path(path).read_text(encoding="utf-8")))
    return found


def _message_strings(tree):
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in MESSAGE_KEYWORDS:
            found += _strings(node.value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {t.id for t in targets if isinstance(t, ast.Name)}
            names |= {t.slice.value for t in targets if isinstance(t, ast.Subscript)
                      and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str)}
            if names & MESSAGE_NAMES or "message" in names:
                found += _strings(node.value)
        elif isinstance(node, ast.FunctionDef) and node.name in ("_image_problem_message", "_plain_status"):
            for ret in ast.walk(node):
                if isinstance(ret, ast.Return) and ret.value is not None:
                    found += _strings(ret.value)
    return found


# Dictionary keys are internal codes matched against database statuses, not shown text.
def _drop_dict_keys(strings):
    keys = set()
    for node in (n for path in SCANNED_FILES
                 for n in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8")))):
        if isinstance(node, ast.Dict):
            keys |= {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        if isinstance(node, ast.Tuple) and len(node.elts) == 2 and isinstance(node.elts[0], ast.Constant) \
                and isinstance(node.elts[0].value, str) and re.fullmatch(r"[a-z0-9_]+", node.elts[0].value):
            keys.add(node.elts[0].value)  # (check_key, "label") pairs
    return [s for s in strings if s not in keys]


def test_every_message_string_in_routes_is_plain():
    strings = _drop_dict_keys(routes_message_strings())
    assert len(strings) > 60, len(strings)  # the scan really reached the messages
    bad = {s: jargon_hits(s) for s in strings if jargon_hits(s)}
    assert not bad, bad


def test_picture_reason_phrases_are_in_the_scan():
    from app import candidate_images
    strings = set(_drop_dict_keys(routes_message_strings()))
    phrases = set(candidate_images.PLAIN_REASON.values()) | {candidate_images.PLAIN_REASON_FALLBACK}
    assert phrases <= strings, phrases - strings
    assert not set(candidate_images.PLAIN_REASON) & strings  # the codes themselves are keys, not text


def test_plain_status_covers_the_statuses_admin_functions_return():
    from app.admin import routes
    for status in ("invalid_ballot", "invalid_settings", "already_frozen", "ballot_frozen", "roster_frozen",
                   "roster_not_frozen", "not_draft", "invalid_schedule", "election_closed", "not_open",
                   "too_late", "invalid_new_closes_at", "reason_required", "empty_roster", "invalid_matric",
                   "invalid_name", "invalid_authorization_reference", "duplicate_matric", "invalid_rows",
                   "not_closed", "already_certified", "invalid_state", "ballot_hash_mismatch",
                   "invalid_ballot_hash", "invalid_roster_hash", "no_election", "already_closed"):
        text = routes._plain_status(status)
        assert status not in text and not jargon_hits(text), (status, text)


# ---------------------------------------------------------------------------
# Rendered admin pages in every state
# ---------------------------------------------------------------------------

ADMIN_PAGES = ("/admin/", "/admin/roster", "/admin/ballot", "/admin/election", "/admin/settings",
               "/admin/actions", "/admin/results", "/admin/reconciliation", "/admin/reconciliation/addendum")


def _scan_all(client, state):
    for path in ADMIN_PAGES:
        res = client.get(path)
        assert res.status_code == 200, (state, path)
        _assert_plain(f"{state} {path}", res.get_data(as_text=True))


def _csrf(app, ctx):
    with app.app_context():
        return app.csrf_manager.generate_token(ctx)


def test_admin_pages_are_plain_in_draft_and_after_freezes(client, app):  # noqa: F811
    _assert_plain("login", app.test_client().get("/admin/login").get_data(as_text=True))
    _, h = login_admin(client, app, step_up=True)
    _assert_plain("step-up", client.get("/admin/step-up?next=/admin/settings").get_data(as_text=True))
    _scan_all(client, "draft")

    roster_ctx, ballot_ctx = f"admin_roster_{h.hex()}", f"admin_ballot_{h.hex()}"
    res = client.post("/admin/roster/freeze", data={"csrf_token": _csrf(app, roster_ctx), "confirm_freeze": "yes"})
    _assert_plain("roster freeze message", res.get_data(as_text=True))
    res = client.post("/admin/roster/add-voter", data={
        "csrf_token": _csrf(app, roster_ctx), "matric_number": "RUN/2026/9093", "name": "Synthetic Plain",
        "authorization_reference": "Registry letter 9", "confirm_add": "yes"})
    _assert_plain("add voter message", res.get_data(as_text=True))
    res = client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, ballot_ctx), "confirm_freeze": "yes"})
    assert res.status_code == 303
    _scan_all(client, "frozen")


def test_admin_pages_are_plain_while_open_and_after_close(client, app):  # noqa: F811
    login_admin(client, app, step_up=True)
    _seed_open_with_two_ballots()
    _scan_all(client, "open")
    _close_now()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("""
            INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
            SELECT id, jsonb_build_object('additions', jsonb_build_array(jsonb_build_object(
                       'matric_number', 'ADD/PLAIN/1', 'name', 'Synthetic Plain Late',
                       'authorization_reference', 'Reg/PLAIN/7',
                       'action_id', gen_random_uuid(), 'action_at', clock_timestamp()))),
                   repeat('c', 64)
            FROM election;
        """)
    _scan_all(client, "closed")


def test_certified_reconciliation_page_is_plain(app):  # noqa: F811
    recon = {"discrepancy_count": 0, "registered": 50, "initial_voter_count": 50, "post_freeze_additions_count": 0,
             "voted": 2, "duplicate_ballot_rows_found": 0, "positions": [{"title": "President", "ballot_rows": 2,
             "equals_voted": True}], "admin_access": {"sessions_started": 1, "step_up_sessions": 1,
             "actions_by_actor": {"chairman": 3}, "actions_by_type": {"freeze_roster": 1, "open": 1}},
             "admin_actions_count": 3, "roster_hash": "a" * 64, "ballot_hash": "b" * 64,
             "roster_additions_hash": "c" * 64}
    from app.admin import routes
    with app.test_request_context("/admin/reconciliation"):
        html = render_template("admin/reconciliation.html", info={}, recon=recon, message=None, csrf_token="x",
                               checks=[(label, True) for _, label in routes.RECONCILIATION_CHECKS],
                               success_message="ok", certified={"tally_hash": "d" * 64,
                                                                 "reconciliation_hash": "e" * 64})
    _assert_plain("certified reconciliation", html)
    assert "d" * 64 in html and "e" * 64 in html


# ---------------------------------------------------------------------------
# Opening-time picker (item 1)
# ---------------------------------------------------------------------------

def _stored_opening():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute("SELECT scheduled_opens_at FROM election").fetchone()[0]


def _schedule(client, app, h, value, window="90"):
    return client.post("/admin/election/schedule", data={
        "csrf_token": _csrf(app, f"admin_election_{h.hex()}"), "scheduled_opens_at": value,
        "window_minutes": window})


@pytest.mark.parametrize("picker,old", [
    ("2030-03-04T08:15", "2030-03-04 08:15:00"),
    ("2030-03-04T08:15:30", "2030-03-04 08:15:30"),
])
def test_picker_and_old_formats_store_the_same_moment(client, app, picker, old):  # noqa: F811
    _, h = login_admin(client, app, step_up=True)
    assert b"Schedule saved" in _schedule(client, app, h, old).data
    from_old = _stored_opening()
    _schedule(client, app, h, "2031-01-01 00:00:00")  # move away, so the next save really writes
    assert _stored_opening() != from_old
    assert b"Schedule saved" in _schedule(client, app, h, picker).data
    assert _stored_opening() == from_old
    assert from_old.astimezone().utcoffset() is not None
    lagos = datetime.fromisoformat(old.replace(" ", "T") + "+01:00")
    assert from_old == lagos


@pytest.mark.parametrize("bad", ["", "tomorrow", "2030-13-01T08:15", "2030-03-04 25:00:00", "04/03/2030 08:15"])
def test_bad_opening_time_is_refused_as_before(client, app, bad):  # noqa: F811
    _, h = login_admin(client, app, step_up=True)
    before = _stored_opening()
    res = _schedule(client, app, h, bad)
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "The schedule was not saved" in html and "Schedule saved" not in html
    _assert_plain("bad schedule message", html)
    assert _stored_opening() == before


def test_opening_time_field_is_a_native_picker_prefilled_with_the_shown_time(client, app):  # noqa: F811
    _, h = login_admin(client, app, step_up=True)
    _schedule(client, app, h, "2030-03-04 08:15:00")
    html = client.get("/admin/election").get_data(as_text=True)
    field = re.search(r'<label for="scheduled_opens_at">([^<]*)</label>\s*(<input[^>]*>)\s*<small[^>]*>([^<]*)</small>',
                      html)
    assert field.group(1) == "Opening time (election time)"
    assert 'type="datetime-local"' in field.group(2) and 'value="2030-03-04T08:15"' in field.group(2)
    assert 'step="1"' not in field.group(2) and 'name="scheduled_opens_at"' in field.group(2)
    assert field.group(3) == "Times are in the election's local time."
    assert "YYYY" not in html.split('id="extend-form"')[0] if 'id="extend-form"' in html else "YYYY" not in html
    # A stored time with seconds keeps them, so re-saving the form never changes the stored moment.
    _schedule(client, app, h, "2030-03-04 08:15:30")
    again = client.get("/admin/election").get_data(as_text=True)
    assert 'value="2030-03-04T08:15:30" step="1"' in again
