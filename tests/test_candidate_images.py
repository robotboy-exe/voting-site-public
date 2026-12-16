"""T216: operator-preloaded candidate pictures.

Unit tests for app/candidate_images.py (static-root containment, WebP bytes, size,
filename and digest) and route tests for the admin ballot page and the voter ballot.
The fixtures in tests/fixtures/candidate_images are real encoder output.
"""

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

import psycopg
import pytest
from werkzeug.security import generate_password_hash

from app import candidate_images as ci
from app import create_app
from app.config import Config
from app.security import hash_token
from helpers import force_open_election

FIXTURES = Path(__file__).parent / "fixtures" / "candidate_images"
LOSSY = (FIXTURES / "lossy_400.webp").read_bytes()
LOSSLESS = (FIXTURES / "lossless_300x200.webp").read_bytes()
EXTENDED = (FIXTURES / "vp8x_alpha_400.webp").read_bytes()

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def place(root: Path, data: bytes, directory="candidates", name=None) -> str:
    """Write data under root as <directory>/<sha256>.webp and return the relative path."""
    digest = name or sha(data)
    target = root / directory / f"{digest}.webp"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return f"{directory}/{digest}.webp"


def padded_extended(total: int) -> bytes:
    """A valid extended WebP padded with a trailing JUNK chunk to exactly total bytes."""
    base = EXTENDED
    extra = total - len(base)
    assert extra >= 8 and extra % 2 == 0
    body = base[8:] + b"JUNK" + (extra - 8).to_bytes(4, "little") + b"\x00" * (extra - 8)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


# ---------------------------------------------------------------------------
# WebP header parsing
# ---------------------------------------------------------------------------

def test_dimensions_are_read_from_real_lossy_lossless_and_extended_files():
    assert ci.webp_dimensions(LOSSY) == (400, 400)
    assert ci.webp_dimensions(LOSSLESS) == (300, 200)
    assert ci.webp_dimensions(EXTENDED) == (400, 400)


@pytest.mark.parametrize("data", [
    b"",
    b"not an image at all, but long enough to pass any length check 0123456789",
    b"\x89PNG\r\n\x1a\n" + b"\x00" * 60,
    LOSSY[:20],                                    # truncated
    LOSSY[:-1],                                    # RIFF size no longer matches
    LOSSY + b"\x00",                               # trailing byte
    b"RIFF" + LOSSY[4:8] + b"WAVE" + LOSSY[12:],   # wrong form type
    LOSSY[:12] + b"ABCD" + LOSSY[16:],             # unknown first chunk
])
def test_non_webp_and_malformed_bytes_have_no_dimensions(data):
    assert ci.webp_dimensions(data) is None


# ---------------------------------------------------------------------------
# validate_image
# ---------------------------------------------------------------------------

def test_valid_file_passes_and_reports_size_digest_and_dimensions(tmp_path):
    path = place(tmp_path, LOSSY)
    check = ci.validate_image(path, sha(LOSSY), tmp_path)
    assert check.ok and check.reason is None
    assert (check.path, check.sha256, check.size) == (path, sha(LOSSY), len(LOSSY))
    assert check.dimensions == (400, 400)


def test_nested_relative_directory_is_allowed(tmp_path):
    path = place(tmp_path, LOSSLESS, directory="candidates/2026")
    check = ci.validate_image(path, sha(LOSSLESS), tmp_path)
    assert check.ok and check.dimensions == (300, 200)


def test_no_picture_is_valid_and_half_metadata_is_not(tmp_path):
    assert ci.validate_image(None, None, tmp_path).ok
    assert ci.validate_image("candidates/x.webp", None, tmp_path).reason == "incomplete_metadata"
    assert ci.validate_image(None, "a" * 64, tmp_path).reason == "incomplete_metadata"
    assert ci.validate_image(5, "a" * 64, tmp_path).reason == "bad_metadata_type"
    assert ci.validate_image("candidates/x.webp", 5, tmp_path).reason == "bad_metadata_type"


@pytest.mark.parametrize("digest", ["a" * 63, "a" * 65, "A" * 64, "g" * 64, ""])
def test_bad_digest_is_rejected(tmp_path, digest):
    assert ci.validate_image(f"candidates/{'a' * 64}.webp", digest, tmp_path).reason == "bad_digest"


