"""The close card tells the truth: the button closes only after the closing time plus the time per voter."""
import re

import psycopg

from tests.helpers import OWNER_URL, force_open_election
from tests.test_admin_routes import app, client, login_admin  # noqa: F401 (fixtures)
from tests.test_t275_plain_admin_language import jargon_hits


def _card(html):
    return re.search(r'<div class="card card-warning">\s*<h2>(Close the Election[^<]*)</h2>(.*?)\n</div>', html, re.S)


def _open_page(client, app):  # noqa: F811
    _, th = login_admin(client, app, step_up=True)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        force_open_election(cur)
    return th, client.get("/admin/election").get_data(as_text=True)


def test_close_card_says_it_cannot_end_voting_early(client, app):  # noqa: F811
    _, html = _open_page(client, app)
    m = _card(html)
    assert m, "close card missing"
    title, body = m.group(1), m.group(2)
    assert title == "Close the Election If It Did Not Close by Itself"
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))
    assert "This cannot end voting early." in text
    assert "The election closes by itself. Press this only if it did not." in text
    assert 'It works only after the "Closes by itself" time above.' in text
    assert "You cannot undo it." in text
    assert "<th scope=\"row\">Closes by itself:</th>" in html  # the row the card points to
    for old in ("Close the Election Early", "emergency", "closing early", "Use this only in an emergency"):
        assert old not in html, old
    assert not jargon_hits(re.sub(r"<[^>]+>", " ", body))


def test_close_card_form_is_unchanged(client, app):  # noqa: F811
    _, html = _open_page(client, app)
    form = re.search(r'<form method="POST" action="/admin/election/close" class="form-standard">(.*?)</form>', html, re.S).group(1)
    assert 'name="csrf_token"' in form and 'name="reason"' in form and 'name="totp"' in form
    assert '<button type="submit" class="btn btn-danger">Close Election</button>' in form
    assert '<label for="close_reason">Reason for closing</label>' in form


def test_what_the_card_promises_is_what_the_route_does(client, app):  # noqa: F811
    th, _ = _open_page(client, app)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{th.hex()}")
    res = client.post("/admin/election/close", data={"csrf_token": csrf, "reason": "Too soon"})
    page = res.get_data(as_text=True)
    assert "The election was not closed: it is too early for this." in page, re.findall(r'class="alert[^>]*>(.*?)<', page, re.S)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT status FROM election").fetchone()[0] == "open"
