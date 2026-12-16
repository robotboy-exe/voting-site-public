"""T276: form ballot editor and candidate picture upload from the admin console."""
import io
import json
import re
from pathlib import Path

import psycopg
import pytest
from werkzeug.datastructures import MultiDict

from app import candidate_images as ci
from app import candidate_upload as cu
from tests.test_candidate_images import (  # noqa: F401 (fixtures)
    ADMIN_URL, LOSSY, OWNER_URL, _admin_token, sha, web,
)

PIL = pytest.importorskip  # used inside tests that need the optional photo tool


def _csrf(app, token_hash):
    return app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")


def editor_fields(app, token_hash, positions):
    """positions: [(title, joined, [(label, path, digest), ...]), ...] -> ordered form field list.

    `joined` is True when the position is shown on the same screen as the position above (T287: the
    switch replaced the typed screen number); its field carries the position's own 1-based place.
    """
    fields = [("csrf_token", _csrf(app, token_hash))]
    cands = []
    for place, (title, joined, choices) in enumerate(positions, start=1):
        fields += [("pos_title", title), ("pos_count", str(len(choices)))]
        if joined:
            fields.append(("pos_join", str(place)))
        cands += choices
    for label, path, digest in cands:
        fields += [("cand_label", label), ("cand_image_path", path), ("cand_image_sha256", digest)]
    return MultiDict(fields)


def stored(app, token_hash):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token_hash,))
            res = cur.fetchone()[0]
    return [
        {"title": p["title"], "display_order": p["display_order"], "group": p.get("group"),
         "choices": [{"label": c["label"], "display_order": c["display_order"],
                      "image_path": c["image_path"], "image_sha256": c["image_sha256"]} for c in p["choices"]]}
        for p in res["positions"]
    ]


def actions(name):
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT details FROM admin_action WHERE action = %s ORDER BY created_at;", (name,))
            return [r[0] for r in cur.fetchall()]


def upload(app, client, token_hash, data, filename="pic.png", ctype="image/png", csrf=True):
    form = {"picture": (io.BytesIO(data), filename, ctype)}
    if csrf:
        form["csrf_token"] = _csrf(app, token_hash)
    return client.post("/admin/ballot/picture", data=form, content_type="multipart/form-data")


