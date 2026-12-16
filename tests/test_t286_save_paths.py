"""T286: every way a ballot save or picture upload could end silently, in both click orders.

Evidence these tests encode (read before the fix): login does not start a fresh-code period
(`admin_start_session` leaves `step_up_at` empty), a save needs a fresh code (`internal_admin_check`),
and the old `ballot_upsert` answered `step_up_required` with a redirect to /admin/step-up whose
`next` is a plain GET of /admin/ballot, which drops the posted form and shows the saved ballot with
no message. These tests assert the repaired behaviour: the page that answers a refused save keeps
what was typed and says plainly what to do.
"""
import dataclasses
import io
import re
from unittest import mock

import psycopg
import pyotp
import pytest

from tests.test_candidate_images import ADMIN_URL, LOSSY, OWNER_URL, _admin_token, web  # noqa: F401
from tests.test_t276_ballot_editor import (
    _csrf, _session_without_step_up, actions, editor_fields, files_under, stored, upload,
)

FOUR = [
    ("President", False, [("Alice Johnson", "", ""), ("Bola Ade", "", "")]),
    ("Vice President", False, [("Chidi Obi", "", "")]),
    ("Secretary", True, [("Dayo Eze", "", ""), ("Emeka Uzo", "", "")]),
    ("Treasurer", False, [("Femi Ola", "", "")]),
]


def with_totp(app):
    secret = pyotp.random_base32()
    cfg = dataclasses.replace(app.config["VOTING_CONFIG"], admin_totp_secret=secret)
    app.config["VOTING_CONFIG"] = cfg
    return pyotp.TOTP(secret)


def stale(th):
    """Make the session's fresh-code period lapse, as it does after 'Fresh Code Lasts' minutes."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE admin_session SET step_up_at = clock_timestamp() - interval '2 hours' WHERE token_hash = %s",
                     (th,))


def fields(app, th, positions=FOUR, **extra):
    data = editor_fields(app, th, positions)
    for key, value in extra.items():
        data.add(key, value)
    return data


def empty_the_ballot():
    """A truly never-saved ballot: the test seed holds a sample one, so remove it as the schema owner."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("SET voting.purge_identifying_data = 'active'")
        conn.execute("TRUNCATE selection, choice, position")


# --- the failure the operator saw: a save after the fresh-code period ran out ------------------------------

def test_save_with_a_lapsed_code_keeps_every_edit_and_asks_for_the_code_on_the_same_page(web):
    app, client, static = web
    th = _admin_token(app, client)
    stale(th)
    before = stored(app, th)
    res = client.post("/admin/ballot", data=fields(app, th))
    page = res.get_data(as_text=True)
    assert res.status_code == 200                      # not a redirect to another page
    assert "Enter your authenticator code to save" in page
    assert 'role="alert"' in page
    for title in ("President", "Vice President", "Secretary", "Treasurer"):
        assert f'value="{title}"' in page              # the typed positions are still in the editor
    assert 'value="Femi Ola"' in page
    assert re.search(r'name="totp"[^>]*autofocus|autofocus[^>]*name="totp"', page)
    assert stored(app, th) == before                   # nothing was saved
    assert actions("update_ballot") == []


def test_save_with_the_code_typed_next_to_the_button_saves_and_every_view_shows_the_saved_ballot(web):
    app, client, static = web
    totp = with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/ballot", data=fields(app, th, totp=totp.now()))
    assert res.status_code == 303 and res.headers["Location"].startswith("/admin/ballot")
    saved = stored(app, th)
    assert [p["title"] for p in saved] == ["President", "Vice President", "Secretary", "Treasurer"]
    page = client.get(res.headers["Location"]).get_data(as_text=True)
    assert "Ballot saved" in page and "4 positions" in page and "6 candidates" in page
    assert "Screen 3 of 3" in page or "Screen 3 of" in page   # the preview shows the saved ballot (3 screens)
    # editor, preview and text box all hold the saved ballot
    assert page.count('name="pos_title"') == 4 + 1
    text = re.search(r'<textarea id="ballot_json"[^>]*>(.*?)</textarea>', page, re.S).group(1)
    assert "Treasurer" in text and "Femi Ola" in text
    assert len(actions("update_ballot")) == 1


