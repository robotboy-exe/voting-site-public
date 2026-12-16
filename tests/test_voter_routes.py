import json
import re
import pytest
import psycopg
from helpers import force_open_election
from app import create_app
from app.config import Config
from app.security import (
    generate_session_token,
    hash_token,
)

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


@pytest.fixture
def app_client():
    cfg = Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL,
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        max_pool_conn=2,
        min_pool_conn=1,
    )
    app = create_app(cfg)
    return app.test_client(), app


def reset_dev_db():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def test_voter_routes_full_flow(app_client):
    client, app = app_client
    reset_dev_db()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    # 1. GET / login page
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Voter Login" in resp.data

    # Extract CSRF token from page HTML or use cookie-bound token
    cookies = resp.headers.getlist("Set-Cookie")
    csrf_cookie = [c for c in cookies if "login_csrf=" in c][0]
    csrf_cookie_val = csrf_cookie.split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie_val}")

    # 2. POST /login with wrong credentials
    resp = client.post("/login", data={
        "csrf_token": csrf,
        "matric_number": "UNKNOWN/MATRIC",
    })
    assert resp.status_code == 200
    assert b"Matric number not valid" in resp.data
    assert b"That matriculation number" not in resp.data

    # Re-extract or reuse cookie-bound CSRF token
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie_val}")

    # 3. POST /login with correct credentials
    resp = client.post("/login", data={
        "csrf_token": csrf,
        "matric_number": matric,
    })
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/ballot"
    assert "v_session" in resp.headers.get("Set-Cookie", "")

    # Extract session cookie
    cookies = resp.headers.getlist("Set-Cookie")
    session_cookie = [c for c in cookies if "v_session=" in c][0]
    cookie_val = session_cookie.split(";")[0].split("=")[1]
    client.set_cookie("v_session", cookie_val)

    # 4. GET /ballot
    resp = client.get("/ballot")
    assert resp.status_code == 200
    assert b"President" in resp.data
    assert b"Vice President" in resp.data
    assert b"Choose one candidate." in resp.data
    assert b"Select exactly one candidate" not in resp.data
    assert b"Abstain" not in resp.data
    assert b"Unopposed" not in resp.data

    # Fetch positions from database to build valid form payload
    tok_hash = hash_token(cookie_val)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]

    assert all(len(pos["choices"]) == 2 for pos in ballot["positions"])
    assert all(
        choice["is_abstain"] is False
        for pos in ballot["positions"]
        for choice in pos["choices"]
    )

    csrf_vote = app.csrf_manager.generate_token(tok_hash.hex())
    form_data = {"csrf_token": csrf_vote}
    for pos in ballot["positions"]:
        form_data[f"choice_{pos['id']}"] = pos["choices"][0]["id"]

    # 5. POST /vote
    resp = client.post("/vote", data=form_data)
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/done"
    with client.session_transaction() as sess:
        assert "voter_expires_at" not in sess

    # 6. GET /done
    resp = client.get("/done")
    assert resp.status_code == 200
    assert b"<h2>Vote Recorded</h2>" in resp.data
    assert b"Vote Recorded Successfully" not in resp.data
    assert b"Successfully" not in resp.data
    assert b"Registered Voters:" not in resp.data
    assert b"Ballots Cast:" not in resp.data
    assert b"Turnout:" not in resp.data


def test_voter_auth_and_session_protections(app_client):
    client, app = app_client
    reset_dev_db()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 2;")
            rows = cur.fetchall()
            voter1_id, matric1 = rows[0]
            voter2_id, matric2 = rows[1]

    # A. Unauthenticated / not logged in
    resp = client.get("/ballot")
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/"

    resp = client.get("/done")
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/"

    # B. Missing CSRF or cross-browser replay rejection (T103)
    resp = client.get("/")
    assert resp.status_code == 200
    cookies = resp.headers.getlist("Set-Cookie")
    csrf_cookie = [c for c in cookies if "login_csrf=" in c][0]
    cookie_val = csrf_cookie.split(";")[0].split("=")[1]
    valid_csrf = app.csrf_manager.generate_token(f"login_form_{cookie_val}")

    # Missing CSRF
    resp_no_csrf = client.post("/login", data={
        "matric_number": matric1,
    })
    assert resp_no_csrf.status_code == 400

    # Cross-browser replay: valid CSRF token bound to cookie A used without cookie or with cookie B
    client2 = app.test_client()
    resp_replay = client2.post("/login", data={
        "csrf_token": valid_csrf,
        "matric_number": matric1,
    })
    assert resp_replay.status_code == 400

    # C. Double login voiding the first session
    # First login with voter1
    resp1 = client.post("/login", data={
        "csrf_token": valid_csrf,
        "matric_number": matric1,
    })
    assert resp1.status_code == 303
    sess1_cookies = resp1.headers.getlist("Set-Cookie")
    sess1_val = [c for c in sess1_cookies if "v_session=" in c][0].split(";")[0].split("=")[1]

    # Second login with voter1 on client2
    assert client2.get_cookie("login_csrf") is not None
    c2_csrf_cookie = client2.get_cookie("login_csrf").value
    c2_csrf = app.csrf_manager.generate_token(f"login_form_{c2_csrf_cookie}")
    resp2 = client2.post("/login", data={
        "csrf_token": c2_csrf,
        "matric_number": matric1,
    })
    assert resp2.status_code == 303
    sess2_val = [c for c in resp2.headers.getlist("Set-Cookie") if "v_session=" in c][0].split(";")[0].split("=")[1]
    assert sess1_val != sess2_val

    # First session is now void: access to /ballot must redirect to /
    client.set_cookie("v_session", sess1_val)
    resp_sess1 = client.get("/ballot")
    assert resp_sess1.status_code == 303
    assert resp_sess1.headers["Location"] == "/"

    # Second session works
    client2.set_cookie("v_session", sess2_val)
    resp_sess2 = client2.get("/ballot")
    assert resp_sess2.status_code == 200

    # D. Logout route POST /logout (T027)
    tok2_hash = hash_token(sess2_val)
    logout_csrf = app.csrf_manager.generate_token(tok2_hash.hex())
    resp_logout = client2.post("/logout", data={"csrf_token": logout_csrf})
    assert resp_logout.status_code == 303
    assert resp_logout.headers["Location"] == "/"

    # After logout, session is void
    resp_post_logout = client2.get("/ballot")
    assert resp_post_logout.status_code == 303
    assert resp_post_logout.headers["Location"] == "/"


def test_voter_invalid_ballot_derives_titles_and_session_reusable(app_client):
    client, app = app_client
    reset_dev_db()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    # Log in
    resp = client.get("/")
    csrf_cookie = [c for c in resp.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    resp = client.post("/login", data={
        "csrf_token": csrf,
        "matric_number": matric,
    })
    sess_val = [c for c in resp.headers.getlist("Set-Cookie") if "v_session=" in c][0].split(";")[0].split("=")[1]
    client.set_cookie("v_session", sess_val)

    # Fetch ballot
    tok_hash = hash_token(sess_val)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]

    positions = ballot["positions"]
    pos0 = positions[0]
    pos1 = positions[1]

    csrf_vote = app.csrf_manager.generate_token(tok_hash.hex())

    # Submit ballot missing pos1 and remaining positions (T104)
    form_data = {
        "csrf_token": csrf_vote,
        f"choice_{pos0['id']}": pos0["choices"][0]["id"]
    }
    resp = client.post("/vote", data=form_data)
    assert resp.status_code == 200
    # Must name missing position titles without exposing choice IDs in error message or log
    assert pos1["title"].encode("utf-8") in resp.data
    assert b"Check your choices for:" in resp.data
    assert b"Vice President" in resp.data

    # Confirm voter flag is unchanged in database
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] is False

    # Now valid submit succeeds with the same session covering all positions
    csrf_vote2 = app.csrf_manager.generate_token(tok_hash.hex())
    form_data_valid = {"csrf_token": csrf_vote2}
    for p in positions:
        form_data_valid[f"choice_{p['id']}"] = p["choices"][0]["id"]

    resp_valid = client.post("/vote", data=form_data_valid)
    assert resp_valid.status_code == 303
    assert resp_valid.headers["Location"] == "/done"

    # Confirm voter flag flipped to true
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] is True


