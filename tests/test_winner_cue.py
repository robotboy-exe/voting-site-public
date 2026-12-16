"""Voter results page: "Winner" / "Tied" cue on each contested position.

Rule (decided by the operator): the candidate with the highest count among the counts the page already
receives is marked "Winner"; two or more sharing a highest count above zero are each marked "Tied"
and nobody is "Winner"; every candidate on zero votes, and an unopposed position, get no cue. The cue is
computed in the view from those counts only; certification changes no number. Only the words
"Winner" and "Tied" are new. No JavaScript, and the cue never shows where results are hidden.
"""
import re
from pathlib import Path

import psycopg
import pytest

from helpers import force_open_election
from t273_voter_page_cases import CSRF
from test_voter_routes import (  # noqa: F401 (app_client is a fixture)
    ADMIN_URL, OWNER_URL, _login, _make_unopposed, _position_cards, app_client, reset_dev_db,
)
from app.voter.routes import _mark_outcomes

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app" / "static" / "app.css").read_text(encoding="utf-8")
BADGE = re.compile(r'<span class="result-badge result-badge-(winner|tied)">(Winner|Tied)</span>')


# ---------------------------------------------------------------------------
# The rule itself (hermetic)
# ---------------------------------------------------------------------------

def _pos(*votes, title="P"):
    return {"title": title, "choices": [{"label": f"C{i}", "votes": v} for i, v in enumerate(votes, 1)]}


def _outcomes(*votes):
    return [c.get("outcome") for c in _mark_outcomes([_pos(*votes)])[0]["choices"]]


def test_clear_winner_is_the_single_highest_count():
    assert _outcomes(7, 3) == ["winner", None]
    assert _outcomes(3, 9, 9 - 1) == [None, "winner", None]
    assert _outcomes(0, 1) == [None, "winner"]  # one vote is still a clear winner


def test_two_way_tie_for_first_marks_both_tied_and_nobody_winner():
    assert _outcomes(5, 5) == ["tied", "tied"]
    assert _outcomes(2, 5, 5) == [None, "tied", "tied"]  # a tie for first among three


def test_three_way_tie_marks_all_three_tied():
    assert _outcomes(4, 4, 4) == ["tied", "tied", "tied"]


def test_all_zero_votes_gets_no_cue():
    assert _outcomes(0, 0) == [None, None]
    assert _outcomes(0, 0, 0) == [None, None, None]


def test_unopposed_position_gets_no_cue_whatever_its_count():
    assert _outcomes(10) == [None]
    assert _outcomes(0) == [None]
    assert _mark_outcomes([{"title": "P", "choices": []}])[0]["choices"] == []


def test_a_tie_below_first_place_is_not_marked():
    assert _outcomes(9, 4, 4) == ["winner", None, None]


def test_missing_or_odd_counts_count_as_zero_and_never_raise():
    choices = [{"label": "A", "votes": None}, {"label": "B"}, {"label": "C", "votes": True}, {"label": "D", "votes": "5"}]
    out = _mark_outcomes([{"title": "P", "choices": choices}])[0]["choices"]
    assert [c.get("outcome") for c in out] == [None, None, None, None]
    assert _mark_outcomes(None) == [] and _mark_outcomes([]) == []


def test_several_positions_are_judged_independently():
    positions = [_pos(7, 3, title="A"), _pos(5, 5, title="B"), _pos(10, title="C"), _pos(0, 0, title="D"),
                 _pos(300, 300, 100, title="E")]
    got = {p["title"]: [c.get("outcome") for c in p["choices"]] for p in _mark_outcomes(positions)}
    assert got == {"A": ["winner", None], "B": ["tied", "tied"], "C": [None], "D": [None, None],
                   "E": ["tied", "tied", None]}


def test_marking_adds_only_an_outcome_key_and_does_not_change_the_input():
    original = [{"title": "P", "position_id": "x", "unopposed": False, "display_order": 1,
                 "choices": [{"label": "A", "votes": 2, "choice_id": "1", "image": None},
                             {"label": "B", "votes": 1, "choice_id": "2", "image": None}]}]
    snapshot = repr(original)
    out = _mark_outcomes(original)
    assert repr(original) == snapshot
    assert set(out[0]) == set(original[0])
    for before, after in zip(original[0]["choices"], out[0]["choices"]):
        assert set(after) - set(before) <= {"outcome"}
        assert {k: after[k] for k in before} == before
    assert [c["votes"] for c in out[0]["choices"]] == [2, 1]  # no number is changed