def png_bytes(size=(900, 600), exif=False):
    Image = pytest.importorskip("PIL.Image")
    img = Image.new("RGB", size)
    img.putdata([(x * 7 % 256, y * 3 % 256, (x + y) % 256) for y in range(size[1]) for x in range(size[0])]) \
        if size[0] * size[1] <= 60000 else img.paste((200, 30, 90), (0, 0, size[0] // 2, size[1]))
    out = io.BytesIO()
    if exif:
        e = Image.Exif()
        e[0x010F] = "SECRETCAMERA"
        img.save(out, format="JPEG", exif=e)
    else:
        img.save(out, format="PNG")
    return out.getvalue()


def files_under(static):
    return sorted(p.name for p in (static / "candidates").glob("*")) if (static / "candidates").exists() else []


POSITIONS = [
    ("President", False, [("Alice Johnson", "", ""), ("Bola Ade", "", "")]),
    ("Vice President", False, [("Chidi Obi", "", "")]),
    ("Secretary", True, [("Dayo Eze", "", ""), ("Emeka Uzo", "", "")]),
]


# --- form to JSON ------------------------------------------------------------------------------

def test_form_save_builds_the_same_ballot_as_the_text_box(web):
    app, client, static = web
    th = _admin_token(app, client)
    res = client.post("/admin/ballot", data=editor_fields(app, th, POSITIONS))
    assert res.status_code == 303
    from_form = stored(app, th)
    assert [p["title"] for p in from_form] == ["President", "Vice President", "Secretary"]
    assert [p["display_order"] for p in from_form] == [1, 2, 3]
    assert [p["group"] for p in from_form] == [None, 2, 2]   # T287: Secretary joins Vice President on screen 2
    assert [[c["label"] for c in p["choices"]] for p in from_form] == [
        ["Alice Johnson", "Bola Ade"], ["Chidi Obi"], ["Dayo Eze", "Emeka Uzo"]]
    assert [[c["display_order"] for c in p["choices"]] for p in from_form] == [[1, 2], [1], [1, 2]]

    # Saving the exported text through the Advanced box gives exactly the same stored ballot.
    page = client.get("/admin/ballot").get_data(as_text=True)
    text = re.search(r'<textarea id="ballot_json"[^>]*>(.*?)</textarea>', page, re.S).group(1)
    import html as h
    res = client.post("/admin/ballot", data={"csrf_token": _csrf(app, th), "ballot_json": h.unescape(text)})
    assert res.status_code == 303
    assert stored(app, th) == from_form
    assert len(actions("update_ballot")) == 2


def test_editor_is_prefilled_from_the_saved_ballot_and_text_box_stays_collapsed(web):
    app, client, static = web
    th = _admin_token(app, client)
    client.post("/admin/ballot", data=editor_fields(app, th, POSITIONS))
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert page.count('name="pos_title"') == 3 + 1       # three positions plus the clone template
    assert 'value="Alice Johnson"' in page and 'name="pos_count" value="2"' in page
    assert re.search(r'<details class="detail-collapsible advanced-ballot">\s*<summary>Advanced', page)
    assert "open" not in re.search(r'<details class="detail-collapsible advanced-ballot"[^>]*>', page).group(0)
    assert '<script src="/static/ballot-editor.js" defer></script>' in page
    assert "<script>" not in page


@pytest.mark.parametrize("positions, fragment", [
    ([("", False, [("A", "", "")])], "Position 1 needs a title"),
    ([("Chair", False, [])], "needs at least one candidate"),
    ([("Chair", False, [("  ", "", "")])], "has no name"),
    ([("Chair", False, [("A", "", "")]), ("chair", False, [("B", "", "")])], "Give each a different title"),
    ([("Chair", False, [("A", "", ""), ("a", "", "")])], "twice"),
    ([("Chair", False, [("A", "candidates/" + "a" * 64 + ".webp", "")])], "Not saved:"),
    ([("Chair", False, [("A", "https://x.test/" + "a" * 64 + ".webp", "a" * 64)])], "Not saved:"),
])
def test_invalid_form_is_refused_with_plain_words_and_changes_nothing(web, positions, fragment):
    app, client, static = web
    th = _admin_token(app, client)
    client.post("/admin/ballot", data=editor_fields(app, th, POSITIONS))
    before = stored(app, th)
    res = client.post("/admin/ballot", data=editor_fields(app, th, positions))
    assert res.status_code == 200
    assert fragment in res.get_data(as_text=True)
    assert stored(app, th) == before


def test_mismatched_field_counts_are_refused(web):
    app, client, static = web
    th = _admin_token(app, client)
    before = stored(app, th)
    for data in (
        [("csrf_token", _csrf(app, th)), ("pos_title", "A"), ("pos_count", "2"),
         ("cand_label", "x"), ("cand_image_path", ""), ("cand_image_sha256", "")],
        [("csrf_token", _csrf(app, th)), ("pos_title", "A"), ("pos_count", "abc")],
        [("csrf_token", _csrf(app, th))],
    ):
        res = client.post("/admin/ballot", data=MultiDict(data))
        assert res.status_code == 200 and "not saved" in res.get_data(as_text=True)
    assert stored(app, th) == before


def test_refused_save_keeps_what_was_typed(web):
    app, client, static = web
    th = _admin_token(app, client)
    res = client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("Typed Name", "", ""), ("", "", "")])]))
    html = res.get_data(as_text=True)
    assert 'value="Typed Name"' in html and 'value="Chair"' in html


def test_form_save_needs_csrf(web):
    app, client, static = web
    th = _admin_token(app, client)
    before = stored(app, th)
    data = editor_fields(app, th, POSITIONS)
    data["csrf_token"] = "bad"
    assert client.post("/admin/ballot", data=data).status_code == 400
    assert stored(app, th) == before


# --- frozen ballot -----------------------------------------------------------------------------

def _freeze(app, client, th):
    client.post("/admin/ballot", data=editor_fields(app, th, POSITIONS))
    res = client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, th), "confirm_freeze": "yes"})
    assert res.status_code == 303


