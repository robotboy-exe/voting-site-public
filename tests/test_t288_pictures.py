"""T288: candidate picture management in the Preloaded Candidate Pictures card and in each candidate row."""
import io
import logging
import re

import psycopg
import pytest

from tests.test_candidate_images import (  # noqa: F401 (fixtures)
    ADMIN_URL, EXTENDED, LOSSY, OWNER_URL, _admin_token, padded_extended, place, sha, web,
)
from tests.test_t276_ballot_editor import (
    _csrf, _freeze, _session_without_step_up, actions, editor_fields, files_under, stored, upload,
)
from tests.test_t286_save_paths import stale, with_totp


def two_pictures(static):
    a = place(static, LOSSY)
    b = place(static, padded_extended(2000))
    return (a, sha(LOSSY)), (b, sha(padded_extended(2000)))


def delete(app, client, th, digest, csrf=True, **extra):
    data = {"sha256": digest, **extra}
    if csrf:
        data["csrf_token"] = _csrf(app, th)
    return client.post("/admin/ballot/picture/delete", data=data)


def save_with(app, client, th, picture):
    path, digest = picture
    res = client.post("/admin/ballot", data=editor_fields(
        app, th, [("Chair", False, [("Alice", path, digest), ("Bola", "", "")])]))
    assert res.status_code == 303, res.get_data(as_text=True)[:400]


# --- the card -----------------------------------------------------------------------------------------

def test_card_lists_thumbnail_size_and_who_uses_each_picture_in_the_saved_ballot(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), (pb, db) = two_pictures(static)
    save_with(app, client, th, (pa, da))
    page = client.get("/admin/ballot").get_data(as_text=True)
    items = re.findall(r'<li class="picture-item" data-sha="([0-9a-f]*)"(.*?)</li>', page, re.S)
    by_sha = {sha_: body for sha_, body in items if sha_}
    assert set(by_sha) == {da, db}
    assert f'src="/static/{pa}"' in by_sha[da] and "Saved ballot: Chair: Alice" in by_sha[da]
    assert "Saved ballot: not used" in by_sha[db]
    assert re.search(r"\d+&times;\d+ px, [\d.]+ KB", by_sha[da])
    assert "Editor: not used" in by_sha[da]            # the script fills this in live
    # the actions exist for the script to show or hide
    assert "Replace picture" in by_sha[da] and "Remove from candidate" in by_sha[da] and "Delete picture" in by_sha[da]


def test_candidate_row_offers_replace_when_it_has_a_picture_and_choose_when_it_has_none(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    save_with(app, client, th, (pa, da))
    page = client.get("/admin/ballot").get_data(as_text=True)
    rows = page.split('<div class="editor-candidate">')[1:3]
    assert 'pick-text">Replace picture<' in rows[0] and 'data-act="clear-picture">Remove picture' in rows[0]
    assert 'pick-text">Choose picture<' in rows[1]
    assert re.search(r'data-act="clear-picture" hidden>', rows[1])


def test_frozen_ballot_shows_the_pictures_read_only(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    save_with(app, client, th, (pa, da))
    client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, th), "confirm_freeze": "yes"})
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert 'id="pictures-card"' in page and "Saved ballot: Chair: Alice" in page
    for control in ("Replace picture", "Remove from candidate", "Delete picture", "data-pic-act", "class=\"picture-file\""):
        assert control not in page
    assert "ballot-editor.js" not in page


# --- delete ---------------------------------------------------------------------------------------------

def test_delete_removes_an_unused_file_and_audits_the_digest_only(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), (pb, db) = two_pictures(static)
    res = delete(app, client, th, db)
    assert res.status_code == 200 and res.get_json() == {"ok": True, "message": "Picture deleted.", "sha256": db}
    assert files_under(static) == [f"{da}.webp"]
    assert actions("delete_candidate_picture") == [{"image_sha256": db}]


def test_delete_is_refused_for_a_picture_the_saved_ballot_uses(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    save_with(app, client, th, (pa, da))
    res = delete(app, client, th, da)
    body = res.get_json()
    assert res.status_code == 409 and body["ok"] is False and body["in_use"] is True
    assert "Chair: Alice" in body["message"]
    assert (static / pa).exists() and actions("delete_candidate_picture") == []


def test_database_refuses_deleting_a_used_picture_and_a_frozen_ballot(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), (pb, db) = two_pictures(static)
    save_with(app, client, th, (pa, da))
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_record_picture_delete(%s, %s);", (th, da))
            assert cur.fetchone()[0]["status"] == "picture_in_use"
            cur.execute("SELECT admin_record_picture_delete(%s, %s);", (th, "short"))
            assert cur.fetchone()[0]["status"] == "invalid_image"
    client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, th), "confirm_freeze": "yes"})
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_record_picture_delete(%s, %s);", (th, db))
            assert cur.fetchone()[0]["status"] == "ballot_frozen"
    assert actions("delete_candidate_picture") == []


def test_frozen_ballot_refuses_delete_in_the_route_and_keeps_the_file(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), (pb, db) = two_pictures(static)
    save_with(app, client, th, (pa, da))
    client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, th), "confirm_freeze": "yes"})
    res = delete(app, client, th, db)
    assert res.status_code == 409 and (static / pb).exists() and actions("delete_candidate_picture") == []


