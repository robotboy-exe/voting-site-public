import os
from dataclasses import replace
from unittest.mock import patch
import psycopg
import pyotp
import pytest
from werkzeug.security import generate_password_hash
from app import create_app
from app.config import Config
from app.security import hash_token

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"

TEST_TOTP_SECRET = pyotp.random_base32()
TEST_PASSWORD = "CorrectChairmanPassword123!"
TEST_PASSWORD_HASH = generate_password_hash(TEST_PASSWORD, method="scrypt")


def reset_test_election(admin_idle_minutes=15, step_up_minutes=5):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session,
                         choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())
            cur.execute("""
                UPDATE election
                SET admin_idle_minutes = %s,
                    step_up_minutes = %s;
            """, (admin_idle_minutes, step_up_minutes))


@pytest.fixture
def app():
    reset_test_election()
    cfg = Config(
        secret_key=b"test-secret-key-at-least-32-bytes-long!",
        database_url_voter=VOTER_URL,
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        admin_password_hash=TEST_PASSWORD_HASH,
        admin_totp_secret=TEST_TOTP_SECRET,
    )
    app = create_app(cfg)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def test_admin_login_get(client):
    res = client.get("/admin/login")
    assert res.status_code == 200
    assert b"Administrator Login" in res.data
    assert b'name="csrf_token"' in res.data
    assert res.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"
    assert "default-src 'self'" in res.headers.get("Content-Security-Policy", "")


def test_admin_login_title_heading_and_band_agree(client):
    """the operator's decision: the admin login page says "Administrator Login" in its title, header band and heading."""
    for res in (client.get("/admin/login"),
                client.post("/admin/login", data={"csrf_token": "stale", "password": "x", "totp": "000000"})):
        html = res.data.decode()
        assert "<title>Administrator Login - Student Election</title>" in html
        assert "<span>Administrator Login</span>" in html
        assert "<h2>Administrator Login</h2>" in html
        assert "Chairman Authentication" not in html


def test_admin_login_wrong_credentials(client, app):
    # Missing CSRF
    res = client.post("/admin/login", data={"password": TEST_PASSWORD, "totp": "123456"})
    assert res.status_code == 400

    # Wrong password
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": "WrongPassword!",
        "totp": totp,
    })
    assert res.status_code == 200
    assert b"The password or code is wrong." in res.data
    assert "a_session" not in res.headers.get("Set-Cookie", "")

    # Wrong TOTP
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": TEST_PASSWORD,
        "totp": "000000",
    })
    assert res.status_code == 200
    assert b"The password or code is wrong." in res.data
    assert "a_session" not in res.headers.get("Set-Cookie", "")


def test_admin_login_success_and_logout(client, app):
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": TEST_PASSWORD,
        "totp": totp,
    })
    assert res.status_code == 303
    assert res.headers["Location"] == "/admin/"
    set_cookie = res.headers.get("Set-Cookie", "")
    assert "a_session=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Path=/admin" in set_cookie

    # Extract token from Set-Cookie header
    cookie_header = res.headers.get("Set-Cookie", "")
    raw_token = cookie_header.split("a_session=")[1].split(";")[0]
    client.set_cookie("a_session", raw_token, path="/admin")
    token_hash = hash_token(raw_token)

    # Verify admin_action was logged
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'login';")
            assert cur.fetchone()[0] == 1

    # Missing CSRF on logout
    res_logout_bad = client.post("/admin/logout")
    assert res_logout_bad.status_code == 400

    # Valid logout
    with app.app_context():
        logout_csrf = app.csrf_manager.generate_token(f"admin_session_{token_hash.hex()}")
    res_logout = client.post("/admin/logout", data={"csrf_token": logout_csrf})
    assert res_logout.status_code == 303
    assert res_logout.headers["Location"] == "/admin/login"

    # Verify session ended
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (token_hash,))
            assert cur.fetchone()[0] == "ended"
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'logout';")
            assert cur.fetchone()[0] == 1


def test_admin_step_up_route(client, app):
    # Log in first
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": TEST_PASSWORD,
        "totp": totp,
    })
    cookie_header = res.headers.get("Set-Cookie", "")
    raw_token = cookie_header.split("a_session=")[1].split(";")[0]
    token_hash = hash_token(raw_token)
    client.set_cookie("a_session", raw_token, path="/admin")

    # GET step-up page
    res_step = client.get("/admin/step-up?next=/admin/election")
    assert res_step.status_code == 200
    assert b"Type Your Code" in res_step.data
    assert b'name="csrf_token"' in res_step.data
    assert b'value="/admin/election"' in res_step.data

    # POST step-up wrong TOTP
    with app.app_context():
        step_csrf = app.csrf_manager.generate_token(f"admin_step_up_{token_hash.hex()}")
    res_step_wrong = client.post("/admin/step-up", data={
        "csrf_token": step_csrf,
        "totp": "000000",
        "next": "/admin/election",
    })
    assert res_step_wrong.status_code == 200
    assert b"That code did not work. Try the current code." in res_step_wrong.data

    # POST step-up valid TOTP
    totp_fresh = pyotp.TOTP(TEST_TOTP_SECRET).now()
    with app.app_context():
        step_csrf = app.csrf_manager.generate_token(f"admin_step_up_{token_hash.hex()}")
    res_step_ok = client.post("/admin/step-up", data={
        "csrf_token": step_csrf,
        "totp": totp_fresh,
        "next": "/admin/election",
    })
    assert res_step_ok.status_code == 303
    assert res_step_ok.headers["Location"] == "/admin/election"

    # Verify in DB that step_up_at was recorded
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT step_up_at IS NOT NULL FROM admin_session WHERE token_hash = %s;", (token_hash,))
            assert cur.fetchone()[0] is True


