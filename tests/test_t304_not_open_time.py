import re

import psycopg

from app.security import hash_token
from tests.test_voter_routes import OWNER_URL, app_client, reset_dev_db  # noqa: F401


SCHEDULED = "2030-03-04 08:15:00+01"
READABLE = "Mon 4 Mar 2030, 08:15"


def set_schedule():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("UPDATE election SET scheduled_opens_at = %s;", (SCHEDULED,))


def login_csrf(client, app):
    page = client.get("/")
    cookie = next(c for c in page.headers.getlist("Set-Cookie") if "login_csrf=" in c)
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    return app.csrf_manager.generate_token(f"login_form_{value}")


def assert_readable_schedule(response, label):
    html = response.get_data(as_text=True)
    assert response.status_code == 200, label
    assert READABLE in html, label
    assert "2030-03-04" not in html and "+01" not in html, label


def test_all_three_not_open_paths_show_the_readable_scheduled_time(app_client):
    client, app = app_client
    reset_dev_db()
    set_schedule()

    # voter_login -> polls_not_open
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
        matric = cur.fetchone()[0]
    response = client.post(
        "/login",
        data={"csrf_token": login_csrf(client, app), "matric_number": matric},
    )
    assert_readable_schedule(response, "login refusal")

    # voter_ballot -> polls_not_open for an otherwise valid active session
    raw_token = "t304-active-draft-session"
    token_hash = hash_token(raw_token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM voter ORDER BY matric_number LIMIT 1;")
        voter_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO voter_session (voter_id, token_hash, state, mode, issued_at, expires_at) "
            "VALUES (%s, %s, 'active', 'voting', clock_timestamp(), clock_timestamp() + interval '20 minutes');",
            (voter_id, token_hash),
        )
    client.set_cookie("v_session", raw_token)
    assert_readable_schedule(client.get("/ballot"), "ballot refusal")

    # Direct informational route.
    assert_readable_schedule(client.get("/not-open"), "direct route")

    template = open("app/templates/voter/not_open.html", encoding="utf-8").read()
    assert re.search(r"scheduled_opens_at\s*\|\s*readable_time", template)