def test_frozen_ballot_is_read_only_and_refuses_form_saves_and_uploads(web):
    app, client, static = web
    th = _admin_token(app, client)
    _freeze(app, client, th)
    before = stored(app, th)
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert 'id="ballot-editor"' not in page and "ballot-editor.js" not in page
    assert 'name="ballot_json"' not in page

    res = client.post("/admin/ballot", data=editor_fields(app, th, [("Other", False, [("Z", "", "")])]))
    assert "frozen" in res.get_data(as_text=True)
    assert stored(app, th) == before

    n_actions = len(actions("upload_candidate_picture"))
    res = upload(app, client, th, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 409 and res.get_json()["ok"] is False
    assert files_under(static) == [] and len(actions("upload_candidate_picture")) == n_actions


def test_database_refuses_the_upload_audit_once_frozen(web):
    app, client, static = web
    th = _admin_token(app, client)
    _freeze(app, client, th)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_record_picture_upload(%s, %s, 5000);", (th, "a" * 64))
            assert cur.fetchone()[0]["status"] == "ballot_frozen"


# --- upload: refusals ---------------------------------------------------------------------------

@pytest.mark.parametrize("data, name, ctype", [
    (b"just some text pretending to be a picture", "me.jpg", "image/jpeg"),
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>", "x.png", "image/png"),
    (b"GIF89a" + b"\x00" * 200, "x.gif", "image/gif"),
    (b"%PDF-1.4 " + b"\x00" * 200, "x.png", "image/png"),
    (b"MZ" + b"\x00" * 200, "evil.webp", "image/webp"),
    (b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 200, "x.webp", "image/webp"),
    (b"", "empty.png", "image/png"),
])
def test_upload_rejects_wrong_content_whatever_the_name_or_type_says(web, data, name, ctype):
    app, client, static = web
    th = _admin_token(app, client)
    res = upload(app, client, th, data, name, ctype)
    assert res.status_code == 400
    assert res.get_json()["ok"] is False and res.get_json()["message"]
    assert files_under(static) == [] and actions("upload_candidate_picture") == []


def test_upload_rejects_oversize(web):
    app, client, static = web
    th = _admin_token(app, client)
    big = LOSSY + b"\x00" * (cu.MAX_UPLOAD_BYTES + 10)
    res = upload(app, client, th, big, "big.webp", "image/webp")
    assert res.status_code in (400, 413)
    assert files_under(static) == [] and actions("upload_candidate_picture") == []


def test_upload_filename_tricks_never_reach_the_disk_path(web):
    app, client, static = web
    th = _admin_token(app, client)
    for evil in ("../../etc/passwd.webp", "..\\..\\x.webp", "/abs/olute.webp", "a/b/c.webp", "con\x00.webp"):
        res = upload(app, client, th, LOSSY, evil, "image/webp")
        assert res.status_code == 200, (evil, res.get_data())
        body = res.get_json()
        assert re.fullmatch(r"candidates/[0-9a-f]{64}\.webp", body["image_path"])
        assert evil not in res.get_data(as_text=True)
    names = files_under(static)
    assert len(names) == 1 and re.fullmatch(r"[0-9a-f]{64}\.webp", names[0])
    assert not (static.parent / "etc").exists()
    # Nothing was written outside static/candidates.
    assert sorted(p.name for p in static.iterdir()) == ["candidates"]


def test_upload_needs_csrf_a_session_and_a_fresh_code(web):
    app, client, static = web
    th = _admin_token(app, client)
    assert upload(app, client, th, LOSSY, "a.webp", "image/webp", csrf=False).status_code == 400
    anon = app.test_client()
    res = anon.post("/admin/ballot/picture", data={"picture": (io.BytesIO(LOSSY), "a.webp")},
                    content_type="multipart/form-data")
    assert res.status_code == 401                  # T286: a script call without a session answers exactly 401, in JSON
    assert res.is_json and res.get_json()["signed_out"] is True
    assert files_under(static) == []
    # Session without a fresh authenticator code.
    import os
    from app.security import hash_token
    raw = "nostep-" + os.urandom(8).hex()
    th2 = hash_token(raw)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (th2,))
    c2 = app.test_client()
    c2.set_cookie("a_session", raw, path="/admin")
    res = upload(app, c2, th2, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 403 and res.get_json()["step_up_url"] == "/admin/step-up?next=/admin/ballot"
    assert files_under(static) == [] and actions("upload_candidate_picture") == []


# --- upload: acceptance -------------------------------------------------------------------------

def test_valid_webp_upload_is_stored_by_digest_audited_and_usable_in_the_ballot(web, monkeypatch):
    monkeypatch.setattr(cu, "_pillow", lambda: None)          # the no-extra-library path
    app, client, static = web
    th = _admin_token(app, client)
    res = upload(app, client, th, LOSSY, "holiday.webp", "image/webp")
    body = res.get_json()
    assert res.status_code == 200 and body["ok"], body
    assert body["image_path"] == f"candidates/{body['image_sha256']}.webp"
    stored_bytes = (static / body["image_path"]).read_bytes()
    assert sha(stored_bytes) == body["image_sha256"] and len(stored_bytes) <= ci.MAX_IMAGE_BYTES
    assert ci.validate_image(body["image_path"], body["image_sha256"], static).ok
    audit = actions("upload_candidate_picture")
    assert audit == [{"image_sha256": body["image_sha256"], "size_bytes": len(stored_bytes)}]
    assert "holiday" not in json.dumps(audit)

    # Attach it from the form, save, and see it in the voter screen preview and the editor.
    fields = editor_fields(app, th, [("Chair", False, [("Alice", body["image_path"], body["image_sha256"]), ("Bola", "", "")])])
    assert client.post("/admin/ballot", data=fields).status_code == 303
    page = client.get("/admin/ballot").get_data(as_text=True)
    preview = page.split('<ol class="phone-screens"')[1].split("</ol>")[0]
    assert f'<img class="chip-img" src="/static/{body["image_path"]}"' in preview
    assert f'<img class="candidate-img" src="/static/{body["image_path"]}"' in page
    assert client.get(f"/static/{body['image_path']}").data == stored_bytes


def test_webp_upload_without_the_photo_tool_drops_metadata_and_refuses_camera_photos(web, monkeypatch):
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    body = LOSSY[12:] + b"EXIF" + (6).to_bytes(4, "little") + b"SECRET"
    tagged = b"RIFF" + (4 + len(body)).to_bytes(4, "little") + b"WEBP" + body
    # (a plain VP8 file with a trailing EXIF chunk is not a real extended file; the check must not trust it)
    out = cu.process_upload(tagged)
    assert (not out.ok) or b"SECRET" not in out.data
    ext = (Path(__file__).parent / "fixtures" / "candidate_images" / "vp8x_alpha_400.webp").read_bytes()
    chunks = ext[12:]
    exif = b"EXIF" + (6).to_bytes(4, "little") + b"SECRET"
    vp8x = bytearray(chunks[:18])
    vp8x[8] |= 0x08
    rest = chunks[18:]
    new = bytes(vp8x) + exif + rest
    data = b"RIFF" + (4 + len(new)).to_bytes(4, "little") + b"WEBP" + new
    done = cu.process_upload(data)
    assert done.ok and b"SECRET" not in done.data and ci.webp_dimensions(done.data) == (400, 400)
    assert cu.process_upload(b"\xff\xd8\xff\xe0" + b"\x00" * 100).reason == "photo_tool_missing"


def test_png_and_jpeg_uploads_become_clean_400_square_webp(web):
    pytest.importorskip("PIL")
    app, client, static = web
    th = _admin_token(app, client)
    for data, name, ctype in ((png_bytes(), "a.png", "image/png"), (png_bytes(exif=True), "b.jpg", "image/jpeg")):
        res = upload(app, client, th, data, name, ctype)
        body = res.get_json()
        assert res.status_code == 200 and body["ok"], body
        assert (body["width"], body["height"]) == (400, 400) and body["size"] <= ci.MAX_IMAGE_BYTES
        raw = (static / body["image_path"]).read_bytes()
        assert b"SECRETCAMERA" not in raw and b"EXIF" not in raw
        assert ci.validate_image(body["image_path"], body["image_sha256"], static).ok
    assert len(actions("upload_candidate_picture")) == 2


def test_decompression_bomb_style_picture_is_refused(web):
    pytest.importorskip("PIL")
    Image = pytest.importorskip("PIL.Image")
    app, client, static = web
    th = _admin_token(app, client)
    out = io.BytesIO()
    Image.new("1", (9000, 9000)).save(out, format="PNG")      # 81 megapixels, tiny file
    res = upload(app, client, th, out.getvalue())
    assert res.status_code == 400 and "pixels" in res.get_json()["message"]
    assert files_under(static) == []


def test_editor_page_wording_is_plain_and_ids_free(web):
    app, client, static = web
    th = _admin_token(app, client)
    client.post("/admin/ballot", data=editor_fields(app, th, POSITIONS))
    html = client.get("/admin/ballot").get_data(as_text=True)
    from tests.test_t275_plain_admin_language import jargon_hits, visible_text
    assert not jargon_hits(visible_text(html))


def test_editor_script_is_self_hosted_and_builds_no_html_from_text():
    js = (Path(__file__).parent.parent / "app" / "static" / "ballot-editor.js").read_text()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "http://", "https://"):
        assert banned not in js, banned
    css = (Path(__file__).parent.parent / "app" / "static" / "app.css").read_text()
    assert ".js .js-only" in css and ".editor-candidate" in css