def test_voter_already_voted_view_has_no_counts(app_client):
    client, app = app_client
    reset_dev_db()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    # Log in and cast vote
    resp = client.get("/")
    csrf_cookie = [c for c in resp.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    resp = client.post("/login", data={
        "csrf_token": csrf,
        "matric_number": matric,
    })
    sess_val = [c for c in resp.headers.getlist("Set-Cookie") if "v_session=" in c][0].split(";")[0].split("=")[1]
    client.set_cookie("v_session", sess_val)

    tok_hash = hash_token(sess_val)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]

    csrf_vote = app.csrf_manager.generate_token(tok_hash.hex())
    form_data = {"csrf_token": csrf_vote}
    for pos in ballot["positions"]:
        form_data[f"choice_{pos['id']}"] = pos["choices"][0]["id"]
    resp_vote = client.post("/vote", data=form_data)
    assert resp_vote.status_code == 303
    assert resp_vote.headers["Location"] == "/done"

    # Check /done is count-free.
    resp_done = client.get("/done")
    assert resp_done.status_code == 200
    assert b"Registered Voters:" not in resp_done.data
    assert b"Ballots Cast:" not in resp_done.data
    assert b"Turnout:" not in resp_done.data

    # Repeat login with same matric: returns the count-free already_voted page
    client2 = app.test_client()
    resp_login_page = client2.get("/")
    csrf_cookie2 = [c for c in resp_login_page.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    csrf2 = app.csrf_manager.generate_token(f"login_form_{csrf_cookie2}")
    resp_rep_login = client2.post("/login", data={
        "csrf_token": csrf2,
        "matric_number": matric,
    })
    assert resp_rep_login.status_code == 200
    assert b"Vote Already Recorded" in resp_rep_login.data
    assert b"Your vote is already recorded" in resp_rep_login.data
    assert b"Registered Voters:" not in resp_rep_login.data
    assert b"Ballots Cast:" not in resp_rep_login.data
    assert b"Turnout:" not in resp_rep_login.data
    # Zero voter choices on already_voted page
    for pos in ballot["positions"]:
        for c in pos["choices"]:
            assert c["label"].encode("utf-8") not in resp_rep_login.data

    # Seeded leak checks: no secrets or matric in HTML body or response headers
    assert matric.encode("utf-8") not in resp_rep_login.data
    assert sess_val.encode("utf-8") not in resp_rep_login.data


def test_voter_e2e_lifecycle_submission_and_second_vote_refusal(app_client):
    """End-to-end voter flow through the web application:

    1. Seeded election opened through the gate.
    2. Voter logs in with matric via GET / and POST /login.
    3. Load /ballot, review choices client-side, submit once via POST /vote.
    4. Land on a count-free /done confirmation.
    5. Confirm the session is marked complete and a second vote is refused.
    """
    client, app = app_client
    reset_dev_db()

    # 1. Seeded election opened through the gate
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    # 2. Voter loads login page and logs in
    resp_get = client.get("/")
    assert resp_get.status_code == 200
    assert b"Voter Login" in resp_get.data
    assert b"Turnout" not in resp_get.data

    csrf_cookie = [c for c in resp_get.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")

    resp_login = client.post("/login", data={
        "csrf_token": csrf,
        "matric_number": matric,
    })
    assert resp_login.status_code == 303
    assert resp_login.headers["Location"] == "/ballot"

    v_cookie = [c for c in resp_login.headers.getlist("Set-Cookie") if "v_session=" in c][0].split(";")[0].split("=")[1]
    client.set_cookie("v_session", v_cookie)

    # 3. Load /ballot
    resp_ballot = client.get("/ballot")
    assert resp_ballot.status_code == 200
    assert b"<title>Ballot &bull;" in resp_ballot.data
    assert b"Official Ballot" not in resp_ballot.data
    assert b"Check Choices" in resp_ballot.data
    assert b"Review Selections" not in resp_ballot.data
    assert b"Turnout" not in resp_ballot.data

    tok_hash = hash_token(v_cookie)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot_data = cur.fetchone()[0]

    positions = ballot_data["positions"]
    csrf_vote = app.csrf_manager.generate_token(tok_hash.hex())
    form_data = {"csrf_token": csrf_vote}
    for p in positions:
        form_data[f"choice_{p['id']}"] = p["choices"][0]["id"]

    # Submit ballot via POST /vote
    resp_vote = client.post("/vote", data=form_data)
    assert resp_vote.status_code == 303
    assert resp_vote.headers["Location"] == "/done"

    # 4. Confirmation page /done is count-free and repeats no choices.
    resp_done = client.get("/done")
    assert resp_done.status_code == 200
    assert b"<h2>Vote Recorded</h2>" in resp_done.data
    assert b"Vote Recorded Successfully" not in resp_done.data
    assert b"Successfully" not in resp_done.data
    assert b"Registered Voters:" not in resp_done.data
    assert b"Ballots Cast:" not in resp_done.data
    assert b"Turnout:" not in resp_done.data
    for p in positions:
        assert p["title"].encode("utf-8") not in resp_done.data
        for c in p["choices"]:
            assert c["label"].encode("utf-8") not in resp_done.data

    # 5. Verify database state: session complete, has_voted = true
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] is True

            cur.execute("SELECT state FROM voter_session WHERE token_hash = %s;", (tok_hash,))
            assert cur.fetchone()[0] == "complete"

            cur.execute("SELECT count(*) FROM selection WHERE election_id = (SELECT id FROM election LIMIT 1);")
            assert cur.fetchone()[0] == len(positions)

    # Second submit using same session: rejected (session is complete, not active)
    csrf_vote_retry = app.csrf_manager.generate_token(tok_hash.hex())
    form_retry = {"csrf_token": csrf_vote_retry}
    for p in positions:
        form_retry[f"choice_{p['id']}"] = p["choices"][0]["id"]
    resp_retry_vote = client.post("/vote", data=form_retry)
    assert resp_retry_vote.status_code == 200
    assert b"Vote Already Recorded" in resp_retry_vote.data
    assert b"Registered Voters:" not in resp_retry_vote.data
    assert b"Ballots Cast:" not in resp_retry_vote.data
    assert b"Turnout:" not in resp_retry_vote.data

    # Second login from a new browser: shows the count-free already_voted page
    client_new = app.test_client()
    resp_new_get = client_new.get("/")
    new_csrf_cookie = [c for c in resp_new_get.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    new_csrf = app.csrf_manager.generate_token(f"login_form_{new_csrf_cookie}")
    resp_new_login = client_new.post("/login", data={
        "csrf_token": new_csrf,
        "matric_number": matric,
    })
    assert resp_new_login.status_code == 200
    assert b"Vote Already Recorded" in resp_new_login.data
    assert b"Your vote is already recorded" in resp_new_login.data
    assert b"Ballots Cast:" not in resp_new_login.data
    # Confirms no new active v_session cookie was issued (cookie was deleted or empty)
    cookies_new = resp_new_login.headers.getlist("Set-Cookie")
    for c in cookies_new:
        if "v_session=" in c:
            assert "Max-Age=0" in c or "Expires=" in c




def test_voter_confirmation_stays_count_free_as_admin_turnout_changes(app_client):
    client, app = app_client
    reset_dev_db()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM voter WHERE id NOT IN "
                "(SELECT id FROM voter ORDER BY matric_number LIMIT 3);"
            )
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter ORDER BY matric_number LIMIT 2;")
            (v1_id, v1_matric), (v2_id, _) = cur.fetchall()

    resp = client.get("/")
    csrf_cookie = [
        c for c in resp.headers.getlist("Set-Cookie") if "login_csrf=" in c
    ][0].split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    resp = client.post("/login", data={
        "csrf_token": csrf,
        "matric_number": v1_matric,
    })
    assert resp.status_code == 303
    sess_val = [
        c for c in resp.headers.getlist("Set-Cookie") if "v_session=" in c
    ][0].split(";")[0].split("=")[1]
    client.set_cookie("v_session", sess_val)

    tok_hash = hash_token(sess_val)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]

    csrf_vote = app.csrf_manager.generate_token(tok_hash.hex())
    form_data = {"csrf_token": csrf_vote}
    for pos in ballot["positions"]:
        form_data[f"choice_{pos['id']}"] = pos["choices"][0]["id"]
    resp_vote = client.post("/vote", data=form_data)
    assert resp_vote.status_code == 303

    resp_done = client.get("/done")
    assert resp_done.status_code == 200
    assert b"Registered Voters:" not in resp_done.data
    assert b"Ballots Cast:" not in resp_done.data
    assert b"Turnout:" not in resp_done.data

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter SET has_voted = true WHERE id = %s;", (v2_id,))

    resp_done_two = client.get("/done")
    assert resp_done_two.status_code == 200
    assert b"Registered Voters:" not in resp_done_two.data
    assert b"Ballots Cast:" not in resp_done_two.data
    assert b"Turnout:" not in resp_done_two.data

    resp_no_session = app.test_client().get("/already-voted")
    assert resp_no_session.status_code == 200
    assert b"Your vote is already recorded" in resp_no_session.data
    assert b"Turnout:" not in resp_no_session.data
    assert b"Ballots Cast:" not in resp_no_session.data


