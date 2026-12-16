"""Admin status badges: settings and lifecycle pages use the same badge classes and wording as the dashboard."""
import re

import psycopg

from tests.helpers import force_close_election, force_open_election
from tests.test_admin_routes import OWNER_URL, app, client, login_admin  # noqa: F401 (fixtures)

DRAFT = '<span class="badge badge-warning">Draft</span>'
OPEN = '<span class="badge badge-success">Open</span>'
CLOSED = '<span class="badge badge-secondary">Closed</span>'
LOCKED = '<span class="badge badge-success">Frozen</span>'
UNLOCKED = '<span class="badge badge-warning">Not frozen</span>'


def _status_cell(html):
    return re.search(r'<th scope="row">Election Status:</th>\s*<td>(.*?)</td>', html, re.S).group(1)


def _row(html, label):
    return re.search(r'<th scope="row">%s</th>\s*<td>(.*?)</td>' % re.escape(label), html, re.S).group(1)


def _set_state(state):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            if state == "open":
                force_open_election(cur)
            elif state == "closed":
                force_close_election(cur)  # from open


def _check_status(client, state, badge):
    for path in ("/admin/", "/admin/election", "/admin/settings"):
        cell = _status_cell(client.get(path).get_data(as_text=True))
        assert badge in cell, (state, path, cell)
        assert "Voting Active" not in cell, (state, path, cell)


def test_settings_status_badge_matches_dashboard_in_every_state(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    _check_status(client, "draft", DRAFT)
    assert "Settings can still be changed." in client.get("/admin/settings").get_data(as_text=True)
    _set_state("open")
    _check_status(client, "open", OPEN)
    _set_state("closed")
    _check_status(client, "closed", CLOSED)
    cell = _status_cell(client.get("/admin/settings").get_data(as_text=True))
    assert "badge-success" not in cell and "Settings are fixed." in cell


def test_lifecycle_locked_values_are_badges_when_not_locked(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    html = client.get("/admin/election").get_data(as_text=True)
    assert _row(html, "Roster:") == UNLOCKED
    assert _row(html, "Ballot Status:") == UNLOCKED


def test_lifecycle_locked_values_are_badges_when_locked(client, app):  # noqa: F811
    login_admin(client, app, step_up=False)
    _set_state("open")
    html = client.get("/admin/election").get_data(as_text=True)
    assert _row(html, "Roster:") == LOCKED
    assert _row(html, "Ballot Status:") == LOCKED
    assert "Not frozen" not in html