def test_operator_script_and_web_upload_share_one_encoder():
    text = (Path(__file__).parent.parent / "scripts" / "prepare_candidate_image.py").read_text()
    assert "from app.candidate_upload import" in text and "encode_webp" in text


# --- the 100 KB picture limit: enforced everywhere, never by hand ---------------------------------

from tests.test_candidate_images import padded_extended, place  # noqa: E402

OVER = padded_extended(ci.MAX_IMAGE_BYTES + 2)


def test_limit_helper_script_refuses_a_picture_it_cannot_fit(tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    import importlib.util
    root = Path(__file__).parent.parent
    spec = importlib.util.spec_from_file_location("prepare_candidate_image_t276", root / "scripts" / "prepare_candidate_image.py")
    script = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = script
    spec.loader.exec_module(script)
    source = tmp_path / "in.png"
    source.write_bytes(png_bytes())
    monkeypatch.setattr(script, "MAX_IMAGE_BYTES", 50)
    with pytest.raises(ValueError):
        script.prepare_image(source, tmp_path / "out")
    assert not list((tmp_path / "out").glob("*.webp")) if (tmp_path / "out").exists() else True


def test_limit_on_ballot_save_names_the_candidate_and_the_limit(web):
    app, client, static = web
    th = _admin_token(app, client)
    before = stored(app, th)
    path = place(static, OVER)
    res = client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("Candidate A", path, sha(OVER)), ("Candidate B", "", "")])]))
    text = res.get_data(as_text=True)
    assert res.status_code == 200 and "Candidate A&#39;s picture is over the 100 KB limit" in text
    assert stored(app, th) == before
    raw = [{"title": "Chair", "display_order": 1, "choices": [
        {"label": "Candidate A", "display_order": 1, "image_path": path, "image_sha256": sha(OVER)}]}]
    res = client.post("/admin/ballot", data={"csrf_token": _csrf(app, th), "ballot_json": json.dumps(raw)})
    assert "over the 100 KB limit" in res.get_data(as_text=True) and stored(app, th) == before