def test_delete_needs_csrf_a_session_and_a_fresh_code(web):
    app, client, static = web
    totp = with_totp(app)
    c, th = _session_without_step_up(app)
    (pa, da), _ = two_pictures(static)
    # no page token: the plain 400 (T296: nothing is renewed for a missing token; see test_t296_page_token.py)
    res = delete(app, c, th, da, csrf=False)
    assert res.status_code == 400 and not res.is_json and b"csrf" not in res.data
    # no session
    assert delete(app, app.test_client(), th, da).status_code == 401
    # session without a fresh code: asks for it, deletes nothing
    res = delete(app, c, th, da)
    assert res.status_code == 403 and res.get_json()["code_needed"] is True
    assert "authenticator code" in res.get_json()["message"]
    assert (static / pa).exists() and actions("delete_candidate_picture") == []
    # wrong code
    res = delete(app, c, th, da, totp="000000")
    assert res.status_code == 403 and "That code did not work." in res.get_json()["message"]
    # right code, typed beside the button
    res = delete(app, c, th, da, totp=totp.now())
    assert res.status_code == 200 and not (static / pa).exists()
    assert len(actions("delete_candidate_picture")) == 1


def test_delete_after_the_code_period_lapses_asks_again(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    stale(th)
    assert delete(app, client, th, da).status_code == 403
    assert (static / pa).exists()


@pytest.mark.parametrize("digest", [
    "../../../etc/passwd", "A" * 64, "a" * 63, "a" * 65, "", "a" * 60 + "/..", "g" * 64, "a" * 64 + ".webp",
])
def test_delete_rejects_anything_but_a_lowercase_digest_and_touches_nothing(web, digest):
    app, client, static = web
    th = _admin_token(app, client)
    two_pictures(static)
    before = files_under(static)
    res = delete(app, client, th, digest)
    assert res.status_code == 400 and res.get_json()["ok"] is False
    assert files_under(static) == before and actions("delete_candidate_picture") == []


def test_delete_of_a_digest_with_no_file_says_so(web):
    app, client, static = web
    th = _admin_token(app, client)
    res = delete(app, client, th, "b" * 64)
    assert res.status_code == 404 and "no longer on the server" in res.get_json()["message"]
    assert actions("delete_candidate_picture") == []


def test_delete_never_follows_a_link_out_of_the_pictures_folder(web, tmp_path):
    app, client, static = web
    th = _admin_token(app, client)
    outside = tmp_path / "outside.webp"
    outside.write_bytes(LOSSY)
    digest = "c" * 64
    (static / "candidates").mkdir()
    (static / "candidates" / f"{digest}.webp").symlink_to(outside)
    res = delete(app, client, th, digest)
    assert res.status_code == 404 and outside.exists()


def test_delete_writes_nothing_about_the_picture_to_the_logs(web, caplog):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    with caplog.at_level(logging.DEBUG):
        delete(app, client, th, da)
    assert da not in caplog.text and "candidates/" not in caplog.text


# --- replace and remove from the candidate: the old file becomes unused ------------------------------------

def test_replacing_a_picture_leaves_the_old_file_unused_and_deletable(web, monkeypatch):
    from app import candidate_upload as cu
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    save_with(app, client, th, (pa, da))
    # upload a different picture for the same candidate and save the ballot with it
    new = upload(app, client, th, padded_extended(3000), "n.webp", "image/webp").get_json()
    assert new["ok"], new
    save_with(app, client, th, (new["image_path"], new["image_sha256"]))
    page = client.get("/admin/ballot").get_data(as_text=True)
    old_item = re.search(rf'data-sha="{da}"(.*?)</li>', page, re.S).group(1)
    assert "Saved ballot: not used" in old_item
    assert delete(app, client, th, da).status_code == 200 and not (static / pa).exists()
    assert delete(app, client, th, new["image_sha256"]).status_code == 409      # the new one is in use


def test_removing_a_picture_from_a_candidate_makes_it_deletable_after_save(web):
    app, client, static = web
    th = _admin_token(app, client)
    (pa, da), _ = two_pictures(static)
    save_with(app, client, th, (pa, da))
    assert delete(app, client, th, da).status_code == 409
    client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("Alice", "", ""), ("Bola", "", "")])]))
    assert delete(app, client, th, da).status_code == 200


# --- unchanged limits ---------------------------------------------------------------------------------------

def test_the_size_limit_the_lock_and_the_pixel_cap_are_unchanged():
    from app import candidate_images as ci
    from app import candidate_upload as cu
    assert ci.MAX_IMAGE_BYTES == 100 * 1024
    assert cu.MAX_SOURCE_PIXELS == 12_000_000
    assert hasattr(cu._PROCESSING, "acquire")
    src = open("app/candidate_upload.py", encoding="utf-8").read()
    assert 'acquire(blocking=False)' in src and '"busy"' in src


def test_script_builds_no_html_from_text_and_never_reloads():
    js = open("app/static/ballot-editor.js", encoding="utf-8").read()
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "location.reload"):
        assert bad not in js