def test_admin_touch_expired_session(client, app):
    # Log in
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": TEST_PASSWORD,
        "totp": totp,
    })
    cookie_header = res.headers.get("Set-Cookie", "")
    raw_token = cookie_header.split("a_session=")[1].split(";")[0]
    token_hash = hash_token(raw_token)
    client.set_cookie("a_session", raw_token, path="/admin")

    # Fast-forward last_seen_at past idle timeout (15 minutes)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE admin_session
                SET last_seen_at = clock_timestamp() - INTERVAL '20 minutes'
                WHERE token_hash = %s;
            """, (token_hash,))

    # Access protected step-up route - should redirect to /admin/login and clear cookie
    res_stale = client.get("/admin/step-up")
    assert res_stale.status_code == 303
    assert res_stale.headers["Location"] == "/admin/login"


def test_admin_touch_leak_check(client, app, capsys):
    # Log in and access protected route
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": TEST_PASSWORD,
        "totp": totp,
    })
    cookie_header = res.headers.get("Set-Cookie", "")
    raw_token = cookie_header.split("a_session=")[1].split(";")[0]

    captured = capsys.readouterr()
    assert TEST_PASSWORD not in captured.out
    assert TEST_PASSWORD not in captured.err
    assert TEST_TOTP_SECRET not in captured.out
    assert TEST_TOTP_SECRET not in captured.err
    assert raw_token not in captured.out
    assert raw_token not in captured.err


def login_admin(client, app, step_up=True):
    with app.app_context():
        csrf = app.csrf_manager.generate_token("admin_login_form")
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/login", data={
        "csrf_token": csrf,
        "password": TEST_PASSWORD,
        "totp": totp,
    })
    cookie_header = res.headers.get("Set-Cookie", "")
    raw_token = cookie_header.split("a_session=")[1].split(";")[0]
    token_hash = hash_token(raw_token)
    client.set_cookie("a_session", raw_token, path="/admin")

    if step_up:
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_step_up(%s);", (token_hash,))
    return raw_token, token_hash


def test_two_admin_route_sessions_coexist(client, app):
    _, first_hash = login_admin(client, app, step_up=False)
    second_client = app.test_client()
    _, second_hash = login_admin(second_client, app, step_up=False)

    assert client.get("/admin/").status_code == 200
    assert second_client.get("/admin/").status_code == 200

    third_client = app.test_client()
    _, third_hash = login_admin(third_client, app, step_up=False)

    evicted = client.get("/admin/")
    assert evicted.status_code == 303
    assert evicted.headers["Location"] == "/admin/login"
    assert "a_session=;" in evicted.headers.get("Set-Cookie", "")
    assert second_client.get("/admin/").status_code == 200
    assert third_client.get("/admin/").status_code == 200

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT token_hash, state
                FROM admin_session
                WHERE token_hash IN (%s, %s, %s);
                """,
                (first_hash, second_hash, third_hash),
            )
            states = dict(cur.fetchall())

    assert states[first_hash] == "ended"
    assert states[second_hash] == "active"
    assert states[third_hash] == "active"


def test_roster_routes_get_and_template(client, app):
    login_admin(client, app, step_up=False)

    # Download CSV template
    res_tmpl = client.get("/admin/roster/template.csv")
    assert res_tmpl.status_code == 200
    assert res_tmpl.headers.get("Content-Type") == "text/csv; charset=utf-8"
    assert res_tmpl.data.startswith(b"matric_number,name\n")
    assert b"email" not in res_tmpl.data.lower()

    # GET /admin/roster
    res_page = client.get("/admin/roster")
    assert res_page.status_code == 200
    assert b"<title>Roster - Student Election</title>" in res_page.data and b"<span>Roster</span>" in res_page.data
    assert b"Roster Management" not in res_page.data
    assert b"<h2>Import Roster (CSV File)</h2>" in res_page.data
    assert b"Freeze Roster" in res_page.data
    assert b"You cannot undo this." in res_page.data


def test_roster_routes_import_conflicts_and_freeze(client, app):
    raw_token, token_hash = login_admin(client, app, step_up=True)

    # 1. Import with missing CSRF
    res_no_csrf = client.post("/admin/roster", data={"action": "import"})
    assert res_no_csrf.status_code == 400

    # 2. Import with valid CSV but conflicting matrics
    import io
    conflict_csv = "matric_number,name\nRUN/2026/0001,Synthetic Conflict One\nRUN/2026/9999,Synthetic Conflict Two\n"
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_conflict = client.post(
        "/admin/roster",
        data={
            "csrf_token": csrf,
            "action": "import",
            "roster_file": (io.BytesIO(conflict_csv.encode("utf-8")), "roster.csv"),
        },
        content_type="multipart/form-data"
    )
    assert res_conflict.status_code == 200
    assert b"Import stopped: repeated matric numbers" in res_conflict.data
    assert b"RUN/2026/0001" in res_conflict.data
    # T239: a conflict page lists matric numbers only, never a name from the upload.
    assert b"Synthetic Conflict" not in res_conflict.data

    # 2b. T239: exactly the ordered header matric_number,name; names never echoed in errors.
    def post_csv(text):
        with app.app_context():
            token = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
        return client.post(
            "/admin/roster",
            data={"csrf_token": token, "action": "import",
                  "roster_file": (io.BytesIO(text.encode("utf-8")), "roster.csv")},
            content_type="multipart/form-data",
        )

    bad_files = [
        "matric_number,email\nRUN/2026/5001,Synthetic Bad One\n",
        "name,matric_number\nSynthetic Bad Two,RUN/2026/5002\n",
        "matric_number,name,email\nRUN/2026/5003,Synthetic Bad Three,x@example.edu\n",
        "matric_number\nRUN/2026/5004\n",
        "matric_number,name\nRUN/2026/5005,\n",
        "matric_number,name\nRUN/2026/5006,   \n",
        "matric_number,name\n,Synthetic Bad Four\n",
        "matric_number,name\nRUN/2026/5007,Synthetic Bad Five,extra\n",
        "matric_number,name\nRUN/2026/5008,Tab\tName\n",
        "matric_number,name\nRUN/2026/5009," + "A" * 201 + "\n",
    ]
    for text in bad_files:
        res_bad = post_csv(text)
        assert res_bad.status_code == 200, text
        assert b"voters. The roster now has" not in res_bad.data, text
        assert b"Synthetic Bad" not in res_bad.data, text
        assert b"AAAA" not in res_bad.data, text
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM voter WHERE matric_number LIKE 'RUN/2026/50%%';").fetchone()[0] == 0

    # 3. Freeze without explicit confirmation (T116 consequence check)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_unconfirmed = client.post("/admin/roster/freeze", data={"csrf_token": csrf})
    assert res_unconfirmed.status_code == 400
    assert b"Tick the box" in res_unconfirmed.data

    # 4. Freeze with explicit confirmation
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_frozen = client.post("/admin/roster/freeze", data={
        "csrf_token": csrf,
        "confirm_freeze": "yes",
    })
    assert res_frozen.status_code == 200
    assert b"Roster frozen." in res_frozen.data

    # 5. Add authorized voter without explicit confirmation
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_add_unconfirmed = client.post("/admin/roster/add-voter", data={
        "csrf_token": csrf,
        "matric_number": "RUN/2026/7777",
        "name": "Synthetic Added",
        "authorization_reference": "Ref #1234",
    })
    assert res_add_unconfirmed.status_code == 400
    assert b"Tick the box" in res_add_unconfirmed.data

    # 6. Add authorized voter with explicit confirmation
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_add_ok = client.post("/admin/roster/add-voter", data={
        "csrf_token": csrf,
        "matric_number": "RUN/2026/7777",
        "name": "Synthetic Added",
        "authorization_reference": "Ref #1234",
        "confirm_add": "yes",
    })
    assert res_add_ok.status_code == 200
    assert b"Added RUN/2026/7777. The roster now has" in res_add_ok.data
    assert b"RUN/2026/7777" in res_add_ok.data
    # T239: the confirmation names the matric only; the form has a name field and no email.
    assert b"Synthetic Added" not in res_add_ok.data
    assert b'name="email"' not in res_add_ok.data

    # 6b. T239: a missing or invalid name is refused without echoing it.
    for bad_name in ("", "   ", "Tab\tName", "N" * 201):
        with app.app_context():
            csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
        res_bad_name = client.post("/admin/roster/add-voter", data={
            "csrf_token": csrf, "matric_number": "RUN/2026/7778", "name": bad_name,
            "authorization_reference": "Ref #1234", "confirm_add": "yes",
        })
        assert res_bad_name.status_code == 200
        assert b"The roster now has" not in res_bad_name.data
        assert b"NNNN" not in res_bad_name.data and b"Tab" not in res_bad_name.data

    # 7. Add duplicate voter
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_add_dup = client.post("/admin/roster/add-voter", data={
        "csrf_token": csrf,
        "matric_number": "RUN/2026/7777",
        "name": "Synthetic Added Two",
        "authorization_reference": "Ref #1234",
        "confirm_add": "yes",
    })
    assert res_add_dup.status_code == 200
    assert b"is already on the roster." in res_add_dup.data


