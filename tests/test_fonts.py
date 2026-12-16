"""Self-hosted site font (Source Sans 3, Latin subset, variable weight): files, licence, serving,
cache headers, CSS wiring and the Content-Security-Policy.

Why Source Sans 3 and not Plus Jakarta Sans: in Plus Jakarta Sans a capital I and a lowercase l are the
same plain bar (the l is 12 units of 1000 taller), so they cannot be told apart. Source Sans 3 gives the
l a tail, and its digits share one advance width. test_i_and_l_differ_in_the_shipped_font keeps that
property under test.
"""
import hashlib
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from app import create_app
from app.config import Config
from tests.test_admin_routes import (
    ADMIN_URL,
    TEST_PASSWORD_HASH,
    TEST_TOTP_SECRET,
    reset_test_election,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
FONT_DIR = APP_DIR / "static" / "fonts"
CSS = (APP_DIR / "static" / "app.css")
FONT_FILENAME = "SourceSans3-Variable.19143dca.woff2"
FONT_URL = f"/static/fonts/{FONT_FILENAME}"
IMMUTABLE = "public, max-age=31536000, immutable"
NO_STORE = "no-store, no-cache, must-revalidate, max-age=0"


@pytest.fixture
def app_instance():
    reset_test_election()
    return create_app(Config(
        secret_key=b"test-secret-key-at-least-32-bytes-long!",
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        admin_password_hash=TEST_PASSWORD_HASH,
        admin_totp_secret=TEST_TOTP_SECRET,
    ))


@pytest.fixture
def client(app_instance):
    return app_instance.test_client()


def _font_stack():
    match = re.search(r"--font-family\s*:\s*([^;]+);", CSS.read_text(encoding="utf-8"))
    assert match, "--font-family not found in app.css"
    return [part.strip().strip("'\"") for part in match.group(1).split(",")]


# --- files and licence -------------------------------------------------------------------------

def test_font_file_is_a_woff2_whose_name_carries_its_content_hash():
    data = (FONT_DIR / FONT_FILENAME).read_bytes()
    assert data[:4] == b"wOF2"
    assert 0 < len(data) < 100_000
    digest = hashlib.sha256(data).hexdigest()
    assert FONT_FILENAME == f"SourceSans3-Variable.{digest[:8]}.woff2"


def test_only_the_shipped_font_and_its_licence_are_in_the_fonts_folder():
    assert sorted(p.name for p in FONT_DIR.iterdir()) == sorted([FONT_FILENAME, "OFL.txt"])


def test_licence_text_and_copyright_notice_ship_with_the_font():
    text = (FONT_DIR / "OFL.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in text
    assert "Copyright 2023 Adobe" in text and "Reserved Font Name 'Source'" in text
    assert "Source Sans 3" in text


# --- serving and cache headers -----------------------------------------------------------------

def test_font_is_served_200_with_the_woff2_content_type(client):
    resp = client.get(FONT_URL)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].split(";")[0] == "font/woff2"
    assert resp.data == (FONT_DIR / FONT_FILENAME).read_bytes()


def test_font_files_alone_get_the_long_immutable_cache_header(client):
    assert client.get(FONT_URL).headers["Cache-Control"] == IMMUTABLE
    assert client.get("/static/fonts/OFL.txt").headers["Cache-Control"] == IMMUTABLE


def test_a_conditional_request_for_the_font_keeps_the_cache_header(client):
    first = client.get(FONT_URL)
    etag = first.headers.get("ETag")
    assert etag
    again = client.get(FONT_URL, headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["Cache-Control"] == IMMUTABLE


def test_a_missing_font_is_never_cached_as_immutable(client):
    resp = client.get("/static/fonts/Missing-Font.deadbeef.woff2")
    assert resp.status_code == 404
    assert "immutable" not in resp.headers.get("Cache-Control", "")
    assert "max-age=31536000" not in resp.headers.get("Cache-Control", "")


def test_the_font_rule_is_not_a_loose_prefix_match(client):
    # Only /static/fonts/ itself; look-alike paths keep the headers they had before.
    for path in ("/static/fontsx/anything", "/static/other/fonts/x.woff2", "/static/fonts"):
        resp = client.get(path)
        assert "immutable" not in resp.headers.get("Cache-Control", ""), path


def test_other_static_files_keep_their_existing_cache_headers(client):
    for path in ("/static/app.css", "/static/header-logo.png", "/static/review.js", "/favicon.ico",
                 "/apple-touch-icon.png"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        cc = resp.headers.get("Cache-Control", "")
        assert "immutable" not in cc and "max-age=31536000" not in cc and "public" not in cc, path
        assert "no-store" not in cc, path  # static files were never no-store; that is unchanged


def test_application_pages_stay_no_store(client):
    for path in ("/", "/not-open", "/closed", "/verify", "/healthz", "/health", "/admin/login", "/no-such-page"):
        resp = client.get(path)
        assert resp.headers.get("Cache-Control") == NO_STORE, path
        assert resp.headers.get("Pragma") == "no-cache", path
        assert resp.headers.get("Expires") == "0", path


def test_csp_is_unchanged_and_names_no_outside_origin(client):
    csp = client.get("/").headers["Content-Security-Policy"]
    assert csp == ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
                   "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
    assert "font-src" not in csp and "http" not in csp


# --- CSS wiring and "no outside font" ---------------------------------------------------------

def test_font_face_points_only_at_the_local_file_and_swaps():
    css = CSS.read_text(encoding="utf-8")
    blocks = re.findall(r"@font-face\s*\{([^}]*)\}", css)
    assert len(blocks) == 1
    block = blocks[0]
    assert re.search(r"font-family\s*:\s*'Source Sans 3'", block)
    assert re.findall(r"url\(([^)]*)\)", block) == [f"'{FONT_URL}'"]
    assert re.search(r"format\('woff2'\)", block)
    assert re.search(r"font-display\s*:\s*swap", block)
    assert re.search(r"font-weight\s*:\s*200 900", block)
    assert (APP_DIR / FONT_URL.lstrip("/")).is_file()


def test_font_stack_starts_with_the_site_font_and_ends_with_a_generic_family():
    stack = _font_stack()
    assert stack[0] == "Source Sans 3"
    assert stack[-1] == "sans-serif"
    assert "system-ui" in stack and "Arial" in stack  # fallbacks kept for the swap period


def test_no_outside_font_url_in_any_template_or_stylesheet():
    files = list((APP_DIR / "templates").rglob("*.html")) + list((APP_DIR / "static").glob("*.css")) \
        + list((APP_DIR / "static").glob("*.js"))
    assert files
    forbidden = re.compile(r"@import|url\(\s*['\"]?(https?:)?//|googleapis|gstatic|fonts\.com|typekit|"
                           r"cdnjs|jsdelivr|unpkg|rel=[\"']?preload|rel=[\"']?preconnect|rel=[\"']?dns-prefetch",
                           re.IGNORECASE)
    for path in files:
        hit = forbidden.search(path.read_text(encoding="utf-8"))
        assert hit is None, f"{path.relative_to(REPO_ROOT)}: {hit.group(0)}"


def test_shared_button_rule_inherits_the_site_font():
    # A <button> does not inherit font-family by default (browsers give it system UI / Arial), so the shared
    # .btn rule must say so; a.btn already inherits.
    css = CSS.read_text(encoding="utf-8")
    rule = re.search(r"(?m)^\.btn\s*\{([^}]*)\}", css)
    assert rule, "shared .btn rule not found"
    assert re.search(r"font-family\s*:\s*inherit\s*;", rule.group(1))


def test_monospace_and_tabular_digits_are_left_alone():
    css = CSS.read_text(encoding="utf-8")
    assert re.search(r"\.code-input\s*\{[^}]*font-family\s*:\s*monospace", css)
    assert re.search(r"\.result-votes\s*\{[^}]*font-variant-numeric\s*:\s*tabular-nums", css)
    assert css.count("font-variant-numeric: tabular-nums") >= 3


def test_i_and_l_differ_in_the_shipped_font():
    ttlib = pytest.importorskip("fontTools.ttLib", reason="fontTools not installed (NOT VERIFIED)")
    pytest.importorskip("brotli", reason="brotli not installed, cannot read woff2 (NOT VERIFIED)")
    from fontTools.pens.boundsPen import BoundsPen
    font = ttlib.TTFont(FONT_DIR / FONT_FILENAME)
    glyphs, cmap = font.getGlyphSet(), font.getBestCmap()

    def bounds(ch):
        pen = BoundsPen(glyphs)
        glyphs[cmap[ord(ch)]].draw(pen)
        return pen.bounds

    (il, ib, ir, it), (ll, lb, lr, lt) = bounds("I"), bounds("l")
    assert ib == 0 and lb < 0, "the l descends into a tail; the capital I is a plain bar on the baseline"
    assert (lr - ll) > (ir - il) * 1.4, "the l tail makes its shape much wider than the bar of the I"
    assert len({font["hmtx"][cmap[ord(c)]][0] for c in "0123456789"}) == 1, "digits share one advance width"
    # 0 and O differ, and 1 differs from I
    assert bounds("O")[2] - bounds("O")[0] > (bounds("0")[2] - bounds("0")[0]) * 1.25
    assert bounds("1")[2] - bounds("1")[0] > (ir - il) * 2


# --- the real browser, under the delivered CSP ------------------------------------------------

def _playwright_available():
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_font_loads_in_chromium_under_the_csp_with_no_outside_request(app_instance):
    server = make_server("127.0.0.1", 0, app_instance, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(["node", str(Path(__file__).parent / "browser" / "fonts.js"),
                              f"http://localhost:{server.server_port}"],
                             capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-800:]
    out = json.loads(run.stdout.strip().splitlines()[-1])
    assert {"family": "Source Sans 3", "status": "loaded"} in [
        {"family": f["family"].strip("'\""), "status": f["status"]} for f in out["faces"]]
    assert out["bodyFamily"].startswith('"Source Sans 3"')
    assert out["cspViolations"] == []
    assert out["foreignRequests"] == []
    assert out["fontRequests"] == [FONT_URL]
    assert len(out["tabularDigitWidths"]) == 1