# ---------------------------------------------------------------------------
# The real page (database, real login, real view)
# ---------------------------------------------------------------------------

EXTRA_POSITIONS = (("Treasurer", 4, ["Gift Okoro", "Hassan Bello"]),
                   ("Publicity Secretary", 5, ["Ifeoma Nwosu", "Jide Ajayi", "Kemi Balogun"]))


def _seed(counts, audience="voters", unopposed=None, extra=False, close=True):
    """Draft election, optional unopposed position and extra positions, open, add counts, then close."""
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET results_audience = %s;", (audience,))
            if unopposed:
                _make_unopposed(cur, unopposed)
            if extra:
                for title, order, labels in EXTRA_POSITIONS:
                    cur.execute("INSERT INTO position (election_id, title, display_order) "
                                "SELECT id, %s, %s FROM election RETURNING id", (title, order))
                    pid = cur.fetchone()[0]
                    for i, label in enumerate(labels, 1):
                        cur.execute("INSERT INTO choice (position_id, label, display_order) VALUES (%s, %s, %s)",
                                    (pid, label, i))
            force_open_election(cur)
            for label, n in counts.items():
                cur.execute("""
                    INSERT INTO selection (election_id, position_id, choice_id)
                    SELECT p.election_id, p.id, c.id FROM choice c JOIN position p ON p.id = c.position_id
                    CROSS JOIN generate_series(1, %s) WHERE c.label = %s;""", (n, label))
            if close:
                cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            return cur.fetchone()[0]


def _results_html(client, app, matric):
    resp, token = _login(client, app, matric)
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/results")
    page = client.get("/results")
    assert page.status_code == 200
    return page.get_data(as_text=True)


def _badges(card_html):
    return [m.group(2) for m in BADGE.finditer(card_html)]


def _row(card_html, label):
    """The <li> of one candidate on a results card."""
    for li in re.findall(r"<li class=\"result-item[^\"]*\">.*?</li>", card_html, flags=re.S):
        if f'<span class="choice-text">{label}</span>' in li:
            return li
    raise AssertionError(f"no row for {label}")


def test_page_marks_a_clear_winner_with_badge_and_row_class(app_client):
    client, app = app_client
    matric = _seed({"Alice Johnson": 3, "Bob Smith": 1, "Carol Danvers": 2, "David Miller": 1})
    cards = _position_cards(_results_html(client, app, matric))
    president = cards["President"]
    assert _badges(president) == ["Winner"]
    alice, bob = _row(president, "Alice Johnson"), _row(president, "Bob Smith")
    assert 'class="result-item result-item-winner"' in alice and ">Winner</span>" in alice
    assert 'class="result-item"' in bob and "result-badge" not in bob
    assert '<strong class="result-votes">3</strong>' in alice and '<strong class="result-votes">1</strong>' in bob
    assert "Tied" not in president


def test_page_marks_a_two_way_tie_as_tied_with_no_winner(app_client):
    client, app = app_client
    matric = _seed({"Alice Johnson": 4, "Bob Smith": 4, "Carol Danvers": 1})
    html = _results_html(client, app, matric)
    president = _position_cards(html)["President"]
    assert _badges(president) == ["Tied", "Tied"]
    assert "result-item-winner" not in president and ">Winner<" not in president
    assert 'class="result-item result-item-tied"' in _row(president, "Alice Johnson")
    assert 'class="result-item result-item-tied"' in _row(president, "Bob Smith")


def test_page_marks_a_three_way_tie(app_client):
    client, app = app_client
    matric = _seed({"Ifeoma Nwosu": 5, "Jide Ajayi": 5, "Kemi Balogun": 5}, extra=True)
    publicity = _position_cards(_results_html(client, app, matric))["Publicity Secretary"]
    assert _badges(publicity) == ["Tied", "Tied", "Tied"]
    assert ">Winner<" not in publicity