def test_ballot_routes_upsert_and_freeze(client, app):
    raw_token, token_hash = login_admin(client, app, step_up=True)

    # 1. GET /admin/ballot
    res_page = client.get("/admin/ballot")
    assert res_page.status_code == 200
    assert b"<title>Ballot - Student Election</title>" in res_page.data and b"<span>Ballot</span>" in res_page.data
    assert b"Ballot Management" not in res_page.data
    assert b"Edit the Ballot" in res_page.data
    assert b"Freeze Ballot" in res_page.data
    assert b"You cannot undo this." in res_page.data
    # T170: Current ballot hierarchy is rendered in cards and textarea
    assert b"Position 1: President" in res_page.data
    assert b"Alice Johnson" in res_page.data
    assert b"Abstain" not in res_page.data
    assert b"Unopposed" not in res_page.data
    assert b"is_abstain" not in res_page.data
    assert b'&#34;title&#34;: &#34;President&#34;' in res_page.data

    # 2. Save invalid ballot JSON
    import json
    invalid_ballot = [
        {"title": "President", "display_order": 1, "choices": [
            {"label": "Candidate A", "is_abstain": False, "display_order": 1},
            {"label": "Legacy true flag", "is_abstain": True, "display_order": 2},
        ]}
    ]
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_bad = client.post("/admin/ballot", data={
        "csrf_token": csrf,
        "ballot_json": json.dumps(invalid_ballot),
    })
    assert res_bad.status_code == 200
    assert b"Not saved: the ballot is not valid" in res_bad.data

    # 3. Save valid ballot JSON
    with open("db/seed/test_ballot.json", "r") as f:
        valid_ballot = json.load(f)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_save = client.post("/admin/ballot", data={
        "csrf_token": csrf,
        "ballot_json": json.dumps(valid_ballot),
    })
    assert res_save.status_code == 303
    assert res_save.headers["Location"] == "/admin/ballot?saved=1#ballot-preview"   # T286: the saved page shows a success banner

    # 4. Freeze ballot without explicit confirmation
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_freeze_unconf = client.post("/admin/ballot/freeze", data={"csrf_token": csrf})
    assert res_freeze_unconf.status_code == 400
    assert b"Tick the box" in res_freeze_unconf.data

    # 5. Freeze ballot with explicit confirmation
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_freeze_ok = client.post("/admin/ballot/freeze", data={
        "csrf_token": csrf,
        "confirm_freeze": "yes",
    })
    assert res_freeze_ok.status_code == 303
    assert res_freeze_ok.headers["Location"] == "/admin/ballot"

    # 6. Verify ballot page now displays frozen
    res_after = client.get("/admin/ballot")
    assert res_after.status_code == 200
    assert b"Frozen</span> No more changes." in res_after.data