# ---------------------------------------------------------------------------
# T205: count-free voter/public pages, POST-only /vote, no-write CSRF failures
# and confirmation pages that omit seeded choices and choice IDs.
# ---------------------------------------------------------------------------

def _login(client, app, matric):
    first = client.get("/")
    csrf_cookie = [
        c for c in first.headers.getlist("Set-Cookie") if "login_csrf=" in c
    ][0].split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    resp = client.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    cookies = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_session=")]
    token = cookies[0].split(";")[0].split("=", 1)[1] if cookies else None
    if token:
        client.set_cookie("v_session", token)
    return resp, token


def _ballot_form(app, token):
    tok_hash = hash_token(token)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]
    form = {"csrf_token": app.csrf_manager.generate_token(tok_hash.hex())}
    for pos in ballot["positions"]:
        form[f"choice_{pos['id']}"] = pos["choices"][0]["id"]
    return form


def _state_snapshot():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM selection;")
            selections = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM voter WHERE has_voted;")
            voted = cur.fetchone()[0]
            cur.execute("SELECT state, count(*) FROM voter_session GROUP BY state ORDER BY state;")
            return selections, voted, cur.fetchall()


def test_count_scanner_flags_every_seeded_leak_and_spares_clean_pages():
    from probes.run_probes import find_choice_leaks, find_count_leaks

    for markup in (
        "<p>Registered Voters: 50</p>", "<p>Ballots Cast: 2</p>", "<p>Turnout: 4.0%</p>",
        "<p>2 votes recorded</p>", "<p>3 candidates</p>", "<p>1 of 3</p>", "<p>6 positions</p>",
        "<div data-voted=\"2\"></div>", "<script>var t={\"turnout_percent\": 4.0};</script>",
        "<p>Student Election 2026 Vote Recorded 2 votes</p>",
    ):
        assert find_count_leaks(f"<body>{markup}</body>"), markup

    assert not find_count_leaks("<h1>Student Election 2026</h1><h2>Vote Recorded</h2>")
    assert not find_count_leaks("<p>Ballot hash: <code>0a1b2c3d</code></p>")

    row = '<table><tr><th scope="row">Registered voters now:</th><td>50</td></tr></table>'
    assert find_count_leaks(row)
    assert not find_count_leaks(row, verify_page=True)
    assert find_count_leaks(
        '<table><tr><th scope="row">Ballots cast now:</th><td>2</td></tr></table>', verify_page=True
    )

    assert find_choice_leaks("<p>Alice Johnson</p>", ["Alice Johnson"], ["abc"])
    assert find_choice_leaks("<p>abc</p>", ["Alice Johnson"], ["abc"])
    assert find_choice_leaks('<input name="choice_1">', [], [])
    assert not find_choice_leaks("<p>Vote Recorded</p>", ["Alice Johnson"], ["abc"])


def test_every_voter_and_public_page_is_count_free_while_open(app_client):
    from probes.run_probes import VERIFY_ROSTER_COUNT_LABELS, _visible_text, find_count_leaks

    client, app = app_client
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 2;")
            matric_one, matric_two = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT initial_voter_count, voter_count FROM election;")
            initial_count, current_count = cur.fetchone()

    pages = {}
    anon = app.test_client()
    pages["/"] = anon.get("/")
    for path in ("/closed", "/not-open", "/verify", "/already-voted", "/healthz"):
        pages[path] = anon.get(path)

    resp_one, token_one = _login(client, app, matric_one)
    assert resp_one.status_code == 303
    pages["/ballot"] = client.get("/ballot")
    form = _ballot_form(app, token_one)
    # T171: the server-rendered review step is a voter page too.
    review = client.post("/review", data=form)
    assert review.status_code == 200 and b"review-item" in review.data
    pages["/review"] = review
    partial = dict(form)
    partial.pop(next(k for k in partial if k.startswith("choice_")))
    invalid = client.post("/vote", data=partial)
    assert invalid.status_code == 200 and b"Each position needs one candidate" in invalid.data
    pages["/vote (invalid ballot)"] = invalid
    assert client.post("/vote", data=form).status_code == 303
    pages["/done"] = client.get("/done")
    pages["/vote (resubmit)"] = client.post("/vote", data=form)

    other = app.test_client()
    _, token_two = _login(other, app, matric_two)
    assert other.post("/vote", data=_ballot_form(app, token_two)).status_code == 303
    logout = other.post(
        "/logout", data={"csrf_token": app.csrf_manager.generate_token(hash_token(token_two).hex())}
    )
    assert logout.status_code == 303
    pages["/logout"] = logout
    pages["/login (already voted)"] = _login(app.test_client(), app, matric_one)[0]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter WHERE has_voted;")
            assert cur.fetchone()[0] == 2  # real counts exist, so their absence is meaningful

    # T223: /results is covered while open; a voting session is not a results session.
    pages["/results"] = client.get("/results")
    assert pages["/results"].status_code == 303

    # Every voter-facing route is covered, so a new page cannot escape this test.
    voter_rules = {r.rule for r in app.url_map.iter_rules() if r.endpoint.startswith("voter.")}
    assert voter_rules <= {p.split(" ")[0] for p in pages}, voter_rules

    for name, resp in pages.items():
        html = resp.get_data(as_text=True)
        assert not find_count_leaks(html, verify_page=(name == "/verify")), name

    visible = _visible_text(pages["/verify"].get_data(as_text=True))
    for label, expected in zip(
        VERIFY_ROSTER_COUNT_LABELS, (initial_count, current_count, current_count - initial_count)
    ):
        assert f"{label} {expected}" in visible, label