def test_limit_at_freeze_refuses_a_picture_that_grew_after_saving(web):
    app, client, static = web
    th = _admin_token(app, client)
    path = place(static, LOSSY)
    digest = sha(LOSSY)
    ok = client.post("/admin/ballot", data=editor_fields(app, th, [("Chair", False, [("Candidate A", path, digest), ("Candidate B", "", "")])]))
    assert ok.status_code == 303
    (static / path).write_bytes(OVER)
    res = client.post("/admin/ballot/freeze", data={"csrf_token": _csrf(app, th), "confirm_freeze": "yes"})
    text = res.get_data(as_text=True)
    assert res.status_code == 200 and "Candidate A&#39;s picture is over the 100 KB limit" in text
    page = client.get("/admin/ballot").get_data(as_text=True)
    assert "Not frozen" in page and "over the 100 KB limit" in page


def test_limit_in_the_upload_path_without_the_photo_tool(web, monkeypatch):
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    th = _admin_token(app, client)
    res = upload(app, client, th, OVER, "big.webp", "image/webp")
    assert res.status_code == 400 and "100 KB" in res.get_json()["message"]
    assert files_under(static) == [] and actions("upload_candidate_picture") == []


def test_limit_in_the_upload_path_with_the_photo_tool_never_stores_an_oversize_file(web):
    Image = pytest.importorskip("PIL.Image")
    import os
    app, client, static = web
    th = _admin_token(app, client)
    noisy = Image.frombytes("RGB", (1200, 1200), os.urandom(1200 * 1200 * 3))
    out = io.BytesIO()
    noisy.save(out, format="PNG")
    res = upload(app, client, th, out.getvalue())
    body = res.get_json()
    if body["ok"]:
        assert body["size"] <= ci.MAX_IMAGE_BYTES
        assert all((static / "candidates" / n).stat().st_size <= ci.MAX_IMAGE_BYTES for n in files_under(static))
    else:
        assert "100 KB" in body["message"] and files_under(static) == []