def test_a_wrong_code_keeps_the_edits_says_so_and_saves_nothing(web):
    app, client, static = web
    with_totp(app)
    th = _admin_token(app, client)
    stale(th)
    res = client.post("/admin/ballot", data=fields(app, th, totp="000000"))
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    assert "That code did not work." in page
    assert 'value="Treasurer"' in page
    assert actions("update_ballot") == []


def test_a_valid_code_in_the_box_is_not_needed_while_the_last_code_is_still_fresh(web):
    app, client, static = web
    th = _admin_token(app, client)                    # fresh just now
    res = client.post("/admin/ballot", data=fields(app, th))
    assert res.status_code == 303
    assert len(actions("update_ballot")) == 1


# --- both click orders -----------------------------------------------------------------------------

def test_order_picture_then_save_after_the_period_lapses(web, monkeypatch):
    from app import candidate_upload as cu
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    totp = with_totp(app)
    c, th = _session_without_step_up(app)
    # 1. picture first, no code: a JSON answer that asks for the code, nothing stored
    res = upload(app, c, th, LOSSY, "a.webp", "image/webp")
    body = res.get_json()
    assert res.status_code == 403 and body["ok"] is False and body["code_needed"] is True
    assert "authenticator code" in body["message"]
    assert files_under(static) == []
    # 2. the same picture with the code typed in the row
    form = {"picture": (io.BytesIO(LOSSY), "a.webp", "image/webp"), "csrf_token": _csrf(app, th), "totp": totp.now()}
    res = c.post("/admin/ballot/picture", data=form, content_type="multipart/form-data")
    assert res.status_code == 200 and res.get_json()["ok"] is True
    path, digest = res.get_json()["image_path"], res.get_json()["image_sha256"]
    # 3. time passes, the period lapses; the save keeps the edits and asks again
    stale(th)
    edits = [("President", False, [("Alice Johnson", path, digest)])]
    res = c.post("/admin/ballot", data=editor_fields(app, th, edits))
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "Enter your authenticator code to save" in page
    assert f'value="{digest}"' in page and 'value="Alice Johnson"' in page
    assert actions("update_ballot") == []
    # 4. the code next to Save finishes it
    data = editor_fields(app, th, edits)
    data.add("totp", totp.now())
    assert c.post("/admin/ballot", data=data).status_code == 303
    assert stored(app, th)[0]["choices"][0]["image_sha256"] == digest