def test_election_lifecycle_routes(client, app):
    raw_token, token_hash = login_admin(client, app, step_up=True)

    # 1. GET /admin/election
    res_page = client.get("/admin/election")
    assert res_page.status_code == 200
    assert b"Voting Controls" in res_page.data
    assert b"Schedule Election Opening" in res_page.data
    assert b"You cannot undo this." in res_page.data

    # 2. POST /admin/election/schedule: the chairman sets the opening time and total window while draft
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT to_char((scheduled_opens_at + interval '1 hour') AT TIME ZONE 'Africa/Lagos',
                               'YYYY-MM-DD HH24:MI:SS'),
                       to_char((scheduled_opens_at + interval '2 hours') AT TIME ZONE 'Africa/Lagos',
                               'YYYY-MM-DD HH24:MI:SS')
                FROM election;
            """)
            official_opens_local, alternate_opens_local = cur.fetchone()
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_sched = client.post("/admin/election/schedule", data={
        "csrf_token": csrf,
        "scheduled_opens_at": official_opens_local,
        "window_minutes": "480",
    })
    assert res_sched.status_code == 200
    assert b"Schedule saved" in res_sched.data

    # A different opening time and window are accepted too: no owner-configured official window remains.
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_sched_other = client.post("/admin/election/schedule", data={
        "csrf_token": csrf,
        "scheduled_opens_at": alternate_opens_local,
        "window_minutes": "150",
    })
    assert res_sched_other.status_code == 200
    assert b"Schedule saved" in res_sched_other.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT window_minutes FROM election;")
            assert cur.fetchone()[0] == 150

    # 3. POST /admin/election/open without confirmation (T116)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_open_unconf = client.post("/admin/election/open", data={"csrf_token": csrf})
    assert res_open_unconf.status_code == 400
    assert b"Tick the box" in res_open_unconf.data

    # 4. Freeze roster & ballot so opening gate passes
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token_hash,))
            cur.execute("SELECT admin_freeze_ballot(%s);", (token_hash,))

    # The scheduled opening is a not-before gate, not an automatic opening.
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_open_early = client.post("/admin/election/open", data={
        "csrf_token": csrf,
        "confirm_open": "yes",
    })
    assert res_open_early.status_code == 200
    assert b"Not opened: it is not yet the scheduled opening time." in res_open_early.data

    # Move the scheduled opening to the past so Open may proceed.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")

    # 5. POST /admin/election/open with confirmation
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_open = client.post("/admin/election/open", data={
        "csrf_token": csrf,
        "confirm_open": "yes",
    })
    assert res_open.status_code == 200
    assert b"Election opened " in res_open.data

    # 6. POST /admin/election/extend without reason
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_ext_noreason = client.post("/admin/election/extend", data={
        "csrf_token": csrf,
        "new_closes_at": "2026-11-09 18:00:00",
        "reason": "",
    })
    assert res_ext_noreason.status_code == 200
    assert b"Give a reason to extend" in res_ext_noreason.data

    # 7. Dormant /admin/election/cap route is absent
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_cap = client.post("/admin/election/cap", data={
        "csrf_token": csrf,
        "daily_send_cap": "250",
    })
    assert res_cap.status_code == 404


def test_dashboard_and_actions_routes(client, app):
    raw_token, token_hash = login_admin(client, app, step_up=True)

    # 1. GET /admin/ (Dashboard)
    res_dash = client.get("/admin/")
    assert res_dash.status_code == 200
    assert b"Administrator Dashboard" in res_dash.data
    assert b'<meta http-equiv="refresh" content="45">' in res_dash.data
    # T226: turnout alone is no longer the whole dashboard. In draft it carries the registered /
    # voted / turnout figures plus an explicit "no results yet" candidate section.
    assert b"Registered Voters:" in res_dash.data
    assert b"Votes Cast:" in res_dash.data
    assert b"% Who Have Voted:" in res_dash.data
    assert b"Candidate Results" in res_dash.data
    assert b"No results yet" in res_dash.data
    assert b"result-votes" not in res_dash.data
    assert res_dash.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"

    # 2. GET /admin/actions (Audit Log)
    res_actions = client.get("/admin/actions")
    assert res_actions.status_code == 200
    assert b"Activity Log" in res_actions.data
    assert b"Signed in" in res_actions.data
    assert res_actions.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"


def test_settings_routes_get_and_post(client, app):
    raw_token, token_hash = login_admin(client, app, step_up=True)

    # 1. GET /admin/settings
    res_page = client.get("/admin/settings")
    assert res_page.status_code == 200
    assert b"<title>Settings - Student Election</title>" in res_page.data and b"<span>Settings</span>" in res_page.data
    assert b"Election Settings" not in res_page.data
    assert b"Change the Settings" in res_page.data
    assert b"Voting length (minutes):" in res_page.data
    assert b"Turnout Visibility Audience" not in res_page.data
    assert b'name="turnout_audience"' not in res_page.data
    assert res_page.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"

    # 2. POST /admin/settings without CSRF
    res_bad_csrf = client.post("/admin/settings", data={"session_minutes": "25"})
    assert res_bad_csrf.status_code == 400

    # 3. POST /admin/settings with valid updates
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_update = client.post("/admin/settings", data={
        "csrf_token": csrf,
        "session_minutes": "25",
    })
    assert res_update.status_code == 200
    assert b"Settings saved." in res_update.data

    # 4. Verify in DB via schema_owner (grace is derived: it follows the session window)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT session_minutes, grace_minutes, daily_send_cap FROM election;")
            assert cur.fetchone() == (25, 25, 300)
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'settings';")
            assert cur.fetchone()[0] == 1

    # The route refuses a crafted grace change instead of silently ignoring it.
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_grace = client.post("/admin/settings", data={
        "csrf_token": csrf,
        "grace_minutes": "15",
    })
    assert res_grace.status_code == 200
    assert b"extra time after closing is always the time per voter. You cannot set it." in res_grace.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (25, 25)

    # 5. Only the post-close results audience remains active.
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_aud = client.post("/admin/settings", data={
        "csrf_token": csrf,
        "results_audience": "admin_only",
    })
    assert res_aud.status_code == 200
    assert b"Settings saved." in res_aud.data

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT turnout_audience, results_audience FROM election;")
            assert cur.fetchone() == ("logged_in_voters", "admin_only")

    # Reset back to default
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_default = client.post("/admin/settings", data={
        "csrf_token": csrf,
        "results_audience": "voters",
    })
    assert res_default.status_code == 200
    assert b"Settings saved." in res_default.data

    # Invalid active audience value -> rejection
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_invalid = client.post("/admin/settings", data={
        "csrf_token": csrf,
        "results_audience": "invalid_audience_val",
    })
    assert res_invalid.status_code == 200
    assert b"Not saved: one number is too small or too big" in res_invalid.data

    # 6. Post-open refusal: open election then try modifying settings
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            from tests.helpers import force_open_election
            force_open_election(cur)

    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_post_open = client.post("/admin/settings", data={
        "csrf_token": csrf,
        "results_audience": "admin_only",
    })
    assert res_post_open.status_code == 200
    assert b"Settings can only be changed before the election opens." in res_post_open.data

    # GET /admin/settings now shows settings locked and freeze badge
    res_locked = client.get("/admin/settings")
    assert res_locked.status_code == 200
    assert b"Settings Fixed" in res_locked.data
    assert b"Settings are fixed." in res_locked.data
    assert b"fixed at opening" in res_locked.data


def test_t030_committed_tx_boundaries_for_touch_and_step_up(client, app, monkeypatch):
    """
    T030: Explicitly prove committed-transaction boundaries for admin_touch and admin_step_up
    before lifecycle calls, TOTP step-up requirement, and lifecycle transitions.
    """
    raw_token, token_hash = login_admin(client, app, step_up=False)

    # 1. Verify admin_touch commits in its own transaction before lifecycle view runs
    # We inspect last_seen_at before and after a route hit
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT last_seen_at FROM admin_session WHERE token_hash = %s;", (token_hash,))
            initial_seen = cur.fetchone()[0]

    res = client.get("/admin/election")
    assert res.status_code == 200

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT last_seen_at FROM admin_session WHERE token_hash = %s;", (token_hash,))
            touched_seen = cur.fetchone()[0]
            assert touched_seen >= initial_seen

    # 2. Step-up required on lifecycle route without step-up
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_open_no_stepup = client.post("/admin/election/open", data={
        "csrf_token": csrf,
        "confirm_open": "yes",
    })
    # T295: the page answers itself (no redirect that drops the form) and asks for the code beside the button
    assert res_open_no_stepup.status_code == 200
    assert b"Enter your authenticator code to open the election." in res_open_no_stepup.data

    # 3. Perform step-up and verify step_up_at commits in its own transaction
    totp = pyotp.TOTP(TEST_TOTP_SECRET).now()
    with app.app_context():
        step_csrf = app.csrf_manager.generate_token(f"admin_step_up_{token_hash.hex()}")
    res_step = client.post("/admin/step-up", data={
        "csrf_token": step_csrf,
        "totp": totp,
        "next": "/admin/election",
    })
    assert res_step.status_code == 303

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT step_up_at FROM admin_session WHERE token_hash = %s;", (token_hash,))
            step_up_at = cur.fetchone()[0]
            assert step_up_at is not None

    # 4. Schedule submission in draft (the chairman chooses the opening time and window)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT to_char((scheduled_opens_at + interval '1 hour') AT TIME ZONE 'Africa/Lagos',
                               'YYYY-MM-DD HH24:MI:SS')
                FROM election;
            """)
            official_opens_local = cur.fetchone()[0]
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_sched = client.post("/admin/election/schedule", data={
        "csrf_token": csrf,
        "scheduled_opens_at": official_opens_local,
        "window_minutes": "480",
    })
    assert res_sched.status_code == 200
    assert b"Schedule saved." in res_sched.data

    # 5. Independent roster and ballot freezes
    with app.app_context():
        r_csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res_rf = client.post("/admin/roster/freeze", data={
        "csrf_token": r_csrf,
        "confirm_freeze": "yes",
    })
    assert res_rf.status_code == 200
    assert b"Roster frozen." in res_rf.data

    with app.app_context():
        b_csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_bf = client.post("/admin/ballot/freeze", data={
        "csrf_token": b_csrf,
        "confirm_freeze": "yes",
    })
    assert res_bf.status_code == 303
    assert res_bf.headers["Location"] == "/admin/ballot"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT roster_frozen, ballot_frozen FROM election;")
            assert cur.fetchone() == (True, True)