def test_vote_is_post_only_and_bad_csrf_writes_nothing(app_client):
    client, app = app_client
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]

    _, token = _login(client, app, matric)
    form = _ballot_form(app, token)
    before = _state_snapshot()
    assert before[0] == 0 and before[1] == 0

    for method in ("get", "put", "patch", "delete"):
        resp = getattr(client, method)("/vote")
        assert resp.status_code == 405, (method, resp.status_code)
        assert b"csrf_token" not in resp.data, method
    assert _state_snapshot() == before

    assert app.test_client().post("/vote", data=form).status_code == 303
    assert _state_snapshot() == before

    fields = {k: v for k, v in form.items() if k != "csrf_token"}
    for bad in (
        None, "", "not-a-token",
        app.csrf_manager.generate_token(hash_token("another-session").hex()),
        app.csrf_manager.generate_token("login_form_abc"),
    ):
        data = dict(fields)
        if bad is not None:
            data["csrf_token"] = bad
        assert client.post("/vote", data=data).status_code == 400
        assert _state_snapshot() == before

    assert client.post("/vote", data=form).status_code == 303
    assert _state_snapshot()[:2] == (len(fields), 1)


def test_confirmation_and_already_voted_pages_omit_seeded_choices_and_ids(app_client):
    from probes.run_probes import find_choice_leaks, find_count_leaks

    client, app = app_client
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
            cur.execute("SELECT id::text, label FROM choice;")
            rows = cur.fetchall()
    ids = [r[0] for r in rows]
    labels = [r[1] for r in rows]
    assert len(rows) >= 6 and all(labels)

    _, token = _login(client, app, matric)
    form = _ballot_form(app, token)
    chosen_ids = [v for k, v in form.items() if k.startswith("choice_")]
    assert chosen_ids and set(chosen_ids) <= set(ids)
    assert client.post("/vote", data=form).status_code == 303

    pages = {
        "/done": client.get("/done"),
        "resubmit": client.post("/vote", data=form),
        "/already-voted": client.get("/already-voted"),
        "login again": _login(app.test_client(), app, matric)[0],
    }
    for name, resp in pages.items():
        assert resp.status_code == 200, name
        html = resp.get_data(as_text=True)
        assert not find_choice_leaks(html, labels, ids), name
        assert not find_count_leaks(html), name
        for cid in chosen_ids:
            assert cid not in html, name


def test_http_errors_keep_their_status_and_use_the_generic_page(app_client):
    client, app = app_client

    missing = client.get("/no-such-page")
    assert missing.status_code == 404
    assert b"Page not found." in missing.data

    for method in ("get", "put", "patch", "delete"):
        refused = getattr(client, method)("/vote")
        assert refused.status_code == 405, (method, refused.status_code)
        assert b"That request failed." in refused.data, method
        assert b"csrf_token" not in refused.data, method
        assert "POST" in refused.headers.get("Allow", ""), method


def test_unexpected_exceptions_still_return_the_generic_500_without_detail_or_logging(app_client, caplog):
    client, app = app_client

    @app.route("/_t247_boom", methods=["GET", "POST"])
    def _t247_boom():
        raise RuntimeError("SECRET-DETAIL-4711 matric=ABC123")

    with caplog.at_level("DEBUG"):
        resp = client.post("/_t247_boom?probe=SECRET-QUERY-4711", data={"field": "SECRET-FORM-4711"})

    assert resp.status_code == 500
    assert b"Something went wrong. Contact the commission." in resp.data
    for secret in (b"SECRET-DETAIL-4711", b"ABC123", b"SECRET-QUERY-4711", b"SECRET-FORM-4711", b"RuntimeError", b"Traceback"):
        assert secret not in resp.data, secret
    logged = "\n".join(r.getMessage() + (str(r.exc_info) if r.exc_info else "") for r in caplog.records)
    for secret in ("SECRET-DETAIL-4711", "ABC123", "SECRET-QUERY-4711", "SECRET-FORM-4711"):
        assert secret not in logged, secret


# ---------------------------------------------------------------------------
# T223: post-close results sessions and GET /results
# ---------------------------------------------------------------------------

import hashlib  # noqa: E402
from pathlib import Path  # noqa: E402

_LOSSY = (Path(__file__).parent / "fixtures" / "candidate_images" / "lossy_400.webp").read_bytes()


def _make_unopposed(cur, title="Vice President"):
    """T235: leave exactly one candidate on the named position while the ballot is still a draft."""
    cur.execute("""
        DELETE FROM choice WHERE id IN (
            SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
            WHERE p.title = %s ORDER BY c.display_order OFFSET 1);
    """, (title,))
    cur.execute("""
        SELECT count(*) FROM choice c JOIN position p ON p.id = c.position_id WHERE p.title = %s;
    """, (title,))
    assert cur.fetchone()[0] == 1


def _close_with_votes(audience, image_digest=None, unopposed=None):
    """Draft election with the given audience, one accepted ballot, then committed close."""
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET results_audience = %s;", (audience,))
            if unopposed:
                _make_unopposed(cur, unopposed)
            if image_digest:
                cur.execute("""
                    UPDATE choice SET image_path = %s, image_sha256 = %s
                    WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                                WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1);
                """, (f"candidates/{image_digest}.webp", image_digest))
            force_open_election(cur)
            cur.execute("""
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id, p.id,
                       (SELECT c.id FROM choice c WHERE c.position_id = p.id
                        ORDER BY c.display_order LIMIT 1)
                FROM position p;
            """)
            cur.execute("UPDATE voter SET has_voted = true WHERE matric_number = 'RUN/2026/0002';")
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            return cur.fetchone()[0]


def _results_login(client, app, matric):
    resp, token = _login(client, app, matric)
    return resp, token


def test_post_close_login_with_voters_audience_reaches_count_only_results(app_client):
    client, app = app_client
    matric = _close_with_votes("voters")
    resp, token = _results_login(client, app, matric)
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/results")
    assert token

    page = client.get("/results")
    assert page.status_code == 200
    assert "no-store" in page.headers["Cache-Control"]
    html = page.get_data(as_text=True)
    assert "Election Results" in html and "President" in html
    assert 'class="result-votes">1<' in html
    lowered = html.lower()
    for word in ("registered", "turnout", "percent", "%", "abstain", "matric", "ballots cast"):
        assert word not in lowered, word
    assert matric.lower() not in lowered
    # The login page sends a holder of a results session to /results.
    assert client.get("/").headers["Location"].endswith("/results")

    # A voter who already voted may also view results; nothing identifies them.
    other = app.test_client()
    resp, _ = _results_login(other, app, "RUN/2026/0002")
    assert resp.headers["Location"].endswith("/results")
    assert other.get("/results").status_code == 200


def test_post_close_login_with_admin_only_audience_is_refused_for_everyone(app_client):
    client, app = app_client
    matric = _close_with_votes("admin_only")
    responses = []
    for who in (matric, "NOPE/0000/0000", ""):
        resp, token = _results_login(app.test_client(), app, who)
        assert resp.status_code == 200 and token is None
        responses.append(resp.get_data(as_text=True))
    assert len(set(responses)) == 1, "known, unknown and empty input must look identical"
    assert "Polls Are Closed" in responses[0]
    assert "Election Results" not in responses[0]
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM voter_session;").fetchone()[0] == 0
    # No cookie, no results.
    assert app.test_client().get("/results").status_code == 303


def test_unknown_matric_after_close_keeps_the_generic_failure(app_client):
    client, app = app_client
    known = _close_with_votes("voters")
    bodies = []
    for who in ("NOPE/0000/0000", "not a matric", "' OR 1=1 --", "  "):
        resp, token = _results_login(app.test_client(), app, who)
        assert resp.status_code == 200 and token is None, who
        body = resp.get_data(as_text=True)
        assert "Matric number not valid" in body, who
        assert "That matriculation number" not in body, who
        # Only the per-response CSRF token may differ.
        bodies.append(re.sub(r'name="csrf_token" value="[^"]*"', "", body))
    assert len(set(bodies)) == 1
    # Lower-case and padded known input is normalized by the database, as while open.
    resp, token = _results_login(app.test_client(), app, f" {known.lower()} ")
    assert resp.status_code == 303 and token


