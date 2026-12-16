"""Stale review, vote and logout forms: the 400 page says "This page is out of date." and links to "/".

Reloading a stale form resends it and fails again, so these three pages carry one plain "Start again" link
to the site root, which always recovers (a fresh ballot, or the recorded-vote page). The link appears on
those three pages only: never on login errors, ballot errors, the shared error handlers or any admin page.
"""
import re
from pathlib import Path

import psycopg
from werkzeug.exceptions import BadRequest

from helpers import force_close_election
from tests.test_admin_routes import app, client, login_admin  # noqa: F401 (fixtures)
from tests.test_t315_voter_timeouts import _login, _open_and_matric
from tests.test_voter_routes import OWNER_URL

MESSAGE = "This page is out of date."
LINK = '<a class="btn" href="/">Start again</a>'
STALE_BLOCK = f'<div class="alert alert-error" role="alert">{MESSAGE}</div>{LINK}'


def _assert_stale_page(resp):
    page = resp.get_data(as_text=True)
    assert resp.status_code == 400
    assert page.count(STALE_BLOCK) == 1
    assert page.count("Start again") == 1 and page.count("<a ") == 1
    anchor = re.search(r"<a ([^>]*)>([^<]*)</a>", page)
    assert anchor.group(2) == "Start again"                     # accessible name
    assert re.findall(r'(\w[\w-]*)="', anchor.group(1)) == ["class", "href"]  # no target, script or style
    assert 'href="/"' in anchor.group(1)
    assert "Reload" not in page and "log in" not in page.lower()


def _assert_no_link(resp, where):
    if not resp.mimetype.startswith("text/"):
        return  # images and icons
    page = resp.get_data(as_text=True)
    assert "Start again" not in page, where
    assert LINK not in page, where


def _voter(app, client):  # noqa: F811
    matric = _open_and_matric()
    _login(client, app, matric)
    return matric


def _close():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur)


# ---------------------------------------------------------------------------
# The three stale-form pages
# ---------------------------------------------------------------------------

def test_stale_review_form_shows_message_and_start_again_link(app, client):  # noqa: F811
    _voter(app, client)
    _assert_stale_page(client.post("/review", data={"csrf_token": "stale"}))


def test_stale_vote_form_shows_message_and_start_again_link(app, client):  # noqa: F811
    _voter(app, client)
    _assert_stale_page(client.post("/vote", data={"csrf_token": "stale"}))


def test_stale_logout_form_shows_message_and_start_again_link(app, client):  # noqa: F811
    _voter(app, client)
    _assert_stale_page(client.post("/logout", data={"csrf_token": "stale"}))
    # The session was kept, so following the link reaches the ballot.
    assert client.get("/").headers["Location"] == "/ballot"


def test_start_again_target_is_the_site_root(app, client):  # noqa: F811
    _voter(app, client)
    page = client.post("/vote", data={}).get_data(as_text=True)
    assert re.findall(r'<a [^>]*href="([^"]*)"[^>]*>Start again</a>', page) == ["/"]


def test_only_the_three_stale_routes_pass_the_link():
    routes = Path("app/voter/routes.py").read_text(encoding="utf-8")
    assert routes.count("start_again_link=True") == 3
    for path in Path("app").rglob("*.py"):
        if path.name != "routes.py" or "voter" not in path.parts:
            assert "start_again_link" not in path.read_text(encoding="utf-8"), path
    for path in Path("app/templates").rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert ("Start again" in text) == (path.name == "base.html" and path.parent.name == "templates"), path


# ---------------------------------------------------------------------------
# Absent everywhere else
# ---------------------------------------------------------------------------

def test_no_link_on_login_errors(app, client):  # noqa: F811
    _open_and_matric()
    assert client.get("/").status_code == 200
    cookie = client.get_cookie("login_csrf").value
    csrf = app.csrf_manager.generate_token(f"login_form_{cookie}")
    _assert_no_link(client.post("/login", data={"csrf_token": csrf, "matric_number": "NO/SUCH"}), "wrong matric")
    _assert_no_link(client.post("/login", data={"csrf_token": "stale", "matric_number": "NO/SUCH"}), "stale login")
    _assert_no_link(client.post("/admin/login", data={"csrf_token": "stale", "password": "x", "totp": "0"}),
                    "stale admin login")


def test_no_link_on_ballot_errors(app, client):  # noqa: F811
    _voter(app, client)
    ballot = client.get("/ballot").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', ballot).group(1)
    missing = client.post("/review", data={"csrf_token": csrf})
    assert missing.status_code == 200 and "Missing:" in missing.get_data(as_text=True)
    _assert_no_link(missing, "missing choice")
    fields = dict(re.findall(r'name="(choice_[^"]+)" value="([^"]+)"', ballot))
    bogus = {k: "00000000-0000-0000-0000-000000000000" for k in fields}
    invalid = client.post("/vote", data={"csrf_token": csrf, **bogus})
    assert "Each position needs one candidate" in invalid.get_data(as_text=True)
    _assert_no_link(invalid, "invalid selection")


def test_no_link_on_shared_handlers(app, client):  # noqa: F811
    @app.route("/_test_bad_request")
    def _bad():
        raise BadRequest()

    @app.route("/_test_boom")
    def _boom():
        raise RuntimeError("synthetic")

    for path, method, status in (("/_test_bad_request", "get", 400), ("/no/such/page", "get", 404),
                                 ("/verify", "post", 405), ("/_test_boom", "get", 500),
                                 ("/admin/no/such", "get", 404)):
        resp = getattr(client, method)(path)
        assert resp.status_code == status, path
        _assert_no_link(resp, path)


def test_no_link_on_any_voter_or_admin_page_open_or_closed(app, client):  # noqa: F811
    _voter(app, client)
    admin = app.test_client()
    login_admin(admin, app)
    get_rules = [r for r in app.url_map.iter_rules() if "GET" in r.methods and not r.arguments
                 and r.endpoint != "static" and not r.rule.startswith("/_test")]
    post_rules = [r for r in app.url_map.iter_rules() if "POST" in r.methods and not r.arguments
                  and r.rule.startswith("/admin") and r.rule not in ("/admin/logout", "/admin/login")]
    assert len([r for r in get_rules if r.rule.startswith("/admin")]) >= 8
    for state in ("open", "closed"):
        if state == "closed":
            _close()
            login_admin(admin, app)
        assert admin.get("/admin/").status_code == 200 and admin.get("/admin/results").status_code == 200
        for rule in get_rules:
            c = admin if rule.rule.startswith("/admin") else client
            _assert_no_link(c.get(rule.rule), f"{state} GET {rule.rule}")
        for rule in post_rules:
            # A forged token: every admin form is refused before any write, with its own page.
            _assert_no_link(admin.post(rule.rule, data={"csrf_token": "forged"}), f"{state} POST {rule.rule}")