def test_pictures_card_and_preview_have_no_technical_collapsibles_or_size_chores(web):
    app, client, static = web
    th = _admin_token(app, client)
    html = client.get("/admin/ballot").get_data(as_text=True)
    card = html.split("<h2>Candidate Pictures</h2>")[1].split("</div>")[0]
    assert "<details" not in card and "Check the sizes" not in html and "before freezing" not in card
    positions = html.split("<h2>Preview of the saved ballot</h2>")[1].split('<details class="detail-collapsible advanced-ballot">')[0]
    assert "<details class=\"detail-collapsible\"" not in positions
    assert "fingerprint" not in positions.lower()


# --- review fixes (T281 to T285) -----------------------------------------------------------------

ROOT = Path(__file__).parent.parent


def test_unit_lets_the_service_write_only_the_candidate_folder_and_deploy_prepares_it():
    unit = (ROOT / "deploy" / "systemd" / "voting.service").read_text()
    assert "ProtectSystem=strict" in unit
    assert re.findall(r"^ReadWritePaths=(.*)$", unit, re.M) == ["/opt/voting/app/static/candidates"]
    deploy = (ROOT / "scripts" / "deploy.sh").read_text()
    reset = deploy.index('chown -R root:voting "${REPO_ROOT}"')
    folder = deploy.index('chown voting:voting "${CANDIDATE_DIR}"')
    reload_ = deploy.index("systemctl daemon-reload")
    restart = deploy.index('systemctl restart "${SERVICE_NAME}"')
    assert reset < folder < reload_ < restart          # created after the recursive reset, before the unit starts
    assert "git clean" not in deploy and "rsync" not in deploy


def test_source_pixel_cap_is_12_million_and_small_pictures_still_work():
    Image = pytest.importorskip("PIL.Image")
    assert cu.MAX_SOURCE_PIXELS == 12_000_000
    out = io.BytesIO()
    Image.new("RGB", (4000, 3001)).save(out, format="PNG")      # 12.004 megapixels
    assert cu.process_upload(out.getvalue()).reason == "too_many_pixels"
    out = io.BytesIO()
    Image.new("RGB", (4000, 3000)).save(out, format="PNG")      # exactly 12 megapixels
    done = cu.process_upload(out.getvalue())
    assert done.ok and (done.width, done.height) == (400, 400)


def test_large_photo_is_reduced_before_colour_conversion_and_rotation():
    Image = pytest.importorskip("PIL.Image")
    seen = []
    real = Image.Image.convert

    def spy(self, *a, **k):
        if a and a[0] == "RGB":
            seen.append(self.size)
        return real(self, *a, **k)

    out = io.BytesIO()
    Image.new("RGBA", (3000, 2000), (10, 20, 30, 255)).save(out, format="PNG")
    Image.Image.convert = spy
    try:
        done = cu.process_upload(out.getvalue())
    finally:
        Image.Image.convert = real
    assert done.ok
    assert seen and min(seen[0]) <= cu.WORKING_SHORT_SIDE, seen      # converted only after reduction