def test_t192_admin_route_hardening(client, app):
    """
    T192: Harden admin route parameter handling, CSRF evaluation order, and ballot-freeze feedback:
    - Evaluate CSRF before calling admin_touch on POST routes
    - Surface admin_freeze_ballot rejection statuses in the ballot template
    - Dormant code-sending routes are absent from the dashboard
    """
    raw_token, token_hash = login_admin(client, app, step_up=True)

    # 1. Dormant code-sending links are absent from the dashboard
    res_dash = client.get("/admin/")
    assert res_dash.status_code == 200
    assert b'href="/admin/codes"' not in res_dash.data
    assert b"Batch Code Sender" not in res_dash.data
    assert b"Help Desk Issuance" not in res_dash.data

    # 2. Dormant code routes are absent
    for path in ("/admin/codes", "/admin/codes/helpdesk", "/admin/codes/void", "/admin/codes/send"):
        assert client.get(path).status_code == 404

    # 3. Evaluate CSRF before calling admin_touch on POST routes
    # Fast-forward session to near idle timeout and record last_seen_at
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE admin_session
                SET last_seen_at = clock_timestamp() - INTERVAL '10 minutes'
                WHERE token_hash = %s
                RETURNING last_seen_at;
            """, (token_hash,))
            seen_before = cur.fetchone()[0]

    # Attempt a POST with invalid/missing CSRF
    res_bad_csrf = client.post("/admin/election/extend", data={
        "csrf_token": "invalid_or_expired_csrf",
        "new_closes_at": "2026-11-09 18:00:00",
        "reason": "test",
    })
    assert res_bad_csrf.status_code == 400

    # Verify admin_touch was NOT called (last_seen_at was not updated)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT last_seen_at FROM admin_session WHERE token_hash = %s;", (token_hash,))
            seen_after = cur.fetchone()[0]
            assert seen_after == seen_before, "admin_touch was invoked before CSRF validation on POST!"

    # 4. Surface admin_freeze_ballot rejection statuses in the ballot template
    # Freeze the ballot once
    with app.app_context():
        csrf_ballot = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_freeze_1 = client.post("/admin/ballot/freeze", data={
        "csrf_token": csrf_ballot,
        "confirm_freeze": "yes",
    })
    assert res_freeze_1.status_code == 303

    # Attempt to freeze the already-frozen ballot again -> returns 200 with rejection message in template
    with app.app_context():
        csrf_ballot2 = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res_freeze_2 = client.post("/admin/ballot/freeze", data={
        "csrf_token": csrf_ballot2,
        "confirm_freeze": "yes",
    })
    assert res_freeze_2.status_code == 200
    assert b"Not frozen: it is already frozen." in res_freeze_2.data


def test_dormant_code_and_helpdesk_routes_are_absent(client):
    for path in ("/admin/codes", "/admin/codes/helpdesk", "/admin/codes/void", "/admin/codes/send"):
        res = client.get(path)
        assert res.status_code == 404, path
    res = client.post("/admin/codes/send", data={})
    assert res.status_code == 404


def test_active_config_has_no_code_hmac_or_gmail_credentials():
    from app.config import Config
    fields = set(Config.__dataclass_fields__)
    assert "voting_code_hmac_key" not in fields
    assert "gmail_address" not in fields
    assert "gmail_app_password" not in fields

    import app.config as config_module
    source = open(config_module.__file__, encoding="utf-8").read()
    assert "VOTING_CODE_HMAC_KEY" not in source
    assert "GMAIL_ADDRESS" not in source
    assert "GMAIL_APP_PASSWORD" not in source


def test_window_pages_show_chairman_windows_and_derived_grace_read_only(client, app):
    """T208: total and individual windows are chairman-set while draft; grace is read-only; no owner, cap or 17:20 text."""
    raw_token, token_hash = login_admin(client, app, step_up=True)

    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_session = client.post("/admin/settings", data={"csrf_token": csrf, "session_minutes": "12"})
    assert b"Settings saved." in res_session.data

    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    res_sched = client.post("/admin/election/schedule", data={
        "csrf_token": csrf,
        "scheduled_opens_at": "2030-03-04 08:15:00",
        "window_minutes": "95",
    })
    assert b"Schedule saved" in res_sched.data

    for path in ("/admin/election", "/admin/settings"):
        page = client.get(path)
        assert page.status_code == 200
        text = page.data.decode()
        assert "12 minutes" in text                      # individual session window
        assert "Extra Time After Closing:" in text       # derived grace, read-only
        assert "Always the same as Time Per Voter. You cannot set it." in text
        for stale in ("Owner-configured", "database owner", "official window", "17:20", "cap form",
                      "Daily Send Cap", "Daily send cap", "daily_send_cap", "official_"):
            assert stale not in text, f"{path} still shows {stale!r}"

    election_page = client.get("/admin/election").data.decode()
    assert "95 minutes" in election_page                 # total window, chairman-set
    assert 'value="2030-03-04T08:15"' in election_page  # schedule picker pre-filled from the database
    assert 'value="95"' in election_page
    assert "Set when voting opens" in election_page
    assert "Mon 4 Mar 2030, 10:02" not in election_page  # no scheduled-opening-based close estimate

    settings_page = client.get("/admin/settings").data.decode()
    assert 'name="grace_minutes"' not in settings_page   # grace is not an input
    assert 'name="daily_send_cap"' not in settings_page

    # A crafted daily_send_cap field is refused, not silently ignored.
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_settings_{token_hash.hex()}")
    res_cap = client.post("/admin/settings", data={"csrf_token": csrf, "daily_send_cap": "100"})
    assert res_cap.status_code == 200
    assert b"That is not an election setting." in res_cap.data



# ---------------------------------------------------------------------------
# T226: admin live (open) and final (closed) candidate results
# ---------------------------------------------------------------------------

import re  # noqa: E402
import hashlib  # noqa: E402
from pathlib import Path  # noqa: E402
from helpers import force_open_election  # noqa: E402

_T226_LOSSY = (Path(__file__).parent / "fixtures" / "candidate_images" / "lossy_400.webp").read_bytes()
_T226_DIGEST = hashlib.sha256(_T226_LOSSY).hexdigest()


def _seed_open_with_two_ballots(image_digest=None):
    """Open election; two voted voters whose ballots chose each position's first / second candidate."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            if image_digest:
                cur.execute("""
                    UPDATE choice SET image_path = %s, image_sha256 = %s
                    WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                                WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1);
                """, (f"candidates/{image_digest}.webp", image_digest))
            force_open_election(cur)
            for offset in (0, 1):
                cur.execute("""
                    INSERT INTO selection (election_id, position_id, choice_id)
                    SELECT p.election_id, p.id,
                           (SELECT c.id FROM choice c WHERE c.position_id = p.id
                            ORDER BY c.display_order OFFSET %s LIMIT 1)
                    FROM position p;
                """, (offset,))
            cur.execute("UPDATE voter SET has_voted = true "
                        "WHERE matric_number IN ('RUN/2026/0002', 'RUN/2026/0005');")


def _close_now():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")


def _volatile_free(html: bytes) -> str:
    """Page text without the per-request csrf token and server clock."""
    text = html.decode()
    text = re.sub(r'name="csrf_token" value="[^"]*"', 'name="csrf_token" value=""', text)
    return re.sub(r"<th scope=\"row\">Current Time:</th>\s*<td>[^<]*</td>", "", text)


def _vote_counts(html: bytes):
    return re.findall(r'<span class="choice-text">([^<]*)</span>\s*<strong class="result-votes">(\d+)</strong>',
                      html.decode())