def test_results_session_cannot_fetch_a_ballot_or_submit_a_vote(app_client):
    client, app = app_client
    matric = _close_with_votes("voters")
    resp, token = _results_login(client, app, matric)
    assert resp.headers["Location"].endswith("/results")
    before = _state_snapshot()

    ballot = client.get("/ballot")
    assert ballot.status_code == 303 and ballot.headers["Location"].endswith("/")
    client.set_cookie("v_session", token)  # the failed ballot fetch cleared it; restore it
    tok_hash = hash_token(token)
    form = {
        "csrf_token": app.csrf_manager.generate_token(tok_hash.hex()),
        "choice_00000000-0000-0000-0000-000000000000": "00000000-0000-0000-0000-000000000001",
    }
    vote = client.post("/vote", data=form)
    assert vote.status_code in (200, 303)
    assert b"Vote Recorded" not in vote.data
    assert client.get("/done").status_code == 303
    assert _state_snapshot()[:2] == before[:2]  # no selection written, no voted flag changed


def test_results_page_is_image_aware_with_vetted_same_origin_pictures_only(app_client, tmp_path):
    client, app = app_client
    digest = hashlib.sha256(_LOSSY).hexdigest()
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    (static / "candidates" / f"{digest}.webp").write_bytes(_LOSSY)
    app.static_folder = str(static)
    matric = _close_with_votes("voters", image_digest=digest)
    _results_login(client, app, matric)
    html = client.get("/results").get_data(as_text=True)
    assert f'src="/static/candidates/{digest}.webp"' in html
    assert html.count("<img") == 2 and 'class="site-logo"' in html and 'class="candidate-img"' in html
    assert "http://" not in html and "https://" not in html

    # A missing or tampered file shows the candidate without a picture, never a broken or remote one.
    (static / "candidates" / f"{digest}.webp").write_bytes(b"not a webp")
    html = client.get("/results").get_data(as_text=True)
    assert "candidate-img" not in html and html.count("<img") == 1 and "Election Results" in html


def test_results_without_session_or_before_close_redirects_to_login(app_client):
    client, app = app_client
    reset_dev_db()
    assert client.get("/results").status_code == 303
    client.set_cookie("v_session", "not-a-real-token")
    resp = client.get("/results")
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/")
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
    # While open, login gives a voting session, and /results does not serve it.
    other = app.test_client()
    resp, token = _results_login(other, app, matric)
    assert resp.headers["Location"].endswith("/ballot")
    assert other.get("/results").status_code == 303


# ---------------------------------------------------------------------------
# T228: the voter results page and the admin entry point read the same closed state
# ---------------------------------------------------------------------------

def test_voter_results_page_matches_the_admin_get_tally_payload(app_client):
    import re
    client, app = app_client
    matric = _close_with_votes("voters")
    resp, token = _results_login(client, app, matric)
    assert resp.status_code == 303 and token

    page = client.get("/results").get_data(as_text=True)
    page_rows = re.findall(
        r'<span class="choice-text">([^<]*)</span>\s*<strong class="result-votes">(\d+)</strong>', page)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        tally = conn.execute("SELECT get_tally();").fetchone()[0]
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        voted = conn.execute("SELECT voter_results(%s);", (hash_token(token),)).fetchone()[0]

    assert tally["status"] == "ok" and voted["status"] == "ok"
    # Identical candidate payload from two functions and roles over the one committed closed state.
    assert tally["positions"] == voted["positions"]
    assert page_rows == [(c["label"], str(c["votes"])) for p in tally["positions"] for c in p["choices"]]
    # What the admin entry point adds (registered / voted) never reaches the voter payload or page.
    assert {"registered", "voted"} <= set(tally) and not ({"registered", "voted"} & set(voted))
    assert "ballots cast" not in page.lower()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM tally_snapshot;").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# T235: a one-candidate position is pre-selected, locked and noted; no schema change
# ---------------------------------------------------------------------------

def _open_with_unopposed(client, app):
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _make_unopposed(cur, "Vice President")
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
    resp, token = _login(client, app, matric)
    assert resp.status_code == 303 and token
    return token


def _position_cards(html):
    """Map position title to the HTML of its card (ballot and results pages)."""
    parts = html.split('<div class="card position-card"')[1:]
    parts = [part.split('<div class="card">')[0] for part in parts]  # drop the trailing non-position card
    return {re.search(r"<h2>([^<]*)</h2>", part).group(1): part for part in parts}


def test_unopposed_position_is_preselected_locked_and_noted_on_the_ballot(app_client):
    client, app = app_client
    _open_with_unopposed(client, app)
    html = client.get("/ballot").get_data(as_text=True)
    cards = _position_cards(html)
    assert set(cards) == {"President", "Vice President", "General Secretary"}

    sole = cards["Vice President"]
    assert 'data-unopposed="true"' in sole and "Unopposed" in sole
    # Locked visible control (checked, disabled) plus a hidden field that carries the value.
    assert re.search(r'<input type="radio"[^>]*\bchecked\b[^>]*\bdisabled\b', sole)
    assert re.search(r'<input type="hidden" name="choice_[0-9a-f-]{36}" value="[0-9a-f-]{36}">', sole)
    assert "Choose one candidate" not in sole
    assert "Select exactly one candidate" not in sole

    contested = cards["President"] + cards["General Secretary"]
    assert "data-unopposed" not in contested and "Unopposed" not in contested
    assert "Choose one candidate" in contested
    assert "Select exactly one candidate" not in contested
    assert "checked" not in contested and "disabled" not in contested
    assert 'type="hidden"' not in contested

    # The review step marks it too (self-hosted script, no inline script).
    js = client.get("/static/review.js").get_data(as_text=True)
    assert "data-unopposed" in js and "(Unopposed)" in js
    assert "<script>" not in html


def test_unopposed_selection_must_be_submitted_and_still_one_vote(app_client):
    client, app = app_client
    token = _open_with_unopposed(client, app)
    tok_hash = hash_token(token)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        ballot = conn.execute("SELECT voter_ballot(%s);", (tok_hash,)).fetchone()[0]
    positions = {p["title"]: p for p in ballot["positions"]}
    sole_pos = positions["Vice President"]
    assert len(sole_pos["choices"]) == 1
    sole_id, sole_choice = sole_pos["id"], sole_pos["choices"][0]["id"]
    pres = positions["President"]
    others = {
        f"choice_{p['id']}": p["choices"][0]["id"]
        for t, p in positions.items() if t != "Vice President"
    }

    def form(**extra):
        data = {"csrf_token": app.csrf_manager.generate_token(tok_hash.hex())}
        data.update(extra)
        return data

    # Missing unopposed selection: rejected, nothing written, locked sole candidate restored.
    resp = client.post("/vote", data=form(**others))
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    assert "Vice President" in page and "Each position needs one candidate" in page
    card = _position_cards(page)["Vice President"]
    assert f'name="choice_{sole_id}" value="{sole_choice}"' in card
    assert re.search(r'<input type="radio"[^>]*\bchecked\b[^>]*\bdisabled\b', card)

    # Altered unopposed selection (another position's candidate): rejected the same way.
    resp = client.post("/vote", data=form(**others, **{f"choice_{sole_id}": pres["choices"][1]["id"]}))
    assert resp.status_code == 200 and "Each position needs one candidate" in resp.get_data(as_text=True)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM selection;").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM voter WHERE has_voted;").fetchone()[0] == 0

    # The value the rendered form carries is accepted; the vote is one row per position.
    resp = client.post("/vote", data=form(**others, **{f"choice_{sole_id}": sole_choice}))
    assert resp.status_code == 303 and resp.headers["Location"] == "/done"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM selection;").fetchone()[0] == len(positions)
        assert conn.execute(
            "SELECT count(*) FROM selection WHERE choice_id = %s;", (sole_choice,)
        ).fetchone()[0] == 1

    # Second submit is refused; still exactly one vote.
    resp = client.post("/vote", data=form(**others, **{f"choice_{sole_id}": sole_choice}))
    assert resp.status_code != 303
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM selection;").fetchone()[0] == len(positions)