def test_page_gives_no_cue_when_every_candidate_is_on_zero_votes(app_client):
    client, app = app_client
    matric = _seed({"Carol Danvers": 2, "David Miller": 1}, extra=True)  # Treasurer has no votes at all
    treasurer = _position_cards(_results_html(client, app, matric))["Treasurer"]
    assert _badges(treasurer) == [] and "result-item-" not in treasurer
    assert treasurer.count('<strong class="result-votes">0</strong>') == 2


def test_unopposed_position_is_unchanged_and_has_no_cue(app_client):
    client, app = app_client
    matric = _seed({"Carol Danvers": 7, "Alice Johnson": 1, "Bob Smith": 1}, unopposed="Vice President")
    cards = _position_cards(_results_html(client, app, matric))
    vp = cards["Vice President"]
    assert 'Elected unopposed.' in vp and _badges(vp) == [] and "result-item-" not in vp
    assert '<strong class="result-votes">7</strong>' in vp


def test_several_positions_with_different_outcomes_on_one_page(app_client):
    client, app = app_client
    matric = _seed({"Alice Johnson": 7, "Bob Smith": 3,            # President: clear winner
                    "Carol Danvers": 5,                            # Vice President: unopposed
                    "Eva Green": 2, "Frank Castle": 2,             # General Secretary: tie
                    "Ifeoma Nwosu": 9, "Jide Ajayi": 9, "Kemi Balogun": 1},  # Publicity: tie for first
                   unopposed="Vice President", extra=True)         # Treasurer: all zero
    html = _results_html(client, app, matric)
    cards = _position_cards(html)
    assert {t: _badges(c) for t, c in cards.items()} == {
        "President": ["Winner"],
        "Vice President": [],
        "General Secretary": ["Tied", "Tied"],
        "Treasurer": [],
        "Publicity Secretary": ["Tied", "Tied"],
    }
    # Kemi (third) is untouched by the tie above her.
    assert "result-badge" not in _row(cards["Publicity Secretary"], "Kemi Balogun")
    # Exactly one Winner on the whole page, and no script anywhere.
    assert html.count(">Winner</span>") == 1 and "<script" not in html


# --- where results are hidden there is no cue ---------------------------------------------------

def _no_cue(html):
    assert "result-badge" not in html and "result-item-winner" not in html and "result-item-tied" not in html
    assert ">Winner<" not in html and ">Tied<" not in html


def test_no_cue_when_the_audience_is_admin_only(app_client):
    client, app = app_client
    matric = _seed({"Alice Johnson": 3, "Bob Smith": 1}, audience="admin_only")
    resp, _ = _login(client, app, matric)
    _no_cue(resp.get_data(as_text=True))
    for path in ("/results", "/closed", "/"):
        page = client.get(path)
        assert page.status_code in (200, 303)
        assert "result-votes" not in page.get_data(as_text=True)
        _no_cue(page.get_data(as_text=True))


def test_no_cue_and_no_results_without_a_session(app_client):
    client, app = app_client
    _seed({"Alice Johnson": 3, "Bob Smith": 1})
    page = client.get("/results")
    assert page.status_code == 303 and page.headers["Location"].endswith("/")
    _no_cue(page.get_data(as_text=True))
    _no_cue(client.get("/closed").get_data(as_text=True))
    _no_cue(client.get("/verify").get_data(as_text=True))


def test_no_cue_while_the_election_is_open(app_client):
    client, app = app_client
    matric = _seed({"Alice Johnson": 3, "Bob Smith": 1}, close=False)
    resp, token = _login(client, app, matric)
    assert resp.status_code == 303 and resp.headers["Location"].endswith("/ballot")
    results = client.get("/results")
    assert results.status_code == 303  # a voting session is not a results session
    _no_cue(results.get_data(as_text=True))
    for path in ("/ballot", "/", "/verify", "/closed", "/not-open"):
        page = client.get(path)
        _no_cue(page.get_data(as_text=True))


def test_no_cue_in_a_draft_election(app_client):
    client, _ = app_client
    reset_dev_db()
    for path in ("/results", "/", "/closed", "/verify", "/not-open"):
        _no_cue(client.get(path).get_data(as_text=True))