def test_admin_dashboard_and_results_show_live_counts_while_open(client, app):
    login_admin(client, app, step_up=False)
    _seed_open_with_two_ballots()

    for path in ("/admin/", "/admin/results"):
        res = client.get(path)
        assert res.status_code == 200, path
        html = res.data.decode()
        assert 'content="45"' in html and "http-equiv=\"refresh\"" in html
        assert "Live tally" in html
        assert "Registered Voters:" in html and ">50<" in html
        assert "Votes Cast:" in html and ">2<" in html
        assert "% Who Have Voted:" in html and "4.0%" in html
        counts = _vote_counts(res.data)
        assert len(counts) > 3 and sum(int(v) for _, v in counts) == 6  # 2 ballots x 3 positions
        assert [v for _, v in counts].count("1") == 6
        lowered = html.lower()
        for forbidden in ("abstain", "is_abstain", "ballot_rows", "run/2026/", "@example", "matric",
                          "selection_id", "voter_id"):
            assert forbidden not in lowered, (path, forbidden)
        assert res.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"

    # The page reads counts without writing: no snapshot, no admin action beyond sessions.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM tally_snapshot;").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM admin_action WHERE action = 'certify_results';").fetchone()[0] == 0


def test_admin_results_after_close_come_from_get_tally(client, app):
    login_admin(client, app, step_up=False)
    _seed_open_with_two_ballots()
    live = _vote_counts(client.get("/admin/results").data)
    _close_now()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        tally = conn.execute("SELECT get_tally();").fetchone()[0]
        # get_tally is closed-only: the same call before close would have refused.
        assert tally["status"] == "ok"
    expected = [(c["label"], str(c["votes"])) for p in tally["positions"] for c in p["choices"]]

    for path in ("/admin/", "/admin/results"):
        res = client.get(path)
        assert res.status_code == 200
        html = res.data.decode()
        assert "Final tally" in html and "Live tally" not in html
        assert _vote_counts(res.data) == expected
        assert f"Votes Cast:</th>\n        <td>{tally['voted']}</td>" in html
    assert sorted(_vote_counts(client.get("/admin/results").data)) == sorted(live)


def test_admin_results_in_draft_show_no_counts_and_turnout_only(client, app):
    login_admin(client, app, step_up=False)
    for path in ("/admin/", "/admin/results"):
        res = client.get(path)
        assert res.status_code == 200
        assert b"No results yet" in res.data and b"result-votes" not in res.data
        assert b"Registered Voters:" in res.data


def test_two_admin_consoles_show_identical_results(client, app):
    login_admin(client, app, step_up=False)
    second = app.test_client()
    login_admin(second, app, step_up=False)
    _seed_open_with_two_ballots()
    for path in ("/admin/", "/admin/results"):
        assert _volatile_free(client.get(path).data) == _volatile_free(second.get(path).data), path
    _close_now()
    for path in ("/admin/", "/admin/results"):
        a, b = client.get(path), second.get(path)
        assert a.status_code == b.status_code == 200
        assert _volatile_free(a.data) == _volatile_free(b.data), path


def test_admin_results_require_a_session_and_are_get_only(client, app):
    res = client.get("/admin/results")
    assert res.status_code == 303 and res.headers["Location"] == "/admin/login"
    login_admin(client, app, step_up=False)
    assert client.post("/admin/results", data={}).status_code == 405


def test_admin_results_show_vetted_candidate_pictures_only(client, app, tmp_path):
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    (static / "candidates" / f"{_T226_DIGEST}.webp").write_bytes(_T226_LOSSY)
    app.static_folder = str(static)
    login_admin(client, app, step_up=False)
    _seed_open_with_two_ballots(image_digest=_T226_DIGEST)

    for path in ("/admin/", "/admin/results"):
        html = client.get(path).data.decode()
        assert html.count(f'src="/static/candidates/{_T226_DIGEST}.webp"') == 1, path
        assert 'width="400"' in html and all("http" not in src for src in re.findall(r'src="([^"]*)"', html))

    # A file that fails the digest/WebP checks is not shown; the candidate still is.
    (static / "candidates" / f"{_T226_DIGEST}.webp").write_bytes(b"not a webp")
    html = client.get("/admin/results").data.decode()
    assert "candidate-img" not in html and "result-votes" in html and 'class="site-logo"' in html and html.count("<img") == 1


# ---------------------------------------------------------------------------
# T227: chairman reconciliation, temporary addendum and stepped-up certification
# ---------------------------------------------------------------------------

def _results_csrf(app, token_hash):
    with app.app_context():
        return app.csrf_manager.generate_token(f"admin_results_{token_hash.hex()}")


def _snapshot_counts():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute(
            "SELECT (SELECT count(*) FROM tally_snapshot), (SELECT count(*) FROM reconciliation_snapshot);"
        ).fetchone()


def test_reconciliation_pages_and_certify_require_an_admin_session(client, app):
    for path in ("/admin/reconciliation", "/admin/reconciliation/addendum"):
        res = client.get(path)
        assert res.status_code == 303 and res.headers["Location"] == "/admin/login", path
    res = client.post("/admin/results/certify", data={"csrf_token": "x", "confirm_certify": "yes"})
    assert res.status_code == 303 and res.headers["Location"] == "/admin/login"
    assert _snapshot_counts() == (0, 0)


def test_reconciliation_and_addendum_before_close_say_so_and_offer_no_certify(client, app):
    login_admin(client, app, step_up=True)
    res = client.get("/admin/reconciliation")
    assert res.status_code == 200
    assert b"only after the election has closed" in res.data
    assert b"Certify Results" not in res.data and b"confirm_certify" not in res.data
    res = client.get("/admin/reconciliation/addendum")
    assert res.status_code == 200 and b"only after the election has closed" in res.data
    _seed_open_with_two_ballots()
    assert b"only after the election has closed" in client.get("/admin/reconciliation").data
    assert client.get("/admin/results/certify").status_code == 405


def test_reconciliation_page_is_redacted_and_shows_counts_hashes_and_assertions(client, app):
    login_admin(client, app, step_up=True)
    _seed_open_with_two_ballots()
    _close_now()
    res = client.get("/admin/reconciliation")
    assert res.status_code == 200
    html = res.data.decode()
    assert res.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"
    for expected in ("Every position has exactly one vote for each voter who voted", "Voters Who Voted:",
                     "Duplicate Votes Found:", "Votes Recorded per Position", "Late additions fingerprint (roster additions hash):",
                     "Administrator Activity", "Certify Results", "President"):
        assert expected in html, expected
    # A directly closed fixture skips close_election, so the page reports discrepancies honestly.
    assert "check(s) found a problem" in html and "All checks passed" not in html
    lowered = html.lower()
    for forbidden in ("run/2026/", "@example", "abstain", "observer", "send record", "help desk",
                      "voter_id", "selection_id", "delivery"):
        assert forbidden not in lowered, forbidden


