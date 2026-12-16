"""T273: fixed template contexts for every voter-flow page, /verify and the three entry pages.

Shared by tests/test_t273_console_cleanup.py and tests/fixtures/t273_voter_pages/regenerate.py. The
fixtures in tests/fixtures/t273_voter_pages/ are these cases rendered by the master templates at
2fafdf2, unmodified. Synthetic data only: no real voter, matric number or candidate.
"""

LOGIN_ERROR = "Matric number not valid. Check it and try again."
CSRF = "CSRF-FIXED-TOKEN"


def _img(name):
    return {"url": f"/static/candidates/{name}.webp", "width": 400, "height": 400}


POSITIONS = [
    {"id": "p-1", "title": "President", "display_order": 1, "group": None, "unopposed": False,
     "choices": [{"id": "c-1", "label": "Candidate A", "image": _img("a")},
                 {"id": "c-2", "label": "Candidate B", "image": None}]},
    {"id": "p-2", "title": "Vice President", "display_order": 2, "group": 1, "unopposed": True,
     "choices": [{"id": "c-3", "label": "Candidate C", "image": None}]},
    {"id": "p-3", "title": "General Secretary", "display_order": 3, "group": 1, "unopposed": False,
     "choices": [{"id": "c-4", "label": "Candidate D", "image": None},
                 {"id": "c-5", "label": "Candidate E", "image": _img("e")}]},
]

SCREENS = [[POSITIONS[0]], [POSITIONS[1], POSITIONS[2]]]

REVIEW_ROWS = [
    {"position_id": "p-1", "title": "President", "choice": POSITIONS[0]["choices"][0], "unopposed": False,
     "screen": 1},
    {"position_id": "p-2", "title": "Vice President", "choice": POSITIONS[1]["choices"][0], "unopposed": True,
     "screen": 2},
    {"position_id": "p-3", "title": "General Secretary", "choice": POSITIONS[2]["choices"][1],
     "unopposed": False, "screen": 2},
]

RESULT_POSITIONS = [
    {"title": "President", "unopposed": False,
     "choices": [{"label": "Candidate A", "votes": 7, "image": _img("a"), "outcome": "winner"},
                 {"label": "Candidate B", "votes": 3, "image": None}]},
    {"title": "Vice President", "unopposed": True,
     "choices": [{"label": "Candidate C", "votes": 10, "image": None}]},
]

VERIFY_INFO = {
    "status": "open", "name": "Student Election 2026", "scheduled_opens_at": "2026-11-09T09:00:00+01:00",
    "grace_minutes": 10, "opens_at": "2026-11-09T09:00:02+01:00",
    "published_closes_at": "2026-11-09T11:00:02+01:00", "published_window_minutes": 120,
    "roster_hash": "a" * 64, "initial_voter_count": 50, "voter_count": 51,
    "post_freeze_additions_count": 1, "roster_additions_hash": None, "ballot_hash": "c" * 64,
    "published_at": "2026-11-09T09:00:02+01:00",
}
VERIFY_CLOSED_INFO = {
    **VERIFY_INFO,
    "status": "closed",
    "roster_additions_hash": "b" * 64,
}

# (fixture name, template, context). Voter-flow pages first, then the three entry pages.
VOTER_FLOW_CASES = [
    ("ballot", "voter/ballot.html", {
        "election_title": "Student Election", "positions": POSITIONS, "screens": SCREENS, "start_screen": 1,
        "voter_name": "Synthetic Voter", "csrf_token": CSRF}),
    ("ballot_error", "voter/ballot.html", {
        "election_title": "Student Election", "positions": POSITIONS, "screens": SCREENS, "start_screen": 2,
        "submitted_choices": {"p-1": "c-1"},
        "error_message": "Choose a candidate for every position. Missing: General Secretary",
        "voter_name": "Synthetic Voter", "csrf_token": CSRF}),
    ("review", "voter/review.html", {
        "election_title": "Student Election", "rows": REVIEW_ROWS, "voter_name": "Synthetic Voter",
        "csrf_token": CSRF}),
    ("done", "voter/done.html", {"voter_name": "Synthetic Voter", "csrf_token": CSRF}),
    ("already_voted", "voter/already_voted.html", {}),
    ("closed", "voter/closed.html", {"published_closes_at": "2026-11-09T11:00:02+01:00"}),
    ("closed_unpublished", "voter/closed.html", {"published_closes_at": None}),
    ("results", "voter/results.html", {"positions": RESULT_POSITIONS, "csrf_token": CSRF}),
    ("verify", "voter/verify.html", {"election": VERIFY_INFO}),
    ("verify_closed", "voter/verify.html", {"election": VERIFY_CLOSED_INFO}),
    ("verify_unavailable", "voter/verify.html", {"election": None}),
    ("error_page", "base.html", {"page_error": "Reload the page and try again."}),
    # The stale review, vote and logout forms (app/voter/routes.py) render this exact context.
    ("stale_form_page", "base.html", {"page_error": "This page is out of date.", "start_again_link": True}),
]

ENTRY_CASES = [
    ("voter_login", "voter/login.html", {"csrf_token": CSRF}),
    ("voter_login_error", "voter/login.html", {"csrf_token": CSRF, "error_message": LOGIN_ERROR}),
    ("not_open", "voter/not_open.html", {}),
    ("not_open_scheduled", "voter/not_open.html", {"scheduled_opens_at": "2026-11-09 09:00:00"}),
    ("admin_login", "admin/login.html", {"csrf_token": CSRF}),
    ("admin_login_error", "admin/login.html", {"csrf_token": CSRF,
                                               "error_message": "Invalid administrator credentials."}),
]


def render_cases(app, cases):
    """Render each case with the app's current template loader; returns {name: html}."""
    from flask import render_template
    out = {}
    with app.test_request_context("/"):
        for name, template, context in cases:
            out[name] = render_template(template, **context)
    return out