@pytest.mark.parametrize("path", [
    "https://example.com/{d}.webp",
    "http://example.com/{d}.webp",
    "//example.com/{d}.webp",
    "/{d}.webp",
    "/etc/{d}.webp",
    "../{d}.webp",
    "candidates/../{d}.webp",
    "candidates/./{d}.webp",
    "candidates\\{d}.webp",
    "candidates/{d}.png",
    "candidates/{d}.webp.png",
    "candidates/{d}.WEBP",
    "candidates/{d}.webp?x=1",
    "candidates/{d}.webp#frag",
    "candidates/{d}.webp\n",
    "Candidates/{d}.webp",
    "data:image/webp;base64,AAAA",
    "{d}",
    "",
])
def test_remote_absolute_traversal_and_malformed_paths_are_rejected(tmp_path, path):
    digest = "a" * 64
    check = ci.validate_image(path.format(d=digest), digest, tmp_path)
    assert not check.ok and check.reason == "bad_path"


def test_filename_must_be_the_digest(tmp_path):
    check = ci.validate_image(f"candidates/{'b' * 64}.webp", "a" * 64, tmp_path)
    assert check.reason == "filename_not_digest"


def test_missing_file_and_directory_are_rejected(tmp_path):
    digest = sha(LOSSY)
    assert ci.validate_image(f"candidates/{digest}.webp", digest, tmp_path).reason == "missing_file"
    (tmp_path / "candidates" / f"{digest}.webp").mkdir(parents=True)
    assert ci.validate_image(f"candidates/{digest}.webp", digest, tmp_path).reason == "missing_file"


def test_symlink_escaping_the_static_root_is_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.webp").write_bytes(LOSSY)
    root = tmp_path / "static"
    (root / "candidates").mkdir(parents=True)
    digest = sha(LOSSY)
    (root / "candidates" / f"{digest}.webp").symlink_to(outside / "real.webp")
    check = ci.validate_image(f"candidates/{digest}.webp", digest, root)
    assert not check.ok and check.reason == "outside_static_root"

    (root / "linked").symlink_to(outside, target_is_directory=True)
    (outside / f"{digest}.webp").write_bytes(LOSSY)
    assert ci.validate_image(f"linked/{digest}.webp", digest, root).reason == "outside_static_root"


def test_symlink_that_stays_inside_the_static_root_is_allowed(tmp_path):
    root = tmp_path / "static"
    (root / "store").mkdir(parents=True)
    digest = sha(LOSSY)
    (root / "store" / "real.bin").write_bytes(LOSSY)
    (root / "candidates").mkdir()
    (root / "candidates" / f"{digest}.webp").symlink_to(root / "store" / "real.bin")
    assert ci.validate_image(f"candidates/{digest}.webp", digest, root).ok


def test_size_limit_is_100_kb_inclusive(tmp_path):
    exactly = padded_extended(100 * 1024)
    assert len(exactly) == 102400
    assert ci.validate_image(place(tmp_path, exactly), sha(exactly), tmp_path).ok

    over = padded_extended(100 * 1024 + 2)
    check = ci.validate_image(place(tmp_path, over), sha(over), tmp_path)
    assert not check.ok and check.reason == "too_large"

    huge = b"\x00" * (5 * 1024 * 1024)
    check = ci.validate_image(place(tmp_path, huge), sha(huge), tmp_path)
    assert check.reason == "too_large"


@pytest.mark.parametrize("data", [
    b"\x89PNG\r\n\x1a\n" + b"\x00" * 100,
    b"plain text pretending to be a picture, long enough to look like a header....",
    LOSSY[:-4],
    b"",
])
def test_non_webp_bytes_under_a_matching_digest_name_are_rejected(tmp_path, data):
    check = ci.validate_image(place(tmp_path, data), sha(data), tmp_path)
    assert not check.ok and check.reason == "not_webp"


def test_digest_mismatch_is_rejected_even_for_a_real_webp(tmp_path):
    claimed = sha(LOSSLESS)
    path = place(tmp_path, LOSSY, name=claimed)   # LOSSY bytes under LOSSLESS digest name
    check = ci.validate_image(path, claimed, tmp_path)
    assert not check.ok and check.reason == "digest_mismatch"


def test_cached_validation_notices_a_changed_file(tmp_path):
    path = place(tmp_path, LOSSY)
    digest = sha(LOSSY)
    assert ci.validate_image_cached(path, digest, tmp_path).ok
    assert ci.validate_image_cached(path, digest, tmp_path).ok
    (tmp_path / path).write_bytes(LOSSY + b"\x00")
    assert ci.validate_image_cached(path, digest, tmp_path).reason in ("not_webp", "digest_mismatch")
    (tmp_path / path).unlink()
    assert ci.validate_image_cached(path, digest, tmp_path).reason == "missing_file"