def test_addendum_page_lists_additions_only_to_an_admin_session(client, app):
    login_admin(client, app, step_up=True)
    _seed_open_with_two_ballots()
    _close_now()
    assert b"There is no late additions list" in client.get("/admin/reconciliation/addendum").data  # direct close wrote none

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("""
            INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
            SELECT id, jsonb_build_object('additions', jsonb_build_array(jsonb_build_object(
                       'matric_number', 'ADD/T227/1', 'name', 'Synthetic Late Name',
                       'authorization_reference', 'Reg/T227/7',
                       'action_id', gen_random_uuid(), 'action_at', clock_timestamp(),
                       'voter_id', gen_random_uuid())),
                   'delivery_exceptions', '[]'::jsonb),
                   repeat('c', 64)
            FROM election;
        """)
    res = client.get("/admin/reconciliation/addendum")
    assert res.status_code == 200
    html = res.data.decode()
    for shown in ("ADD/T227/1", "Synthetic Late Name", "Reg/T227/7", ">Name<"):
        assert shown in html
    assert "Email" not in html and "email" not in html.lower()
    assert "delivery" not in html.lower() and "voter_id" not in html
    assert res.headers.get("Cache-Control") == "no-store, no-cache, must-revalidate, max-age=0"
    # The redacted reconciliation page never carries the identifying addendum.
    recon_html = client.get("/admin/reconciliation").data.decode()
    assert "ADD/T227/1" not in recon_html and "Synthetic Late Name" not in recon_html
    # T239: no other admin page or action listing carries the name either.
    for page in ("/admin/", "/admin/results", "/admin/actions", "/admin/roster", "/admin/reconciliation"):
        assert "Synthetic Late Name" not in client.get(page).data.decode(), page

    # A logged-out client sees nothing.
    assert app.test_client().get("/admin/reconciliation/addendum").status_code == 303


def test_certify_requires_csrf_confirmation_and_step_up_and_writes_nothing_without_them(client, app):
    raw_token, token_hash = login_admin(client, app, step_up=False)
    _seed_open_with_two_ballots()
    _close_now()

    bad_csrf = client.post("/admin/results/certify", data={"csrf_token": "bad", "confirm_certify": "yes"})
    assert bad_csrf.status_code == 400

    csrf = _results_csrf(app, token_hash)
    no_confirm = client.post("/admin/results/certify", data={"csrf_token": csrf})
    assert no_confirm.status_code == 400 and b"Tick the box" in no_confirm.data

    # Not stepped up: T300 answers on the same page and asks for the code beside the button (no redirect that
    # would drop the ticked confirmation); nothing is written.
    res = client.post("/admin/results/certify", data={"csrf_token": csrf, "confirm_certify": "yes"})
    assert res.status_code == 200
    assert b"Enter your authenticator code to certify the results." in res.data
    assert _snapshot_counts() == (0, 0)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        assert conn.execute(
            "SELECT count(*) FROM admin_action WHERE action = 'certify_results';").fetchone()[0] == 0


def test_certify_before_close_is_refused_without_a_snapshot(client, app):
    _, token_hash = login_admin(client, app, step_up=True)
    csrf = _results_csrf(app, token_hash)
    res = client.post("/admin/results/certify", data={"csrf_token": csrf, "confirm_certify": "yes"})
    assert res.status_code == 200
    assert b"can be certified only after the election has closed" in res.data
    assert _snapshot_counts() == (0, 0)


def test_no_observer_or_reporting_results_surface_is_provisioned(client, app):
    login_admin(client, app, step_up=True)
    for path in ("/reporting", "/reporting/results", "/observer", "/observer/results",
                 "/admin/observer", "/admin/reporting"):
        assert client.get(path).status_code == 404, path
    html = client.get("/admin/").data.decode().lower()
    assert "observer" not in html and "reporting" not in html