def test_unopposed_results_note_and_tally_equals_ballots_cast(app_client):
    client, app = app_client
    matric = _close_with_votes("voters", unopposed="Vice President")
    resp, token = _results_login(client, app, matric)
    assert resp.status_code == 303 and token
    html = client.get("/results").get_data(as_text=True)
    cards = _position_cards(html)
    assert "Elected unopposed." in cards["Vice President"]
    assert "unopposed" not in cards["President"].lower()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        tally = conn.execute("SELECT get_tally();").fetchone()[0]
    sole = [p for p in tally["positions"] if p["title"] == "Vice President"][0]
    assert len(sole["choices"]) == 1 and sole["choices"][0]["votes"] == 1
    assert f'<strong class="result-votes">{sole["choices"][0]["votes"]}</strong>' in cards["Vice President"]


# ---- T171: mandatory review path for JavaScript and no-JavaScript voters ----

def _review_open(client, app):
    token = _open_with_unopposed(client, app)
    return token, _ballot_form(app, token)


def test_t171_ballot_has_no_submit_that_skips_review(app_client):
    client, app = app_client
    _review_open(client, app)
    resp = client.get("/ballot")
    html = resp.get_data(as_text=True)
    assert "submit your ballot directly" not in html and "noscript-btn" not in html
    # The only submit control outside the hidden review section posts to /review.
    # T239: the identity banner's separate log-out form (action="/logout") is not a ballot
    # control, so the invariant is counted inside the ballot form.
    outside = html.split('<div id="review-section"')[0]
    ballot_form = outside.split('<form id="ballot-form"')[1]
    submits = re.findall(r"<button[^>]*type=\"submit\"[^>]*>", ballot_form)
    assert len(submits) == 1 and 'formaction="/review"' in submits[0]
    # The final submit exists only inside the review section (JavaScript path).
    assert html.count('id="btn-submit"') == 1 and html.index('id="btn-submit"') > html.index('id="review-section"')
    assert "<script>" not in html


def test_t171_review_page_echoes_choices_stores_nothing_and_submits_once(app_client):
    client, app = app_client
    token, form = _review_open(client, app)
    before = _state_snapshot()

    resp = client.post("/review", data=form)
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"].startswith("no-store")
    html = resp.get_data(as_text=True)
    assert "<h2>Check Your Choices</h2>" in html and 'action="/vote"' in html
    assert "Review Your Ballot" not in html
    assert "(Unopposed)" in html and html.count("review-item") == len(form) - 1
    for key, val in form.items():
        if key.startswith("choice_"):
            assert f'name="{key}" value="{val}"' in html
    assert "<script" not in html
    assert _state_snapshot() == before  # nothing written by the review step

    # Final submit from the review page's own fields is the single vote.
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', html))
    assert client.post("/vote", data=fields).status_code == 303
    assert _state_snapshot()[:2] == (len(form) - 1, 1)


def test_t171_review_missing_selection_and_edit_return_to_the_ballot_with_choices_kept(app_client):
    client, app = app_client
    token, form = _review_open(client, app)
    before = _state_snapshot()

    contested = [k for k in form if k.startswith("choice_")]
    sole = re.search(r'<input type="hidden" name="(choice_[0-9a-f-]{36})"', client.get("/ballot").get_data(as_text=True)).group(1)
    drop = next(k for k in contested if k != sole)
    partial = {k: v for k, v in form.items() if k != drop}
    resp = client.post("/review", data=partial)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and 'id="ballot-section"' in html  # back on the ballot
    assert "Choose a candidate for every position. Missing:" in html
    assert "Please make a selection for every position before reviewing" not in html
    kept = next(k for k in contested if k not in (drop, sole))
    assert re.search(rf'name="{kept}" value="{form[kept]}"\s*checked', html)

    edit = client.post("/review", data={**form, "edit": "1"})
    edit_html = edit.get_data(as_text=True)
    assert edit.status_code == 200 and "Missing:" not in edit_html and 'id="ballot-section"' in edit_html
    assert re.search(rf'name="{drop}" value="{form[drop]}"\s*checked', edit_html)
    assert _state_snapshot() == before


def test_t171_review_is_post_only_csrf_protected_and_session_bound(app_client):
    client, app = app_client
    token, form = _review_open(client, app)
    before = _state_snapshot()

    assert client.get("/review").status_code == 405
    assert app.test_client().post("/review", data=form).status_code == 303
    fields = {k: v for k, v in form.items() if k != "csrf_token"}
    for bad in (None, "", "not-a-token", app.csrf_manager.generate_token("login_form_abc")):
        data = dict(fields)
        if bad is not None:
            data["csrf_token"] = bad
        resp = client.post("/review", data=data)
        assert resp.status_code == 400 and b"review-item" not in resp.data
    assert _state_snapshot() == before


def test_t171_review_script_blocks_its_own_submit_and_has_no_inline_script():
    js = open("app/static/review.js").read()
    assert "event.preventDefault()" in js
    html = open("app/templates/voter/review.html").read() + open("app/templates/voter/ballot.html").read()
    assert "<script>" not in html and "onclick" not in html.lower()


# ---- T239: the voter's own registry name, on the ballot, review and confirmation pages only ----

NAME_1 = "Zxqv <Quill> & “Feather”"
NAME_1_ESCAPED = "Zxqv &lt;Quill&gt; &amp; “Feather”"
NAME_2 = "Wxyz Otherperson"


def _name_election(open_it=True):
    """Draft election; voters 0001 and 0002 get unusual names; optionally open it."""
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter SET name = %s WHERE matric_number = 'RUN/2026/0001';", (NAME_1,))
            cur.execute("UPDATE voter SET name = %s WHERE matric_number = 'RUN/2026/0002';", (NAME_2,))
            if open_it:
                force_open_election(cur)


def _everything_except_body(resp):
    """Status line, headers and redirect target: the places a name must never travel."""
    return " ".join(f"{k}: {v}" for k, v in resp.headers.items()) + " " + str(resp.location or "")


def _assert_nameless(resp, label):
    body = resp.get_data(as_text=True)
    for name in (NAME_1, NAME_1_ESCAPED, NAME_2, "Zxqv", "Quill", "Wxyz", "Voting as"):
        assert name not in body, f"{label} body shows {name!r}"
        assert name not in _everything_except_body(resp), f"{label} headers show {name!r}"


def _banner_csrf(html):
    banner = html.split('class="voter-identity"')[1].split("</form>")[0]
    assert 'action="/logout"' in banner and 'method="POST"' in banner
    return re.search(r'name="csrf_token" value="([^"]+)"', banner).group(1)


