"""Tests for site favicon and touch icon assets, routes, and template links."""

import io
from pathlib import Path
import pytest

# Pillow is an operator-only dependency (T249), deliberately absent from the runtime requirements and
# from the VM gate's fixed environment. Skip the whole module without it, as the other Pillow tests do.
pytest.importorskip("PIL", reason="Pillow not available (NOT VERIFIED)")

from PIL import Image  # noqa: E402

from app import create_app
from app.config import Config
from tests.test_admin_routes import (
    ADMIN_URL,
    OWNER_URL,
    TEST_PASSWORD_HASH,
    TEST_TOTP_SECRET,
    reset_test_election,
    login_admin,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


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
    return create_app(cfg)


@pytest.fixture
def client(app_instance):
    return app_instance.test_client()


def test_favicon_ico_root_route_and_content_type(client):
    """GET /favicon.ico must return 200 with an icon content-type and valid ICO frames."""
    resp = client.get("/favicon.ico")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] in ("image/vnd.microsoft.icon", "image/x-icon")
    assert resp.data.startswith(b"\x00\x00\x01\x00")

    # Check security headers
    assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    # Static asset exemption: no-store should not be present
    assert "no-store" not in resp.headers.get("Cache-Control", "")

    # Validate embedded icon sizes
    ico = Image.open(io.BytesIO(resp.data))
    assert ico.format == "ICO"
    sizes = ico.info.get("sizes", set())
    assert (16, 16) in sizes
    assert (32, 32) in sizes
    assert (48, 48) in sizes


def test_apple_touch_icon_root_route(client):
    """GET /apple-touch-icon.png returns 200 with image/png."""
    resp = client.get("/apple-touch-icon.png")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("image/png")
    im = Image.open(io.BytesIO(resp.data))
    assert im.format == "PNG"
    assert im.size == (180, 180)


@pytest.mark.parametrize(
    "path,expected_size,expected_mime",
    [
        ("/static/favicon.ico", None, ("image/vnd.microsoft.icon", "image/x-icon")),
        ("/static/apple-touch-icon.png", (180, 180), ("image/png",)),
        ("/static/header-logo.png", (80, 80), ("image/png",)),
    ],
)
def test_static_icon_files_return_200_and_correct_dimensions(client, path, expected_size, expected_mime):
    """Every generated icon file in /static/ must return 200 with correct mime type and dimensions."""
    resp = client.get(path)
    assert resp.status_code == 200
    content_type = resp.headers["Content-Type"].split(";")[0].strip()
    assert content_type in expected_mime

    im = Image.open(io.BytesIO(resp.data))
    if expected_size is not None:
        assert im.size == expected_size


def test_removed_icon_files_are_gone(client):
    """icon-192.png and icon-512.png are deleted and return 404."""
    for filename in ("icon-192.png", "icon-512.png"):
        file_path = REPO_ROOT / "app" / "static" / filename
        assert not file_path.exists(), f"{filename} still exists on disk"
        resp = client.get(f"/static/{filename}")
        assert resp.status_code == 404


def test_header_logo_present_on_voter_and_admin_pages(client):
    """Voter and admin pages must show the decorative header logo with explicit dimensions and empty alt attribute."""
    test_paths = ["/", "/admin/login", "/not-open", "/closed", "/verify"]

    for path in test_paths:
        resp = client.get(path)
        assert resp.status_code == 200, f"Path {path} returned status {resp.status_code}"
        html = resp.data.decode("utf-8")
        assert '<img class="site-logo" src="/static/header-logo.png" alt="" width="40" height="40">' in html
        # Logo is unlinked (not wrapped in <a>)
        assert '<a href="/" class="site-logo"' not in html
        assert '<a href="/"><img class="site-logo"' not in html
        # Title text is preserved
        assert '<div class="site-title">' in html
        assert 'alt=""' in html


def test_pages_contain_icon_link_tags(client):
    """Voter and admin pages must include the link tags referencing the self-hosted icons, and NOT the removed large png icons."""
    test_paths = ["/", "/admin/login", "/not-open", "/closed", "/verify"]

    expected_links = [
        '<link rel="icon" type="image/x-icon" href="/favicon.ico">',
        '<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png">',
    ]
    removed_links = [
        '<link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png">',
        '<link rel="icon" type="image/png" sizes="512x512" href="/static/icon-512.png">',
    ]

    for path in test_paths:
        resp = client.get(path)
        assert resp.status_code == 200, f"Path {path} returned status {resp.status_code}"
        html = resp.data.decode("utf-8")
        for link in expected_links:
            assert link in html, f"Missing {link} in HTML of {path}"
        for link in removed_links:
            assert link not in html, f"Unexpected {link} in HTML of {path}"
        assert "/static/icon-192.png" not in html
        assert "/static/icon-512.png" not in html


# The removed icons were 50,067 bytes (icon-192.png) and 282,045 bytes (icon-512.png). The largest
# legitimate site image is apple-touch-icon.png at 44,849 bytes. 48,000 sits between them: it fails
# both removed files and passes every current image with about 3 KB of headroom. Candidate pictures
# (app/static/candidates) are a separate, legitimate class capped at 100 KB by validate_image.
SITE_IMAGE_LIMIT = 48_000
CANDIDATE_IMAGE_LIMIT = 100 * 1024
IMAGE_SUFFIXES = {".png", ".ico", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}


def test_no_large_source_image_in_served_tree():
    """No oversized source image (the removed 50 KB and 282 KB icons, the 1.37 MB logo) is served."""
    static_root = REPO_ROOT / "app" / "static"
    candidates_root = static_root / "candidates"
    for file_path in static_root.rglob("*"):
        if not file_path.is_file():
            continue
        size = file_path.stat().st_size
        assert "ORG_TAG" not in file_path.name
        # No static file of any kind should be anywhere near 400 KB
        assert size < 400_000, f"File {file_path} is unexpectedly large: {size} bytes"
        if file_path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        limit = CANDIDATE_IMAGE_LIMIT if candidates_root in file_path.parents else SITE_IMAGE_LIMIT
        assert size <= limit, f"Image {file_path} is {size} bytes, over its {limit} byte limit"