def test_order_save_then_picture_after_the_period_lapses(web, monkeypatch):
    from app import candidate_upload as cu
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    totp = with_totp(app)
    c, th = _session_without_step_up(app)
    data = editor_fields(app, th, FOUR)
    data.add("totp", totp.now())
    assert c.post("/admin/ballot", data=data).status_code == 303
    stale(th)
    res = upload(app, c, th, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 403 and res.get_json()["code_needed"] is True
    assert "Enter your authenticator code" in res.get_json()["message"]
    form = {"picture": (io.BytesIO(LOSSY), "a.webp", "image/webp"), "csrf_token": _csrf(app, th), "totp": "123456"}
    res = c.post("/admin/ballot/picture", data=form, content_type="multipart/form-data")
    assert res.status_code == 403 and "That code did not work." in res.get_json()["message"] and res.get_json()["code_needed"]
    assert files_under(static) == []


def test_picture_upload_never_reloads_the_page():
    js = open("app/static/ballot-editor.js", encoding="utf-8").read()
    assert "location.reload" not in js and "location.href" not in js and "location.assign" not in js
    assert "fetch(" in js


# --- expired page token ------------------------------------------------------------------------------

def _old_token(app, th, seconds=7200):
    real = __import__("time").time()
    with mock.patch("itsdangerous.timed.time.time", return_value=real - seconds):
        return _csrf(app, th)


def test_save_with_an_expired_page_token_keeps_the_edits_and_hands_over_a_fresh_token(web):
    app, client, static = web
    th = _admin_token(app, client)
    data = editor_fields(app, th, FOUR)
    data.setlist("csrf_token", [_old_token(app, th)])
    res = client.post("/admin/ballot", data=data)
    page = res.get_data(as_text=True)
    assert res.status_code == 400 and 'role="alert"' in page
    assert "open too long" in page and "Press Save again" in page
    assert 'value="Treasurer"' in page
    assert actions("update_ballot") == []
    fresh = re.search(r'id="ballot-editor"[^>]*data-csrf="([^"]+)"', page).group(1)
    data2 = editor_fields(app, th, FOUR)
    data2.setlist("csrf_token", [fresh])
    assert client.post("/admin/ballot", data=data2).status_code == 303


def test_upload_with_an_expired_page_token_answers_in_json_with_a_fresh_token(web):
    app, client, static = web
    th = _admin_token(app, client)
    form = {"picture": (io.BytesIO(LOSSY), "a.webp", "image/webp"), "csrf_token": _old_token(app, th)}
    res = client.post("/admin/ballot/picture", data=form, content_type="multipart/form-data")
    body = res.get_json()
    assert res.status_code == 400 and body["ok"] is False and body["csrf_expired"] is True
    assert "open too long" in body["message"] and body["csrf_token"]
    assert app.csrf_manager.validate_token(body["csrf_token"], f"admin_ballot_{th.hex()}")
    assert files_under(static) == []


def test_upload_when_signed_out_answers_in_json_not_a_login_page(web):
    app, client, static = web
    res = app.test_client().post("/admin/ballot/picture",
                                 data={"picture": (io.BytesIO(LOSSY), "a.webp"), "csrf_token": "x"},
                                 content_type="multipart/form-data")
    assert res.get_json() is not None and res.get_json()["ok"] is False


# --- first save, text box, frozen ---------------------------------------------------------------------

def test_first_save_of_a_never_saved_ballot_works_and_says_so(web):
    app, client, static = web
    th = _admin_token(app, client)
    empty_the_ballot()
    assert stored(app, th) == []
    res = client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("A", "", "")])]))
    assert res.status_code == 303
    page = client.get(res.headers["Location"]).get_data(as_text=True)
    assert "Ballot saved" in page and "1 position," in page


def test_first_save_with_a_lapsed_code_asks_for_it_instead_of_vanishing(web):
    app, client, static = web
    c, th = _session_without_step_up(app)
    empty_the_ballot()
    res = c.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("A", "", "")])]))
    assert res.status_code == 200 and "Enter your authenticator code to save" in res.get_data(as_text=True)


def test_text_box_save_with_a_lapsed_code_keeps_the_text(web):
    app, client, static = web
    totp = with_totp(app)
    c, th = _session_without_step_up(app)
    text = '[{"title": "Chair", "display_order": 1, "choices": [{"label": "Zed", "display_order": 1}]}]'
    res = c.post("/admin/ballot", data={"csrf_token": _csrf(app, th), "ballot_json": text})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "Enter your authenticator code to save" in page and "Zed" in page
    res = c.post("/admin/ballot", data={"csrf_token": _csrf(app, th), "ballot_json": text, "totp": totp.now()})
    assert res.status_code == 303 and stored(app, th)[0]["title"] == "Chair"


def test_every_save_outcome_carries_a_message(web):
    app, client, static = web
    th = _admin_token(app, client)
    refused = client.post("/admin/ballot", data=editor_fields(app, th, [("", False, [("A", "", "")])]))
    assert 'role="alert"' in refused.get_data(as_text=True)
    ok = client.post("/admin/ballot", data=editor_fields(app, th, FOUR))
    assert "Ballot saved" in client.get(ok.headers["Location"]).get_data(as_text=True)


def test_the_page_has_a_code_field_next_to_save_and_says_when_it_is_needed(web):
    app, client, static = web
    th = _admin_token(app, client)
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert 'name="totp"' in page and "Authenticator code" in page
    assert "only if" in page.lower()
    assert 'autocomplete="one-time-code"' in page