def test_only_one_picture_is_processed_at_a_time(web):
    pytest.importorskip("PIL")
    app, client, static = web
    th = _admin_token(app, client)
    assert cu._PROCESSING.acquire(blocking=False)
    try:
        assert cu.process_upload(png_bytes()).reason == "busy"
        res = upload(app, client, th, png_bytes())
    finally:
        cu._PROCESSING.release()
    assert res.status_code == 429
    assert res.get_json()["message"] == "Another picture is being processed. Try again in a moment."
    assert files_under(static) == [] and actions("upload_candidate_picture") == []
    assert cu._PROCESSING.acquire(blocking=False)               # released after a normal run too
    cu._PROCESSING.release()
    assert upload(app, client, th, png_bytes()).status_code == 200
    assert cu._PROCESSING.acquire(blocking=False)
    cu._PROCESSING.release()


def test_failed_store_leaves_no_audit_row(web, monkeypatch):
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    th = _admin_token(app, client)

    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(cu, "store", broken)
    res = upload(app, client, th, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 500 and res.get_json()["ok"] is False
    assert actions("upload_candidate_picture") == [] and files_under(static) == []


def _session_without_step_up(app):
    import os
    from app.security import hash_token
    raw = "nostep-" + os.urandom(8).hex()
    th = hash_token(raw)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (th,))
    c = app.test_client()
    c.set_cookie("a_session", raw, path="/admin")
    return c, th


def test_refused_audit_removes_the_new_file_but_never_one_that_already_existed(web, monkeypatch):
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    c2, th2 = _session_without_step_up(app)
    res = upload(app, c2, th2, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 403 and files_under(static) == []         # new file removed
    path = place(static, LOSSY)                                          # same bytes already on disk
    res = upload(app, c2, th2, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 403
    assert (static / path).read_bytes() == LOSSY                         # pre-existing file kept
    assert actions("upload_candidate_picture") == []


def test_audit_failure_after_a_new_file_removes_it(web, monkeypatch):
    monkeypatch.setattr(cu, "_pillow", lambda: None)
    app, client, static = web
    th = _admin_token(app, client)
    import app.admin.routes as routes

    class Boom:
        def __enter__(self):
            raise psycopg.OperationalError("down")

        def __exit__(self, *a):
            return False
    real = routes.get_admin_connection
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        return Boom() if calls["n"] >= 3 else real()
    monkeypatch.setattr(routes, "get_admin_connection", flaky)
    res = upload(app, client, th, LOSSY, "a.webp", "image/webp")
    assert res.status_code == 500 and files_under(static) == []


def test_picture_audit_function_grants_in_the_catalog():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT oid FROM pg_proc WHERE oid = to_regprocedure('admin_record_picture_upload(bytea,text,integer)');")
            oid = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM pg_proc p, aclexplode(p.proacl) a WHERE p.oid = %s AND a.grantee = 0;", (oid,))
            assert cur.fetchone()[0] == 0
            for role, expected in (("admin_app", True), ("voter_app", False), ("close_role", False), ("reporting", False)):
                cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (role, oid))
                assert cur.fetchone()[0] is expected, role


def test_webp_metadata_strip_returns_a_reason_not_a_sentinel():
    ok, why = cu._strip_webp_metadata(LOSSY)
    assert ok is not None and why is None
    assert cu._strip_webp_metadata(b"RIFF" + b"\x00" * 40) == (None, "unreadable")
    ext = (ROOT / "tests" / "fixtures" / "candidate_images" / "vp8x_alpha_400.webp").read_bytes()
    body = ext[12:] + b"ANMF" + (4).to_bytes(4, "little") + b"\x00" * 4
    anim = b"RIFF" + (4 + len(body)).to_bytes(4, "little") + b"WEBP" + body
    assert cu._strip_webp_metadata(anim) == (None, "animated")
    assert 'return b"ANIM"' not in (ROOT / "app" / "candidate_upload.py").read_text()
