import psycopg

from app.security import hash_token
from tests.test_voter_routes import OWNER_URL, VOTER_URL, app_client, reset_dev_db


def _open_and_matric():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            from helpers import force_open_election

            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number DESC LIMIT 1;")
            return cur.fetchone()[0]


def _login(client, app, matric):
    assert client.get("/").status_code == 200
    cookie = client.get_cookie("login_csrf").value
    csrf = app.csrf_manager.generate_token(f"login_form_{cookie}")
    resp = client.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/ballot"
    return resp


def test_login_keeps_absolute_expiry_and_ballot_shows_countdown(app_client):
    client, app = app_client
    matric = _open_and_matric()

    resp = _login(client, app, matric)
    set_cookie = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_meta=")][0]
    assert "HttpOnly" in set_cookie and "Secure" in set_cookie and "SameSite=Lax" in set_cookie

    with client.session_transaction() as sess:
        expiry = sess.get("voter_expires_at")
    assert expiry

    ballot = client.get("/ballot")
    assert ballot.status_code == 200
    assert f'data-expires-at="{expiry}"'.encode() in ballot.data
    assert b'id="voting-timer-warning"' in ballot.data
    assert b"About 2 minutes left. Send your vote." in ballot.data
    assert b"/static/ballot-timer.js" in ballot.data
    assert b"<script>" not in ballot.data


def test_expired_session_returns_plain_notice_once(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)

    with client.session_transaction() as sess:
        sess["voter_expires_at"] = "2000-01-01T00:00:00+00:00"
    client.set_cookie("v_session", "not-a-real-session-token")

    resp = client.get("/ballot", follow_redirects=True)
    assert resp.status_code == 200
    assert b"Your time ran out. Log in again." in resp.data
    assert b"Voter Login" in resp.data
    assert matric.encode() not in resp.data
    assert b"not-a-real-session-token" not in resp.data

    again = client.get("/")
    assert b"Your time ran out. Log in again." not in again.data


def test_unexpired_invalid_session_returns_without_timeout_notice(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)

    with client.session_transaction() as sess:
        sess["voter_expires_at"] = "2999-01-01T00:00:00+00:00"
    client.set_cookie("v_session", "not-a-real-session-token")

    resp = client.get("/ballot", follow_redirects=True)
    assert resp.status_code == 200
    assert b"Voter Login" in resp.data
    assert b"Your time ran out. Log in again." not in resp.data


def test_stale_login_form_gets_plain_message_and_usable_form(app_client):
    client, app = app_client
    matric = _open_and_matric()

    resp = client.post("/login", data={"csrf_token": "stale-token", "matric_number": matric})
    assert resp.status_code == 400
    assert b"This page was out of date. Enter your matric number again." in resp.data
    assert b"Voter Login" in resp.data
    assert b'name="csrf_token"' in resp.data
    assert matric.encode() not in resp.data

    cookie = client.get_cookie("login_csrf").value
    csrf = app.csrf_manager.generate_token(f"login_form_{cookie}")
    retry = client.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    assert retry.status_code == 303
    assert retry.headers["Location"] == "/ballot"


def test_stale_admin_login_form_gets_plain_message_and_usable_form(app_client):
    client, app = app_client

    resp = client.post("/admin/login", data={"csrf_token": "stale-token", "password": "x", "totp": "000000"})
    assert resp.status_code == 400
    assert b"<h2>Administrator Login</h2>" in resp.data
    assert b"This page is out of date. Reload it and try again." in resp.data
    assert b'name="csrf_token"' in resp.data


def test_database_expiry_still_rejects_a_late_save_without_writes(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)
    token_hash = hash_token(client.get_cookie("v_session").value)

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (token_hash,))
            ballot = cur.fetchone()[0]
    form = {"csrf_token": app.csrf_manager.generate_token(token_hash.hex())}
    for position in ballot["positions"]:
        form[f"choice_{position['id']}"] = position["choices"][0]["id"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE voter_session SET expires_at = clock_timestamp() - interval '1 second' WHERE token_hash = %s;",
                (token_hash,),
            )

    resp = client.post("/vote", data=form)
    assert resp.status_code == 303
    assert resp.headers["Location"] in ("/", "/?reason=expired")
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE matric_number = %s;", (matric,))
            assert cur.fetchone()[0] is False
            cur.execute("SELECT count(*) FROM selection;")
            assert cur.fetchone()[0] == 0


def test_timer_script_uses_absolute_expiry_and_no_dialog(app_client):
    client, app = app_client
    matric = _open_and_matric()
    _login(client, app, matric)

    with client.session_transaction() as sess:
        expiry = sess.get("voter_expires_at")
    assert expiry

    ballot = client.get("/ballot")
    assert ballot.status_code == 200
    assert f'data-expires-at="{expiry}"'.encode() in ballot.data
    script = client.get("/static/ballot-timer.js")
    assert script.status_code == 200
    body = script.data
    assert b"window.location.replace(\"/?reason=expired\")" in body
    assert b"warningSeconds = 120" in body
    assert b"alert(" not in body and b"confirm(" not in body
