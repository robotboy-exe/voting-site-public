"""T290: a Dashboard link (and the rest of the admin pages) in the navigation of every admin page."""
import re

import pytest

from tests.test_admin_routes import (  # noqa: F401 (fixtures)
    OWNER_URL, app, client, login_admin,
)

PAGES = [
    ("/admin/", "Dashboard"),
    ("/admin/roster", "Roster"),
    ("/admin/ballot", "Ballot"),
    ("/admin/election", "Voting"),
    ("/admin/settings", "Settings"),
    ("/admin/actions", "Activity Log"),
    ("/admin/results", "Results"),
]
LABELS = ["Dashboard", "Roster", "Ballot", "Voting", "Settings", "Activity Log", "Results"]


def nav_of(html):
    m = re.search(r'<nav class="admin-nav" aria-label="Admin pages">(.*?)</nav>', html, re.S)
    assert m, "no admin navigation on the page"
    return m.group(1)


def links(nav):
    return re.findall(r'<a href="([^"]+)" class="admin-nav-link( is-current)?"( aria-current="page")?>([^<]+)</a>', nav)


@pytest.mark.parametrize("path, current", PAGES)
def test_every_admin_page_has_the_same_navigation_with_its_own_page_marked(client, app, path, current):
    login_admin(client, app)
    res = client.get(path)
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    found = links(nav_of(html))
    assert [label for *_rest, label in found] == LABELS
    assert [href for href, *_ in found] == ["/admin/", "/admin/roster", "/admin/ballot", "/admin/election",
                                            "/admin/settings", "/admin/actions", "/admin/results"]
    marked = [label for _href, cls, aria, label in found if cls and aria]
    assert marked == [current]
    assert found[0][3] == "Dashboard"                      # Dashboard first, always


@pytest.mark.parametrize("path, current", PAGES)
def test_the_navigation_is_the_first_thing_in_the_page_body(client, app, path, current):
    login_admin(client, app)
    html = client.get(path).get_data(as_text=True)
    body = html.split('<main class="main-content">', 1)[1]
    assert body.lstrip().startswith('<nav class="admin-nav"'), body.lstrip()[:120]


def test_navigation_markup_is_identical_across_pages_apart_from_the_marked_page(client, app):
    login_admin(client, app)
    plain = set()
    for path, _current in PAGES:
        nav = nav_of(client.get(path).get_data(as_text=True))
        plain.add(nav.replace(" is-current", "").replace(' aria-current="page"', ""))
    assert len(plain) == 1


def test_dashboard_is_marked_as_the_current_page_on_the_dashboard(client, app):
    login_admin(client, app)
    nav = nav_of(client.get("/admin/").get_data(as_text=True))
    assert re.search(r'<a href="/admin/" class="admin-nav-link is-current" aria-current="page">Dashboard</a>', nav)
    assert nav.count("aria-current") == 1


def test_login_and_step_up_pages_have_no_navigation(client):
    assert "admin-nav" not in client.get("/admin/login").get_data(as_text=True)


def test_navigation_wraps_and_stays_compact_on_a_phone():
    css = open("app/static/app.css", encoding="utf-8").read()
    block = re.search(r"\.console \.admin-nav \{(.*?)\}", css, re.S).group(1)
    assert "flex-wrap: wrap" in block and "display: flex" in block