def test_t239_name_banner_on_ballot_review_and_confirmation_with_logout(app_client):
    client, app = app_client
    _name_election()
    resp, token = _login(client, app, "run/2026/0001")
    assert resp.status_code == 303 and token
    _assert_nameless(resp, "login redirect")
    tok_hash = hash_token(token)

    # Ballot: exact name, autoescaped, with a CSRF-protected log-out POST. Never voter 2's.
    html = client.get("/ballot").get_data(as_text=True)
    assert f"Voting as <strong>{NAME_1_ESCAPED}</strong>" in html
    assert NAME_1 not in html and NAME_2 not in html
    assert app.csrf_manager.validate_token(_banner_csrf(html), tok_hash.hex())
    assert "<script>" not in html

    # The voter cannot supply or edit it: extra fields are ignored, the database value is shown.
    form = _ballot_form(app, token)
    forged = dict(form, voter_name="Evil Name", name="Evil Name")
    resp = client.post("/review", data=forged)
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    assert f"Voting as <strong>{NAME_1_ESCAPED}</strong>" in page and "Evil" not in page
    assert app.csrf_manager.validate_token(_banner_csrf(page), tok_hash.hex())
    assert 'name="voter_name"' not in page and 'name="name"' not in page

    # Change selections and the missing-selection re-render keep the banner.
    resp = client.post("/review", data=dict(form, edit="1"))
    assert f"Voting as <strong>{NAME_1_ESCAPED}</strong>" in resp.get_data(as_text=True)
    only_csrf = {"csrf_token": form["csrf_token"]}
    resp = client.post("/review", data=only_csrf)
    page = resp.get_data(as_text=True)
    assert "Missing:" in page and f"Voting as <strong>{NAME_1_ESCAPED}</strong>" in page

    # An invalid /vote re-renders the ballot with the banner and writes nothing.
    resp = client.post("/vote", data=only_csrf)
    page = resp.get_data(as_text=True)
    assert "Each position needs one candidate" in page and f"Voting as <strong>{NAME_1_ESCAPED}</strong>" in page

    # Valid vote -> count-free confirmation with the banner; the redirect carries no name.
    resp = client.post("/vote", data=form)
    assert resp.status_code == 303 and resp.headers["Location"] == "/done"
    _assert_nameless(resp, "vote redirect")
    done = client.get("/done")
    html = done.get_data(as_text=True)
    assert f"Voting as <strong>{NAME_1_ESCAPED}</strong>" in html
    assert "no-store" in done.headers["Cache-Control"]
    for word in ("Registered Voters:", "Ballots Cast:", "Turnout:"):
        assert word not in html
    assert NAME_2 not in html

    # Log out: POST with the banner's own CSRF token ends the session; a bad token does not.
    bad = client.post("/logout", data={"csrf_token": "forged"})
    assert bad.status_code == 400
    _assert_nameless(bad, "logout with a forged token")
    out = client.post("/logout", data={"csrf_token": _banner_csrf(html)})
    assert out.status_code == 303 and out.headers["Location"] == "/"
    _assert_nameless(out, "logout redirect")
    assert client.get("/done").status_code == 303


def test_t239_name_is_absent_from_every_other_voter_response(app_client):
    client, app = app_client
    _name_election(open_it=False)

    # Draft (polls not open): login by the real matric, pages and error pages stay nameless.
    resp, token = _login(app.test_client(), app, "RUN/2026/0001")
    assert token is None
    _assert_nameless(resp, "not-open login")
    for path in ("/", "/not-open", "/closed", "/verify", "/already-voted", "/no-such-page", "/ballot",
                 "/done", "/results"):
        _assert_nameless(client.get(path), f"GET {path} (draft)")
    # Generic CSRF error page and login failure with an unknown matric.
    _assert_nameless(client.post("/login", data={"matric_number": "RUN/2026/0001"}), "login without csrf")

    # Open: a failed login is generic and nameless; vote as voter 1, then log in again.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
    bad, _ = _login(app.test_client(), app, "NOPE/0000/0000")
    assert "not valid" in bad.get_data(as_text=True)
    _assert_nameless(bad, "login failure")
    client = app.test_client()  # fresh cookie jar: the draft-phase GETs already set a login CSRF cookie
    voter, token = _login(client, app, "RUN/2026/0001")
    assert token
    assert client.post("/vote", data=_ballot_form(app, token)).status_code == 303
    again, again_token = _login(app.test_client(), app, "RUN/2026/0001")
    assert not again_token and "already recorded" in again.get_data(as_text=True)
    _assert_nameless(again, "already-voted login")
    # The forged-token error page of an authenticated voter session is nameless too.
    forged = client.post("/vote", data={"csrf_token": "forged"})
    assert forged.status_code == 400
    _assert_nameless(forged, "vote with a forged token")

    # Closed, audience voters: closed page, results session and results page are nameless.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET results_audience = 'voters';")
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
    closed_client = app.test_client()
    resp, token = _login(closed_client, app, "RUN/2026/0002")
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/results")
    _assert_nameless(resp, "results login")
    for path in ("/results", "/closed", "/verify", "/", "/ballot", "/done"):
        _assert_nameless(closed_client.get(path), f"GET {path} (closed, results session)")
    _assert_nameless(client.get("/ballot"), "ballot after close")
    _assert_nameless(client.get("/closed"), "closed page")


# ---- T241: grouped ballot screens (one form, one page, one DOM) --------------------------------

def _open_with_groups(client, app, groups, unopposed=None):
    """Open the election with `groups` ({position title: group or None}) set on the draft ballot."""
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE position SET screen_group = NULL;")
            for title, group in groups.items():
                cur.execute("UPDATE position SET screen_group = %s WHERE title = %s;", (group, title))
            if unopposed:
                _make_unopposed(cur, unopposed)
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
    resp, token = _login(client, app, matric)
    assert resp.status_code == 303 and token
    return token


def _screens_of(html):
    """[(screen number, [position titles in DOM order])] for the ballot sections."""
    out = []
    for number, body in re.findall(r'<section class="ballot-screen" id="screen-(\d+)"(.*?)</section>', html, re.S):
        out.append((int(number), re.findall(r'data-position-title="([^"]*)"', body)))
    return out


def test_t241_equal_groups_share_a_screen_at_their_lowest_display_order(app_client):
    client, app = app_client
    # Non-contiguous members: President (1) and General Secretary (3) share group 7; VP is its own screen.
    _open_with_groups(client, app, {"President": 7, "General Secretary": 7})
    html = client.get("/ballot").get_data(as_text=True)
    assert _screens_of(html) == [(1, ["President", "General Secretary"]), (2, ["Vice President"])]
    assert html.count('<form id="ballot-form"') == 1 and html.count('class="card position-card"') == 3
    assert 'autocomplete="off"' in html.split('<form id="ballot-form"')[1].split(">")[0]
    assert 'data-start-screen="1"' in html
    # The segmented progress has one segment per screen and no visible step count.
    assert html.count('class="screen-seg"') == 2
    assert not re.search(r"(?i)\b(step|screen|page)\s+\d+\s+of\s+\d+", html)
    assert re.search(r'<script src="/static/ballot-init.js"></script>', html.split("</head>")[0])
    assert "<script>" not in html


def test_t241_partial_and_absent_grouping_are_valid(app_client):
    client, app = app_client
    _open_with_groups(client, app, {"Vice President": 4, "General Secretary": 4})
    html = client.get("/ballot").get_data(as_text=True)
    assert _screens_of(html) == [(1, ["President"]), (2, ["Vice President", "General Secretary"])]

    _open_with_groups(client, app, {})
    html = client.get("/ballot").get_data(as_text=True)
    assert _screens_of(html) == [(1, ["President"]), (2, ["Vice President"]), (3, ["General Secretary"])]

    # A group order that differs from display order: the screen sits at its LOWEST member's place.
    _open_with_groups(client, app, {"President": 2, "Vice President": 1, "General Secretary": 2})
    html = client.get("/ballot").get_data(as_text=True)
    assert _screens_of(html) == [(1, ["President", "General Secretary"]), (2, ["Vice President"])]


