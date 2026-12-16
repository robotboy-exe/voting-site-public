"""Picture reuse (R4): choose a picture already on the server for a candidate, with no new upload.

The change is the editor only (a menu item and a small chooser in ballot-editor.js). The server paths are
unchanged, so these tests pin that: reuse saves through the ordinary Save, validation and step-up still
apply, and nothing on disk is deleted or overwritten.
"""
import hashlib
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import psycopg
import pyotp
import pytest
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app import create_app
from app.config import Config
from app.security import hash_token
from tests.test_candidate_images import (  # noqa: F401 (fixtures)
    ADMIN_URL, LOSSY, OWNER_URL, VOTER_URL, _admin_token, _reset_election, padded_extended, place, sha, web,
)
from tests.test_t276_ballot_editor import _csrf, _session_without_step_up, actions, editor_fields, files_under, stored
from tests.test_t286_save_paths import with_totp  # noqa: F401

ROOT = Path(__file__).parent.parent
SCRIPT = Path(__file__).parent / "browser" / "picture_reuse.js"


def _digests(static):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (static / "candidates").iterdir()}


def test_page_offers_the_menu_item_and_lists_the_pictures_the_chooser_reads(web):
    app, client, static = web
    th = _admin_token(app, client)
    path = place(static, LOSSY)
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert 'data-act="choose-existing">Use a picture already on the server' in page
    assert f'data-sha="{sha(LOSSY)}"' in page and path in page      # the chooser reads the pictures card


def test_chooser_never_calls_the_upload_or_delete_routes():
    js = (ROOT / "app" / "static" / "ballot-editor.js").read_text()
    body = js.split("function chooseExisting", 1)[1].split("// ---- clicks in the editor", 1)[0]
    assert "setPicture(" in body
    for banned in ("callServer", "sendPicture", "deletePicture", "FormData", "fetch(", "XMLHttpRequest", "upload-url", "delete-url"):
        assert banned not in body, banned


def test_reuse_saves_the_same_file_on_two_candidates_with_no_upload_audit_and_no_file_change(web):
    app, client, static = web
    th = _admin_token(app, client)
    path = place(static, LOSSY)
    other = place(static, padded_extended(2000))
    before = _digests(static)
    res = client.post("/admin/ballot", data=editor_fields(app, th, [
        ("Chair", False, [("Alice", path, sha(LOSSY)), ("Bola", "", "")]),
        ("Sec", False, [("Chidi", path, sha(LOSSY))])]))
    assert res.status_code == 303
    got = {c["label"]: c["image_sha256"] for p in stored(app, th) for c in p["choices"]}
    assert got == {"Alice": sha(LOSSY), "Bola": None, "Chidi": sha(LOSSY)}
    assert actions("upload_candidate_picture") == [] and actions("delete_candidate_picture") == []
    assert _digests(static) == before and (static / other).exists()      # nothing deleted, nothing rewritten


def test_a_picture_that_fails_validation_is_still_refused_on_save(web):
    app, client, static = web
    th = _admin_token(app, client)
    seeded = stored(app, th)
    path = place(static, LOSSY)
    (static / path).write_bytes(LOSSY + b"tampered")                      # file no longer matches its digest
    res = client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("Alice", path, sha(LOSSY))])]))
    assert res.status_code == 200 and "Picture check failed" in res.get_data(as_text=True)
    assert stored(app, th) == seeded
    big = padded_extended(150_000)
    bigpath = place(static, big)
    res = client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("Alice", bigpath, sha(big))])]))
    assert res.status_code == 200 and "over the 100 KB limit" in res.get_data(as_text=True)
    assert stored(app, th) == seeded


def test_step_up_rules_are_unchanged_for_saving_a_reused_picture(web):
    app, client, static = web
    th = _admin_token(app, client)
    seeded = stored(app, th)
    path = place(static, LOSSY)
    c2, th2 = _session_without_step_up(app)
    res = c2.post("/admin/ballot", data=editor_fields(app, th2, [("Chair", False, [("Alice", path, sha(LOSSY))])]))
    assert res.status_code == 200 and "authenticator code" in res.get_data(as_text=True).lower()
    assert stored(app, th2) == seeded
    assert (static / path).read_bytes() == LOSSY


def _playwright_available():
    return bool(shutil.which("node")) and subprocess.run(
        ["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _playwright_available(), reason="node + playwright not available (NOT VERIFIED)")
def test_chooser_in_a_real_browser_attaches_a_server_picture_without_uploading(tmp_path):
    _reset_election()
    static = tmp_path / "static"
    (static / "candidates").mkdir(parents=True)
    for name in ("app.css", "ballot-editor.js", "ballot-screens-model.js", "ballot-preview.js", "header-logo.png"):
        shutil.copy(Path("app/static") / name, static / name)
    shutil.copytree(Path("app/static/fonts"), static / "fonts")
    path = place(static, LOSSY)
    secret = pyotp.random_base32()
    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901", database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", admin_password_hash=generate_password_hash("x", method="scrypt"),
        admin_totp_secret=secret, max_pool_conn=2, min_pool_conn=1))
    app.static_folder = str(static)
    raw = "browser-admin-" + os.urandom(8).hex()
    th = hash_token(raw)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute("SELECT admin_start_session(%s)", (th,))
        conn.execute("SELECT admin_step_up(%s)", (th,))
    client = app.test_client()
    client.set_cookie("a_session", raw, path="/admin")
    assert client.post("/admin/ballot", data=editor_fields(app, th, [
        ("Chair", False, [("Alice", "", ""), ("Bola", "", "")])])).status_code == 303
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(["node", str(SCRIPT), f"http://localhost:{server.server_port}", raw],
                             capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-1500:] + run.stdout[-500:]
    o = json.loads(run.stdout.strip().splitlines()[-1])
    assert o["errors"] == [] and o["uploadCalls"] == 0
    assert o["choices"] == 1 and o["pathSet"] == path and o["shaSet"] == sha(LOSSY)
    assert o["otherUntouched"] == "" and "Save the ballot" in o["note"] and o["panelGone"] is True
    got = {c["label"]: c["image_sha256"] for p in stored(app, th) for c in p["choices"]}
    assert got == {"Alice": sha(LOSSY), "Bola": None}
    assert files_under(static) == [Path(path).name]