def test_admin_pages_show_no_cue(app_client):
    from tests.test_admin_routes import (TEST_PASSWORD_HASH, TEST_TOTP_SECRET, login_admin)
    from app import create_app
    from app.config import Config
    _seed({"Alice Johnson": 3, "Bob Smith": 1})
    admin_app = create_app(Config(
        secret_key=b"test-secret-key-at-least-32-bytes-long!",
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin=ADMIN_URL, election_timezone="Africa/Lagos",
        admin_password_hash=TEST_PASSWORD_HASH, admin_totp_secret=TEST_TOTP_SECRET))
    admin = admin_app.test_client()
    login_admin(admin, admin_app)
    for path in ("/admin/results", "/admin/", "/admin/reconciliation"):
        page = admin.get(path)
        assert page.status_code == 200, path
        html = page.get_data(as_text=True)
        _no_cue(html)
    assert "result-votes" in admin.get("/admin/results").get_data(as_text=True)  # it does show counts


# ---------------------------------------------------------------------------
# Wording, markup and contrast
# ---------------------------------------------------------------------------

def _render(app, positions):
    from flask import render_template
    with app.test_request_context("/"):
        return render_template("voter/results.html", positions=positions, csrf_token=CSRF)


def _words(html):
    return re.sub(r"<[^>]+>", " ", html).split()


def test_the_only_new_words_are_winner_and_tied(app_client):
    _, app = app_client
    plain = [{"title": "P", "unopposed": False, "choices": [
        {"label": "A", "votes": 7, "image": None}, {"label": "B", "votes": 3, "image": None}]},
        {"title": "Q", "unopposed": False, "choices": [
            {"label": "C", "votes": 5, "image": None}, {"label": "D", "votes": 5, "image": None}]}]
    marked = _mark_outcomes(plain)
    without, with_cue = _words(_render(app, plain)), _words(_render(app, marked))
    added = list(with_cue)
    for word in without:
        added.remove(word)
    assert sorted(added) == ["Tied", "Tied", "Winner"]


def test_badges_are_text_not_colour_alone_and_the_page_has_no_script_or_inline_style(app_client):
    _, app = app_client
    html = _render(app, _mark_outcomes([{"title": "P", "unopposed": False, "choices": [
        {"label": "A", "votes": 2, "image": None}, {"label": "B", "votes": 1, "image": None}]}]))
    assert BADGE.search(html) and "<script" not in html and "style=" not in html
    template = (ROOT / "app" / "templates" / "voter" / "results.html").read_text(encoding="utf-8")
    assert "{{ c.outcome }}" in template  # class modifier only; the words are literal text in the template
    assert re.findall(r">(Winner|Tied)<", template) == ["Winner", "Tied"]


def _luminance(hex_color):
    h = hex_color.lstrip("#")
    channels = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a, b):
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _css_block(selector):
    return re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS).group(1)


def _color(value):
    """A hex colour, or the hex value of the :root variable the declaration points at."""
    var = re.search(r"var\((--[\w-]+)\)", value)
    return re.search(re.escape(var.group(1)) + r"\s*:\s*(#[0-9A-Fa-f]{6})", CSS).group(1) if var else value.strip()


def _prop(selector, prop):
    return _color(re.search(r"(?<![\w-])" + prop + r"\s*:\s*([^;]+);", _css_block(selector)).group(1))


def test_badge_text_contrast_is_at_least_4_5_to_1():
    for selector in (".card.position-card .result-badge-winner", ".card.position-card .result-badge-tied"):
        ratio = _ratio(_prop(selector, "color"), _prop(selector, "background"))
        assert ratio >= 4.5, (selector, ratio)
    winner_row = ".card.position-card .result-item-winner"
    # Row text (ink) on the winner tint stays readable, and the stronger border is clearly visible
    # (3:1 for non-text) against both the white card and the tint.
    assert _ratio(_color("var(--ink)"), _prop(winner_row, "background")) >= 4.5
    border = _color(re.search(r"border\s*:\s*[^;]*?(var\(--[\w-]+\))", _css_block(winner_row)).group(1))
    assert _ratio(border, "#FFFFFF") >= 3.0 and _ratio(border, _prop(winner_row, "background")) >= 3.0
