"""T296 (M1): a failed page-token check writes nothing and hands out nothing.

contracts/http-admin.md: "Missing or invalid token returns 400 with no database write." The routes that renew an
expired page (ballot save, picture upload, picture delete) used to call `admin_touch` (a write) and hand out a fresh
token for EVERY kind of failure. Now only a token whose signature and context are valid and whose age alone failed
(`SignatureExpired`) renews the page, and then the session is checked with the read-only `admin_status`.
"""
import re
from unittest import mock

import psycopg
import pytest

from tests.test_candidate_images import OWNER_URL, _admin_token, web  # noqa: F401
from tests.test_t276_ballot_editor import _csrf, editor_fields

ROUTES = ["/admin/ballot", "/admin/ballot/picture", "/admin/ballot/picture/delete"]


def last_seen(th):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute("SELECT last_seen_at FROM admin_session WHERE token_hash = %s", (th,)).fetchone()[0]


def old_token(app, th, ctx=None, seconds=7200):
    real = __import__("time").time()
    with mock.patch("itsdangerous.timed.time.time", return_value=real - seconds):
        return app.csrf_manager.generate_token(ctx or f"admin_ballot_{th.hex()}")


def post(app, client, th, route, token):
    """POST the route with `token` as the page token (None leaves the field out)."""
    data = editor_fields(app, th, [("Chair", False, [("Alice", "", ""), ("Bola", "", "")])]) if route == "/admin/ballot" else {}
    if route == "/admin/ballot/picture/delete":
        data = {"sha256": "0" * 64}
    data = dict(data) if not hasattr(data, "setlist") else data
    if hasattr(data, "setlist"):
        data.setlist("csrf_token", [token] if token is not None else [])
        if token is None:
            data.pop("csrf_token", None)
    elif token is not None:
        data["csrf_token"] = token
    return client.post(route, data=data, content_type="multipart/form-data" if route != "/admin/ballot" else None)


def assert_plain_refusal(res):
    """The old plain 400 (base page; it shows no message, as before): no token, no JSON, no renewed editor."""
    page = res.get_data(as_text=True)
    assert res.status_code == 400
    assert "data-csrf" not in page and "csrf_token" not in page and "csrf_expired" not in page   # no token handed out
    assert 'id="ballot-editor"' not in page                                                     # not the renewed page
    assert "application/json" not in res.headers.get("Content-Type", "")


@pytest.mark.parametrize("route", ROUTES)
def test_forged_token_gets_the_plain_400_and_no_database_write(web, route):
    app, client, static = web
    th = _admin_token(app, client)
    before = last_seen(th)
    good = _csrf(app, th)
    forged = good[:-4] + ("AAAA" if not good.endswith("AAAA") else "BBBB")
    res = post(app, client, th, route, forged)
    assert_plain_refusal(res)
    assert last_seen(th) == before


@pytest.mark.parametrize("route", ROUTES)
def test_missing_token_gets_the_plain_400_and_no_database_write(web, route):
    app, client, static = web
    th = _admin_token(app, client)
    before = last_seen(th)
    res = post(app, client, th, route, None)
    assert_plain_refusal(res)
    assert last_seen(th) == before


@pytest.mark.parametrize("route", ROUTES)
def test_token_for_another_context_gets_the_plain_400_and_no_database_write(web, route):
    app, client, static = web
    th = _admin_token(app, client)
    before = last_seen(th)
    for ctx in (f"admin_roster_{th.hex()}", f"admin_ballot_{'0' * 64}"):        # another page, and another session
        res = post(app, client, th, route, app.csrf_manager.generate_token(ctx))
        assert_plain_refusal(res)
    # a signature that is valid but old AND for another context is not a renewable page either
    res = post(app, client, th, route, old_token(app, th, ctx=f"admin_roster_{th.hex()}"))
    assert_plain_refusal(res)
    assert last_seen(th) == before


def test_expired_page_token_renews_the_ballot_page_keeps_the_edits_and_reads_the_session_without_a_write(web):
    app, client, static = web
    th = _admin_token(app, client)
    before = last_seen(th)
    res = post(app, client, th, "/admin/ballot", old_token(app, th))
    page = res.get_data(as_text=True)
    assert res.status_code == 400 and "open too long" in page and 'value="Alice"' in page
    fresh = re.search(r'id="ballot-editor"[^>]*data-csrf="([^"]+)"', page).group(1)
    assert app.csrf_manager.validate_token(fresh, f"admin_ballot_{th.hex()}")
    assert last_seen(th) == before                      # the session was read with admin_status, not touched


@pytest.mark.parametrize("route", ["/admin/ballot/picture", "/admin/ballot/picture/delete"])
def test_expired_page_token_on_a_picture_call_renews_in_json_without_a_write(web, route):
    app, client, static = web
    th = _admin_token(app, client)
    before = last_seen(th)
    res = post(app, client, th, route, old_token(app, th))
    body = res.get_json()
    assert res.status_code == 400 and body["csrf_expired"] is True
    assert app.csrf_manager.validate_token(body["csrf_token"], f"admin_ballot_{th.hex()}")
    assert last_seen(th) == before


@pytest.mark.parametrize("route", ROUTES)
def test_expired_token_with_a_session_that_has_ended_signs_out_and_hands_out_no_token(web, route):
    app, client, static = web
    th = _admin_token(app, client)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("DELETE FROM admin_session WHERE token_hash = %s", (th,))
    res = post(app, client, th, route, old_token(app, th))
    page = res.get_data(as_text=True)
    assert res.status_code in (303, 401)
    assert "csrf_token" not in page and "data-csrf" not in page