def test_certify_success_stores_snapshots_once_in_a_throwaway_database(app):
    """Permanent snapshots cannot be removed, so the successful path runs against a scratch copy."""
    from app.db import close_db_pools
    from test_voter_results_snapshot import SCRATCH, SUPERUSER, _close, _open_with_two_ballots as seed, _url

    close_db_pools()  # also lets CREATE DATABASE ... TEMPLATE copy voting_dev
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {SCRATCH} TEMPLATE voting_dev")
    scratch_app = None
    try:
        with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session, choice, position, voter;
                    DELETE FROM election;
                """)
                cur.execute(open("db/seed/test_election.sql").read())
                cur.execute("UPDATE election SET admin_idle_minutes = 15, step_up_minutes = 5;")
        seed(SCRATCH)
        _close(SCRATCH)

        cfg = Config(
            secret_key=b"test-secret-key-at-least-32-bytes-long!",
            database_url_voter=_url("voter_app", SCRATCH),
            database_url_admin=_url("admin_app", SCRATCH),
            election_timezone="Africa/Lagos",
            admin_password_hash=TEST_PASSWORD_HASH,
            admin_totp_secret=TEST_TOTP_SECRET,
        )
        scratch_app = create_app(cfg)
        client = scratch_app.test_client()
        _, token_hash = login_admin(client, scratch_app, step_up=False)
        with psycopg.connect(_url("admin_app", SCRATCH), autocommit=True) as conn:
            assert conn.execute("SELECT admin_step_up(%s);", (token_hash,)).fetchone()[0] == "ok"

        def counts():
            with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
                return conn.execute(
                    "SELECT (SELECT count(*) FROM tally_snapshot), (SELECT count(*) FROM reconciliation_snapshot),"
                    " (SELECT count(*) FROM admin_action WHERE action = 'certify_results');").fetchone()

        csrf = _results_csrf(scratch_app, token_hash)
        res = client.post("/admin/results/certify", data={"csrf_token": csrf, "confirm_certify": "yes"})
        assert res.status_code == 200
        html = res.data.decode()
        assert "Results certified" in html
        assert counts() == (1, 1, 1)
        with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
            tally_hash, recon_hash = conn.execute(
                "SELECT (SELECT payload_hash FROM tally_snapshot), (SELECT payload_hash FROM reconciliation_snapshot);"
            ).fetchone()
            attestation = conn.execute(
                "SELECT payload->'review_attestation' FROM reconciliation_snapshot;").fetchone()[0]
        assert tally_hash in html and recon_hash in html
        assert attestation["attested_by"] == "chairman" and attestation["outcome"] in (
            "no_discrepancy", "discrepancies_noted")

        again = client.post("/admin/results/certify", data={"csrf_token": _results_csrf(scratch_app, token_hash),
                                                            "confirm_certify": "yes"})
        assert again.status_code == 200 and b"Already certified. The saved copy has not changed." in again.data
        assert counts() == (1, 1, 1)
    finally:
        close_db_pools()
        with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")


# ---------------------------------------------------------------------------
# T228: admin and voter results are computed from the same committed closed state
# ---------------------------------------------------------------------------

def _t228_voter_login(client, app, matric):
    first = client.get("/")
    csrf_cookie = [c for c in first.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    resp = client.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    cookies = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_session=")]
    token = cookies[0].split(";")[0].split("=", 1)[1] if cookies else None
    if token:
        client.set_cookie("v_session", token)
    return resp, token


def test_admin_and_voter_results_pages_show_identical_candidate_rows(client, app):
    login_admin(client, app, step_up=False)
    _seed_open_with_two_ballots()
    _close_now()

    voter = app.test_client()
    resp, token = _t228_voter_login(voter, app, "RUN/2026/0003")
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/results") and token

    admin_rows = _vote_counts(client.get("/admin/results").data)
    voter_rows = _vote_counts(voter.get("/results").data)
    assert admin_rows and admin_rows == voter_rows
    # Same rows as the dashboard's candidate section, and as the two database entry points.
    assert _vote_counts(client.get("/admin/").data) == admin_rows
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        tally = conn.execute("SELECT get_tally();").fetchone()[0]
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        voted = conn.execute("SELECT voter_results(%s);", (hash_token(token),)).fetchone()[0]
    assert tally["positions"] == voted["positions"]
    assert [(c["label"], str(c["votes"])) for p in tally["positions"] for c in p["choices"]] == admin_rows
    # Neither page is a read of one stored results row: nothing was certified.
    assert _snapshot_counts() == (0, 0)

    # The voter page stays count-only while the admin page also carries turnout.
    voter_html = voter.get("/results").data.decode().lower()
    assert "turnout" not in voter_html and "registered" not in voter_html
    assert "% who have voted" in client.get("/admin/results").data.decode().lower()


def test_admin_only_audience_keeps_admin_results_and_refuses_the_voter(client, app):
    login_admin(client, app, step_up=False)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE election SET results_audience = 'admin_only';")  # draft-only setting
    _seed_open_with_two_ballots()
    _close_now()
    assert _vote_counts(client.get("/admin/results").data)
    voter = app.test_client()
    resp, token = _t228_voter_login(voter, app, "RUN/2026/0003")
    assert token is None
    assert b"result-votes" not in resp.data


def test_only_the_admin_pages_show_candidate_counts_before_close(client, app):
    login_admin(client, app, step_up=False)
    _seed_open_with_two_ballots()
    assert len(_vote_counts(client.get("/admin/results").data)) > 3
    voter = app.test_client()
    resp, token = _t228_voter_login(voter, app, "RUN/2026/0003")
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/ballot")
    for path in ("/", "/ballot", "/results"):
        page = voter.get(path)
        assert not _vote_counts(page.data), path
        assert b"result-votes" not in page.data, path
    anonymous = app.test_client()
    for path in ("/", "/results", "/verify"):
        assert not _vote_counts(anonymous.get(path).data), path


def test_admin_ballot_preview_marks_a_one_candidate_position_unopposed(client, app):
    # T235: unopposed status is derived from the candidate count; nothing is stored or added.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("""
            DELETE FROM choice WHERE id IN (
                SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                WHERE p.title = 'Vice President' ORDER BY c.display_order OFFSET 1);
        """)
    login_admin(client, app, step_up=True)
    html = client.get("/admin/ballot").get_data(as_text=True)
    assert html.count("Unopposed: the only candidate. Voters see them already selected.") == 1
    vp = html.split("Position 2: Vice President")[1].split("position-row")[0]
    assert "Unopposed: the only candidate" in vp
    pres = html.split("Position 1: President")[1].split("Position 2:")[0]
    assert "Unopposed" not in pres
    assert "Abstain" not in html and "is_abstain" not in html
    # No stored unopposed field: the editable JSON carries the candidate list only.
    assert "unopposed" not in html.split("ballot_json")[1].lower()


def _preview_screens(page_html):
    """Position titles of each voter screen in the admin preview frame, in screen order (T293)."""
    strip = re.search(r'<ol class="phone-screens"[^>]*>(.*?)</ol>\s*</div>', page_html, re.S).group(1)
    return [re.findall(r"<h3>Position \d+: ([^<]*)</h3>", slide) for slide in strip.split('<li class="screen-slide"')[1:]]


def test_t241_admin_ballot_round_trips_groups_and_previews_voter_screens(client, app):
    import html as html_lib
    import json
    raw_token, token_hash = login_admin(client, app, step_up=True)

    page = client.get("/admin/ballot")
    assert page.status_code == 200 and b"Preview of the saved ballot" in page.data and b"Voter Screen Preview" not in page.data
    text = html_lib.unescape(page.get_data(as_text=True))
    # Seed: President ungrouped; Vice President and General Secretary share group 1.
    exported = json.loads(re.search(r'<textarea[^>]*>(.*?)</textarea>', text, re.S).group(1))
    assert [p.get("group") for p in exported] == [None, 1, 1]
    assert "group" not in exported[0]
    assert _preview_screens(text) == [["President"], ["Vice President", "General Secretary"]]
    assert "Screen group" not in text

    # Partial and non-contiguous grouping saves and previews in voter order.
    edited = [dict(p) for p in exported]
    edited[0]["group"] = 5
    edited[1].pop("group")
    edited[2]["group"] = 5
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    saved = client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": json.dumps(edited)})
    assert saved.status_code == 303
    assert _preview_screens(html_lib.unescape(client.get("/admin/ballot").get_data(as_text=True))) == [
        ["President", "General Secretary"], ["Vice President"]]

    # An invalid group is refused by the database before any change.
    for bad in (0, -2, 1.5, "1", True):
        broken = [dict(p) for p in edited]
        broken[1]["group"] = bad
        with app.app_context():
            csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
        res = client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": json.dumps(broken)})
        assert res.status_code == 200 and b"Not saved: the ballot is not valid" in res.data
    assert _preview_screens(html_lib.unescape(client.get("/admin/ballot").get_data(as_text=True))) == [
        ["President", "General Secretary"], ["Vice President"]]


def test_t248_addendum_page_starts_with_a_plain_explanation_in_every_state(client, app):
    heading = "Voters added after the roster was frozen"
    explanation = ("This list shows only people added to the roster after it was frozen, each with an "
                   "approval reference. It does not show who voted or how anyone voted.")

    def check(html, expect_empty_line=False):
        assert heading in html and explanation in html
        # The heading and explanation come first in the page content, before any list or message.
        body = html.split("<main", 1)[1]
        assert body.index(heading) < body.index(explanation) < body.index("This list has names, so it is temporary.")
        assert ("No voters were added after the roster was frozen." in html) is expect_empty_line
        for banned in ("email", "delivery", "voter_id"):
            assert banned not in html.lower()

    login_admin(client, app, step_up=True)
    check(client.get("/admin/reconciliation/addendum").data.decode())  # before close

    _seed_open_with_two_ballots()
    _close_now()
    check(client.get("/admin/reconciliation/addendum").data.decode())  # closed, no addendum row

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("""
            INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
            SELECT id, jsonb_build_object('additions', '[]'::jsonb), repeat('d', 64) FROM election;
        """)
    check(client.get("/admin/reconciliation/addendum").data.decode(), expect_empty_line=True)  # empty list

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("SET voting.purge_identifying_data = 'active';")
        conn.execute("DELETE FROM reconciliation_addendum;")
        conn.execute("""
            INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
            SELECT id, jsonb_build_object('additions', jsonb_build_array(jsonb_build_object(
                       'matric_number', 'ADD/T248/1', 'name', 'Synthetic Late Name',
                       'authorization_reference', 'Reg/T248/1',
                       'action_id', gen_random_uuid(), 'action_at', clock_timestamp())),
                   'delivery_exceptions', '[]'::jsonb), repeat('e', 64)
            FROM election;
        """)
    html = client.get("/admin/reconciliation/addendum").data.decode()
    assert "ADD/T248/1" in html and "Reg/T248/1" in html
    check(html)
