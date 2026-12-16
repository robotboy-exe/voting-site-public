"""Admin pages show a plain phrase for each picture-check reason, never the raw code.

app.candidate_images.PLAIN_REASON holds one phrase per code that validate_image can return;
plain_reason() gives the fallback for anything else. The admin ballot page uses the picture_reason
template filter at its three places, and _image_problem_message uses plain_reason for the save,
freeze and open messages.
"""
import ast
from pathlib import Path

import pytest

from app import candidate_images as ci
from tests.test_candidate_images import (  # noqa: F401 (fixture)
    LOSSLESS, LOSSY, _admin_token, _image_ballot, _post_ballot, place, sha, web,
)
from tests.test_t275_plain_admin_language import jargon_hits, visible_text


def _validate_image_codes():
    """Every reason= string literal in validate_image, read from the source."""
    tree = ast.parse(Path(ci.__file__).read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "validate_image")
    return {
        kw.value.value
        for node in ast.walk(fn) if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "reason" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
    }


def test_every_code_validate_image_can_return_has_a_phrase():
    codes = _validate_image_codes()
    assert len(codes) == 11, codes
    assert codes == set(ci.PLAIN_REASON), codes ^ set(ci.PLAIN_REASON)


def test_no_phrase_contains_a_raw_code_and_every_phrase_is_plain():
    phrases = list(ci.PLAIN_REASON.values()) + [ci.PLAIN_REASON_FALLBACK]
    for phrase in phrases:
        for code in ci.PLAIN_REASON:
            assert code not in phrase, (code, phrase)
        assert "_" not in phrase, phrase
        assert not jargon_hits(phrase), (phrase, jargon_hits(phrase))
    assert len(set(ci.PLAIN_REASON.values())) == len(ci.PLAIN_REASON)


@pytest.mark.parametrize("code", ["", "weird_new_code", None, 7, "MISSING_FILE"])
def test_unknown_codes_get_the_fallback(code):
    assert ci.plain_reason(code) == ci.PLAIN_REASON_FALLBACK == "the picture did not pass the check"


def test_known_codes_map_to_their_phrase_and_the_filter_matches():
    from app.admin.routes import picture_reason
    for code, phrase in ci.PLAIN_REASON.items():
        assert ci.plain_reason(code) == phrase
        assert picture_reason(code) == phrase


def test_ballot_page_and_messages_show_the_phrase_not_the_code(web):
    app, client, static = web
    token_hash = _admin_token(app, client)

    # Save message: a missing file is named by its phrase.
    missing = _post_ballot(app, client, token_hash, _image_ballot(f"candidates/{'a' * 64}.webp", "a" * 64))
    text = missing.get_data(as_text=True)
    assert "Chair / Candidate A: the picture file is missing" in text
    assert "missing_file" not in text

    # A saved picture whose file is later changed: the picture list, the editor note and the
    # preview alert all show the digest-mismatch phrase.
    path = place(static, LOSSY)
    saved = _post_ballot(app, client, token_hash, _image_ballot(path, sha(LOSSY)))
    assert saved.status_code == 303
    (static / path).write_bytes(LOSSLESS)
    html = client.get("/admin/ballot").get_data(as_text=True)
    phrase = ci.PLAIN_REASON["digest_mismatch"]
    assert f'<span class="badge badge-warning">{phrase}</span>' in html
    assert f"Picture problem: {phrase}" in html
    assert f"Picture not shown: {phrase} ({path})" in html
    assert "digest_mismatch" not in html
    assert "digest_mismatch" not in visible_text(html)
