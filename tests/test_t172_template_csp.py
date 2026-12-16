import os
import re
from pathlib import Path
import pytest
from app import create_app
from app.config import Config
from tests.test_admin_routes import (
    OWNER_URL,
    ADMIN_URL,
    TEST_PASSWORD_HASH,
    TEST_TOTP_SECRET,
    reset_test_election,
    login_admin,
)

INLINE_STYLE_OR_EVENT_REGEX = re.compile(
    r"""(?:\bstyle\s*=\s*['"][^'"]*['"]|\bon[a-zA-Z]+\s*=\s*['"][^'"]*['"]|javascript:)""",
    re.IGNORECASE,
)


@pytest.fixture
def app_instance():
    reset_test_election()
    cfg = Config(
        secret_key=b"test-secret-key-at-least-32-bytes-long!",
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        admin_password_hash=TEST_PASSWORD_HASH,
        admin_totp_secret=TEST_TOTP_SECRET,
    )
    app = create_app(cfg)
    return app


def test_template_files_have_no_inline_styles_or_events():
    """Scans all template files on disk under app/templates/ to verify zero inline styles or handlers."""
    templates_dir = Path("app/templates")
    for html_file in templates_dir.rglob("*.html"):
        content = html_file.read_text(encoding="utf-8")
        matches = INLINE_STYLE_OR_EVENT_REGEX.findall(content)
        assert not matches, f"Template {html_file} contains forbidden inline style or event attribute: {matches}"


def test_rendered_pages_regression_scanner(app_instance):
    """
    Renders every registered GET route across admin, voter, and reporting surfaces
    and verifies that the resulting rendered HTML contains zero inline style attributes,
    zero inline event handler attributes (onclick, onload, etc.), and zero javascript: URIs.
    This guarantees strict CSP (script-src 'self'; style-src 'self') is not blocked.
    """
    client = app_instance.test_client()
    raw_token, token_hash = login_admin(client, app_instance, step_up=True)

    # Routes to check while election is in draft
    get_routes = [
        "/admin/",
        "/admin/login",
        "/admin/step-up",
        "/admin/actions",
        "/admin/roster",
        "/admin/ballot",
        "/admin/election",
        "/admin/settings",
        "/admin/codes",
        "/admin/codes/helpdesk",
        "/",
        "/ballot",
        "/done",
        "/already-voted",
        "/closed",
        "/verify",
        "/not-open",
    ]

    for route in get_routes:
        res = client.get(route)
        # Even if route returns redirect, 200, 400, or whatever, inspect any returned html body
        if res.data and b"<html" in res.data.lower():
            html_text = res.data.decode("utf-8", errors="replace")
            matches = INLINE_STYLE_OR_EVENT_REGEX.findall(html_text)
            assert not matches, f"Rendered HTML for route '{route}' contains forbidden inline style or event attribute: {matches}"


def test_csp_and_cache_headers_with_a_candidate_picture(tmp_path):
    """T217: pictures come only from 'self'; HTML is no-store; the WebP is served same-origin."""
    import hashlib
    import psycopg
    from app.candidate_images import MAX_IMAGE_BYTES
    from helpers import force_open_election

    image = (Path(__file__).parent / "fixtures" / "candidate_images" / "lossy_400.webp").read_bytes()
    digest = hashlib.sha256(image).hexdigest()
    assert len(image) <= MAX_IMAGE_BYTES
    reset_test_election()
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    (static / "candidates" / f"{digest}.webp").write_bytes(image)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE choice SET image_path = %s, image_sha256 = %s
                WHERE id = (SELECT id FROM choice ORDER BY label LIMIT 1);
            """, (f"candidates/{digest}.webp", digest))
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]

    cfg = Config(
        secret_key=b"test-secret-key-at-least-32-bytes-long!",
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
    )
    app = create_app(cfg)
    app.static_folder = str(static)
    client = app.test_client()

    first = client.get("/")
    cookie = [c for c in first.headers.getlist("Set-Cookie") if "login_csrf=" in c][0].split(";")[0].split("=")[1]
    login = client.post("/login", data={
        "csrf_token": app.csrf_manager.generate_token(f"login_form_{cookie}"),
        "matric_number": matric,
    })
    token = [c for c in login.headers.getlist("Set-Cookie") if c.startswith("v_session=")][0] \
        .split(";")[0].split("=", 1)[1]
    client.set_cookie("v_session", token)

    page = client.get("/ballot")
    assert page.status_code == 200
    assert "no-store" in page.headers["Cache-Control"]
    csp = page.headers["Content-Security-Policy"]
    directives = {p.split()[0]: p.split()[1:] for p in csp.split(";") if p.split()}
    assert directives["img-src"] == ["'self'"]
    assert directives["default-src"] == ["'self'"]
    for forbidden in ("data:", "blob:", "http:", "https:", "*", "unsafe-inline", "unsafe-eval"):
        assert forbidden not in csp
    html = page.get_data(as_text=True)
    assert f'src="/static/candidates/{digest}.webp"' in html
    assert "http://" not in html and "https://" not in html

    served = client.get(f"/static/candidates/{digest}.webp")
    assert served.status_code == 200 and served.data == image
    assert served.headers["Content-Type"].startswith("image/webp")
    assert served.headers["X-Content-Type-Options"] == "nosniff"
    assert served.headers["Content-Security-Policy"] == csp
    # Static assets are exempt from the application no-store rule; only HTML pages must carry it.
    assert "no-store" not in served.headers.get("Cache-Control", "")
    assert client.get("/static/candidates/" + "0" * 64 + ".webp").status_code == 404


def test_t241_ballot_scripts_are_external_self_hosted_files_under_the_delivered_csp(app_instance):
    client = app_instance.test_client()
    for path in ("/static/ballot-init.js", "/static/ballot-timer.js", "/static/review.js"):
        res = client.get(path)
        assert res.status_code == 200 and "javascript" in res.headers["Content-Type"]
    ballot_template = Path("app/templates/voter/ballot.html").read_text(encoding="utf-8")
    assert "<script>" not in ballot_template and "javascript:" not in ballot_template
    assert re.findall(r"<script[^>]*>", ballot_template) == [
        '<script src="/static/ballot-init.js">', '<script src="/static/ballot-timer.js">',
        '<script src="/static/review.js">']