def test_t241_single_screen_ballot_has_no_progress_navigation(app_client):
    client, app = app_client
    _open_with_groups(client, app, {"President": 1, "Vice President": 1, "General Secretary": 1})
    html = client.get("/ballot").get_data(as_text=True)
    assert len(_screens_of(html)) == 1 and 'id="screen-progress"' not in html


def test_t241_review_follows_screen_order_and_each_row_links_back_to_its_screen(app_client):
    client, app = app_client
    token = _open_with_groups(client, app, {"President": 7, "General Secretary": 7}, unopposed="Vice President")
    form = _ballot_form(app, token)
    resp = client.post("/review", data=form)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    titles = re.findall(r"<strong>([^<]*): </strong>", html)
    assert titles == ["President", "General Secretary", "Vice President"]
    links = re.findall(r'formaction="/review#screen-(\d+)" name="edit" value="1">Change</button>', html)
    assert links == ["1", "1", "2"]
    assert html.count("(Unopposed)") == 1 and "<script" not in html


def test_t241_rejection_restores_submitted_picks_and_starts_at_the_first_incomplete_screen(app_client):
    client, app = app_client
    token = _open_with_groups(client, app, {"Vice President": 3, "General Secretary": 3})
    form = _ballot_form(app, token)
    sole = [k for k in form if k.startswith("choice_")]
    vp_key = next(k for k in sole if k.endswith(_position_id(app, "Vice President")))
    partial = {k: v for k, v in form.items() if k != vp_key}

    html = client.post("/review", data=partial).get_data(as_text=True)
    assert "Missing: Vice President" in html
    assert 'data-start-screen="2"' in html  # President is complete, screen 2 is the first incomplete one
    pres_key = next(k for k in sole if k.endswith(_position_id(app, "President")))
    assert re.search(rf'name="{pres_key}" value="{form[pres_key]}"\s*checked', html)

    # A server rejection from /vote re-renders the same way and nothing is written.
    before = _state_snapshot()
    html = client.post("/vote", data=partial).get_data(as_text=True)
    assert "Check your choices for: Vice President" in html and 'data-start-screen="2"' in html
    assert _state_snapshot() == before

    # No missing positions on a plain "Change" return: start at the first screen unless a hash says otherwise.
    assert 'data-start-screen="1"' in client.post("/review", data={**form, "edit": "1"}).get_data(as_text=True)


def _position_id(app, title):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return str(conn.execute("SELECT id FROM position WHERE title = %s;", (title,)).fetchone()[0])


def test_t241_script_is_self_hosted_stores_nothing_and_never_posts_itself():
    js = open("app/static/review.js").read()
    init = open("app/static/ballot-init.js").read()
    for forbidden in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "fetch(", "XMLHttpRequest",
                      "sendBeacon", "eval(", "http://", "https://"):
        assert forbidden not in js and forbidden not in init, forbidden
    assert "autocomplete" not in js and 'reset()' in js and "pageshow" in js
    assert "data-src" in js  # picture sources are set only for the screen being shown


def test_verify_page_has_no_observer_claim_and_only_roster_verification_counts(app_client):
    """T244: /verify states the active results rule and carries no observer access or release claim."""
    from probes.run_probes import VERIFY_ROSTER_COUNT_LABELS, _visible_text, find_count_leaks

    _, app = app_client
    reset_dev_db()
    draft_visible = _visible_text(app.test_client().get("/verify").get_data(as_text=True))

    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT initial_voter_count, voter_count FROM election;")
            initial_count, current_count = cur.fetchone()
    resp = app.test_client().get("/verify")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    open_visible = _visible_text(html)

    for visible in (draft_visible, open_visible):
        lowered = visible.lower()
        # The only permitted mention of observers is the active rule that no observer view exists.
        assert lowered.count("observer") == 1 and "there is no observer view" in lowered
        for obsolete in (
            "released to observers", "observers may", "observers can", "observer access",
            "observer login", "observer page", "observers receive", "release to observers",
        ):
            assert obsolete not in lowered, obsolete
        # The active rule: eligible voters get post-close results only through matric login when permitted.
        assert "they log in with their matric number" in lowered
        assert "results setting allows it" in lowered
        assert "release" not in lowered

    # Only the roster-verification publication is exposed; nothing else counts.
    assert not find_count_leaks(html, verify_page=True)
    for label, expected in zip(
        VERIFY_ROSTER_COUNT_LABELS, (initial_count, current_count, current_count - initial_count)
    ):
        assert f"{label} {expected}" in open_visible, label


def test_closed_page_results_audience_variants(app_client):
    client, app = app_client

    # 1. results_audience = 'voters': closed page informs voter results are available after signing in.
    _close_with_votes("voters")
    resp_voters = client.get("/closed")
    assert resp_voters.status_code == 200
    html_voters = resp_voters.get_data(as_text=True)
    assert "Polls Are Closed" in html_voters
    assert "Voting ended at" in html_voters
    assert "Results are ready." in html_voters
    assert 'href="/"' in html_voters
    assert "Log in with your matric number" in html_voters
    assert "Results are not shown here." not in html_voters

    # 2. results_audience = 'admin_only': closed page says results are not shown here.
    _close_with_votes("admin_only")
    resp_admin = client.get("/closed")
    assert resp_admin.status_code == 200
    html_admin = resp_admin.get_data(as_text=True)
    assert "Polls Are Closed" in html_admin
    assert "Voting ended at" in html_admin
    assert "Results are not shown here." in html_admin
    assert "Results are ready" not in html_admin
    assert "Log in with your matric number" not in html_admin


def test_login_error_linked_to_field_accessibility(app_client):
    _, app = app_client
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    # Initial login page has no error or aria-describedby/aria-invalid on matric input.
    anon = app.test_client()
    get_resp = anon.get("/")
    assert get_resp.status_code == 200
    get_html = get_resp.get_data(as_text=True)
    assert 'aria-describedby="matric-error"' not in get_html
    assert 'aria-invalid="true"' not in get_html
    assert 'id="matric-error"' not in get_html

    # Failed login with unknown matric
    post_resp, _ = _login(app.test_client(), app, "INVALID/MATRIC/999")
    assert post_resp.status_code == 200
    html = post_resp.get_data(as_text=True)
    assert '<div id="matric-error" class="alert alert-error" role="alert">' in html
    assert "Matric number not valid. Check it and try again." in html
    assert 'aria-describedby="matric-error"' in html
    assert 'aria-invalid="true"' in html
    # The error element immediately follows the input in the same form-group.
    pattern = r'<input[^>]*id="matric_number"[^>]*aria-describedby="matric-error"[^>]*aria-invalid="true"[^>]*>[\s\S]*?<div id="matric-error"'
    assert re.search(pattern, html)


def test_ballot_inline_per_position_error_linked_to_position(app_client):
    client, app = app_client
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]

    _, token = _login(client, app, matric)
    assert token

    form = _ballot_form(app, token)
    choice_keys = [k for k in form if k.startswith("choice_")]
    assert len(choice_keys) >= 2
    drop_key = choice_keys[0]
    dropped_pos_id = drop_key.replace("choice_", "")

    partial = dict(form)
    partial.pop(drop_key)

    resp = client.post("/review", data=partial)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # Top-level error
    assert 'id="ballot-error"' in html
    assert "Choose a candidate for every position." in html

    # Inline per-position error sitting next to the omitted position
    error_id = f"error-{dropped_pos_id}"
    assert f'id="{error_id}"' in html
    assert "Choose a candidate for " in html

    # Radios of the omitted position link to the inline error
    assert f'aria-describedby="{error_id}"' in html
    assert 'aria-invalid="true"' in html

    # Answered position has no inline error
    kept_key = choice_keys[1]
    kept_pos_id = kept_key.replace("choice_", "")
    kept_error_id = f"error-{kept_pos_id}"
    assert f'id="{kept_error_id}"' not in html