def test_list_preloaded_reports_each_digest_named_file(tmp_path):
    good = place(tmp_path, LOSSY)
    bad_name = place(tmp_path, LOSSLESS, name=sha(LOSSY)[:-1] + ("0" if sha(LOSSY)[-1] != "0" else "1"))
    (tmp_path / "candidates" / "notes.txt").write_text("ignored")
    (tmp_path / "candidates" / "photo.webp").write_bytes(LOSSY)   # not digest-named: ignored
    listing = {c.path: c for c in ci.list_preloaded(tmp_path)}
    assert set(listing) == {good, bad_name}
    assert listing[good].ok and listing[good].dimensions == (400, 400)
    assert listing[bad_name].reason == "digest_mismatch"
    assert ci.list_preloaded(tmp_path / "nowhere") == []


def test_ballot_image_problems_names_position_and_candidate(tmp_path):
    ok = place(tmp_path, LOSSY)
    positions = [
        {"title": "Chair", "choices": [
            {"label": "A", "image_path": ok, "image_sha256": sha(LOSSY)},
            {"label": "B"},
            {"label": "C", "image_path": f"candidates/{'c' * 64}.webp", "image_sha256": "c" * 64},
            {"label": "D", "image_path": "https://x.example/" + "d" * 64 + ".webp",
             "image_sha256": "d" * 64},
        ]},
    ]
    assert ci.ballot_image_problems(positions, tmp_path) == [
        ("Chair", "C", "missing_file"),
        ("Chair", "D", "bad_path"),
    ]
    assert ci.ballot_image_problems("junk", tmp_path) == []


# ---------------------------------------------------------------------------
# Routes: admin ballot page
# ---------------------------------------------------------------------------

def _reset_election():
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


@pytest.fixture
def web(tmp_path):
    """An app whose static folder is an isolated temp directory."""
    _reset_election()
    cfg = Config(
        secret_key=b"test-secret-key-at-least-32-bytes-long!",
        database_url_voter=VOTER_URL,
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        admin_password_hash=generate_password_hash("pw-for-tests-only-123", method="scrypt"),
        admin_totp_secret=None,
    )
    app = create_app(cfg)
    static = tmp_path / "static"
    static.mkdir()
    app.static_folder = str(static)
    return app, app.test_client(), static


def _admin_token(app, client):
    """Start a stepped-up admin session directly and set the admin cookie."""
    raw = "admin-test-token-" + os.urandom(8).hex()
    token_hash = hash_token(raw)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (token_hash,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_step_up(%s);", (token_hash,))
            assert cur.fetchone()[0] == "ok"
    client.set_cookie("a_session", raw, path="/admin")
    return token_hash


def _post_ballot(app, client, token_hash, ballot):
    csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    return client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": json.dumps(ballot)})


def _image_ballot(path=None, digest=None):
    return [{"title": "Chair", "display_order": 1, "choices": [
        {"label": "Candidate A", "display_order": 1, "image_path": path, "image_sha256": digest},
        {"label": "Candidate B", "display_order": 2},
    ]}]


def _stored_image_count():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM choice WHERE image_path IS NOT NULL;")
            return cur.fetchone()[0]


def test_admin_save_with_missing_or_remote_file_is_rejected_and_writes_nothing(web):
    app, client, static = web
    token_hash = _admin_token(app, client)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM choice;")
            before = cur.fetchone()[0]

    missing = _post_ballot(app, client, token_hash,
                           _image_ballot(f"candidates/{'a' * 64}.webp", "a" * 64))
    assert missing.status_code == 200
    assert b"Not saved: Picture check failed" in missing.data
    assert b"Chair / Candidate A: the picture file is missing" in missing.data

    remote = _post_ballot(app, client, token_hash,
                          _image_ballot("https://cdn.example.com/" + "a" * 64 + ".webp", "a" * 64))
    assert b"Chair / Candidate A: the picture path is not allowed" in remote.data

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM choice;")
            assert cur.fetchone()[0] == before
    assert _stored_image_count() == 0


def test_admin_saves_shows_and_round_trips_a_vetted_picture_then_guards_freeze_and_open(web):
    app, client, static = web
    token_hash = _admin_token(app, client)
    path = place(static, LOSSY)
    digest = sha(LOSSY)

    saved = _post_ballot(app, client, token_hash, _image_ballot(path, digest))
    assert saved.status_code == 303 and saved.headers["Location"] == "/admin/ballot?saved=1#ballot-preview"
    assert _stored_image_count() == 1

    page = client.get("/admin/ballot")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert f'src="/static/{path}"' in html
    assert "400&times;400 px" in html
    assert f"<code>{digest}</code>" in html
    # Preloaded list and the editable JSON both carry the image metadata.
    assert "Candidate Pictures" in html
    assert f"&#34;image_sha256&#34;: &#34;{digest}&#34;" in html
    assert "http://" not in html.split("<main")[1] and "https://" not in html.split("<main")[1]

    # The same-origin file is served byte-for-byte.
    served = client.get(f"/static/{path}")
    assert served.status_code == 200 and served.data == LOSSY

    # Tampering after the save blocks freeze and open, and the page flags it.
    (static / path).write_bytes(LOSSLESS)
    flagged = client.get("/admin/ballot").get_data(as_text=True)
    assert "Picture not shown:" in flagged
    csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    frozen = client.post("/admin/ballot/freeze", data={"csrf_token": csrf, "confirm_freeze": "yes"})
    assert b"Not frozen: Picture check failed" in frozen.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_frozen, ballot_hash FROM election;")
            assert cur.fetchone() == (False, None)

    csrf = app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    opened = client.post("/admin/election/open", data={"csrf_token": csrf, "confirm_open": "yes"})
    assert b"Not opened: Picture check failed" in opened.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM election;")
            assert cur.fetchone()[0] == "draft"

    # Restoring the exact bytes lets the freeze through; the hash binds the digest.
    (static / path).write_bytes(LOSSY)
    csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    ok = client.post("/admin/ballot/freeze", data={"csrf_token": csrf, "confirm_freeze": "yes"})
    assert ok.status_code == 303
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_frozen, ballot_hash FROM election;")
            frozen_flag, ballot_hash = cur.fetchone()
            assert frozen_flag is True and len(ballot_hash) == 64


# ---------------------------------------------------------------------------
# Routes: voter ballot
# ---------------------------------------------------------------------------

def _voter_ballot_html(app, client, matric):
    first = client.get("/")
    csrf_cookie = [c for c in first.headers.getlist("Set-Cookie") if "login_csrf=" in c][0] \
        .split(";")[0].split("=")[1]
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    resp = client.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    assert resp.status_code == 303
    token = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_session=")][0] \
        .split(";")[0].split("=", 1)[1]
    client.set_cookie("v_session", token)
    page = client.get("/ballot")
    assert page.status_code == 200
    return page.get_data(as_text=True)


def _open_with_image(path, digest):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE choice SET image_path = %s, image_sha256 = %s
                WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                            WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1);
            """, (path, digest))
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            return cur.fetchone()[0]


def test_voter_ballot_shows_only_vetted_same_origin_pictures(web):
    app, client, static = web
    path = place(static, LOSSY)
    digest = sha(LOSSY)
    matric = _open_with_image(path, digest)

    html = _voter_ballot_html(app, client, matric)
    assert html.count("<img ") == 2
    assert 'class="site-logo"' in html and 'class="candidate-img"' in html
    assert f'src="/static/{path}"' in html
    assert 'width="400" height="400"' in html
    assert "Photo of Alice Johnson" in html
    assert "http://" not in html and "https://" not in html
    assert client.get(f"/static/{path}").data == LOSSY

    # The same file, tampered after open, is simply not shown: no broken or remote image.
    (static / path).write_bytes(LOSSLESS)
    tampered = client.get("/ballot").get_data(as_text=True)
    assert "candidate-img" not in tampered and tampered.count("<img ") == 1
    assert 'class="site-logo"' in tampered
    assert "Alice Johnson" in tampered and tampered.count('name="choice_') == 6

    (static / path).unlink()
    gone = client.get("/ballot")
    gone_html = gone.get_data(as_text=True)
    assert gone.status_code == 200 and "candidate-img" not in gone_html and gone_html.count("<img ") == 1
    assert 'class="site-logo"' in gone_html


def test_voter_ballot_without_images_has_no_picture_markup(web):
    app, client, static = web
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]
    html = _voter_ballot_html(app, client, matric)
    assert "candidate-img" not in html and html.count("<img ") == 1
    assert 'class="site-logo"' in html


def test_review_script_and_stylesheet_support_pictures_without_new_origins():
    root = Path(__file__).resolve().parent.parent / "app" / "static"
    js = (root / "review.js").read_text()
    css = (root / "app.css").read_text()
    assert "img.candidate-img" in js and "createElement(\"img\")" in js
    assert "innerHTML = \"\"" in js and "innerHTML =" not in js.replace("innerHTML = \"\"", "")
    assert "http://" not in js and "https://" not in js
    # The only url() in the stylesheet is the one self-hosted font file inside its @font-face block.
    css_without_font = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    assert ".candidate-img" in css and "url(" not in css_without_font
