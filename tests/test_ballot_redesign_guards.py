"""Ballot redesign 1 (Option A): the ballot page restyle is CSS only and every rule is gated on
body:has(#ballot-section), which only the voter ballot page can match.

Pins: the guard on every selector of the block; #ballot-section exists in voter/ballot.html only; the
block defines only --bal- custom properties and leaves the login restyle's --ds- values and rules alone;
no visible text from CSS; no markup hook (ballot.html still sets no body_attrs). The real-browser side is
tests/test_ballot_redesign_browser.py.
"""
import re
from pathlib import Path

CSS = Path("app/static/app.css").read_text(encoding="utf-8")
MARKER = "VOTER BALLOT restyle (ballot-redesign-1)"
GUARD = "body:has(#ballot-section)"
TEMPLATES = Path("app/templates")
STATIC = Path("app/static")


def _block():
    start = CSS.index(MARKER)
    start = CSS.rindex("/*", 0, start)
    # The block ends where the next banner-commented block starts (voter-pages-style-1 follows it).
    nxt = CSS.find("/* ======", CSS.index("*/", start))
    return CSS[start:] if nxt == -1 else CSS[start:nxt]


def _strip_comments(text):
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _rules(text):
    """Yield (prelude, body) for every style rule, descending into @media and @container blocks."""
    text = _strip_comments(text)
    i, n = 0, len(text)
    while i < n:
        brace = text.find("{", i)
        if brace == -1:
            assert not text[i:].strip(), text[i:]
            return
        prelude = text[i:brace].strip()
        depth, j = 1, brace + 1
        while depth:
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            j += 1
        body = text[brace + 1:j - 1]
        if prelude.startswith(("@media", "@container")):
            yield from _rules(body)
        else:
            yield prelude, body
        i = j


def test_block_exists_once_at_the_end_of_the_stylesheet():
    assert CSS.count(MARKER) == 1
    assert CSS.index(MARKER) > CSS.index('body.entry:has(form[action="/login"])')


def test_every_selector_in_the_block_is_gated_on_the_ballot_page():
    rules = list(_rules(_block()))
    assert len(rules) > 60
    for prelude, _body in rules:
        if prelude == ":root":
            continue
        for selector in prelude.split(","):
            assert selector.strip().startswith(GUARD + " ") or selector.strip() == GUARD, selector


def test_only_media_and_container_queries_are_used_as_at_rules():
    at_rules = set(re.findall(r"@[a-z-]+", _strip_comments(_block())))
    assert at_rules == {"@media", "@container"}, at_rules


def test_block_defines_only_bal_custom_properties():
    roots = [body for prelude, body in _rules(_block()) if prelude == ":root"]
    assert len(roots) == 1
    defined = re.findall(r"(--[\w-]+)\s*:", roots[0])
    assert defined and all(name.startswith("--bal-") for name in defined), defined
    for prelude, body in _rules(_block()):
        if prelude != ":root":
            assert not re.search(r"(?<![\w(])--[\w-]+\s*:", body), prelude  # no other property defined


def test_login_tokens_keep_their_values_and_are_defined_once():
    expected = {
        "--ds-hero-top": "#A002A2", "--ds-hero-bottom": "#6E0A6C", "--ds-gold": "#E3CA94",
        "--ds-gold-deep": "#D6B97F", "--ds-page-bg": "#EBEAF0", "--ds-card-bg": "#FAFAFC",
        "--ds-card-line": "#E4E1EC", "--ds-primary": "var(--convocation-violet)",
        "--ds-ink-muted": "var(--muted-plum)", "--ds-radius-lg": "24px", "--ds-radius-md": "14px",
        "--ds-text-base": "1.0625rem", "--ds-text-input": "1.125rem",
    }
    for name, value in expected.items():
        found = re.findall(rf"{re.escape(name)}\s*:\s*([^;]+);", CSS)
        assert found == [value], (name, found)


def test_block_touches_no_login_or_console_rule():
    block = _block()
    for other in ("body.entry", ".entry ", ".console", 'form[action="/login"]'):
        assert other not in _strip_comments(block), other


SEGMENT_NUMBER = GUARD + " .screen-seg-check::before"
COUNTER_CONTENT = 'counter(bal-seg) / ""'


def test_no_visible_text_from_css():
    """No text comes from CSS except the progress segment number: a counter with an empty alternative text,
    on the aria-hidden check span only, so no accessible name changes. Everything else is "" or none."""
    counters = []
    for prelude, body in _rules(_block()):
        # The content property only (not justify-content, align-content and the like).
        for value in re.findall(r"(?<![\w-])content\s*:\s*([^;]+);", body):
            value = value.strip()
            if value == COUNTER_CONTENT:
                counters.append(prelude)
                continue
            assert value in ('""', "''", "none"), (prelude, value)
            assert "counter" not in value and "attr(" not in value, (prelude, value)
    assert counters == [SEGMENT_NUMBER], counters


def test_segment_counter_is_scoped_and_follows_the_check():
    rules = {prelude: body for prelude, body in _rules(_block())}
    assert "counter-reset: bal-seg;" in rules[GUARD + " .screen-progress-list"]
    assert "counter-increment: bal-seg;" in rules[GUARD + " .screen-seg"]
    names = set(re.findall(r"counter(?:-reset|-increment)?\s*[:(]\s*([\w-]+)", _strip_comments(_block())))
    assert names == {"bal-seg"}, names
    # The number disappears exactly where the check appears (the class review.js sets).
    assert "content: none;" in rules[GUARD + " .screen-seg-completed .screen-seg-check::before"]
    # The span carrying the number is aria-hidden in the template.
    ballot = (TEMPLATES / "voter" / "ballot.html").read_text(encoding="utf-8")
    assert '<span class="screen-seg-check" aria-hidden="true">&#10003;</span>' in ballot


def test_ballot_section_exists_on_the_voter_ballot_template_only():
    hits = [p for p in TEMPLATES.rglob("*.html") if 'id="ballot-section"' in p.read_text(encoding="utf-8")]
    assert hits == [TEMPLATES / "voter" / "ballot.html"]
    assert not [p for p in TEMPLATES.rglob("*.html") if "ballot-section" in p.read_text(encoding="utf-8")
                and p != TEMPLATES / "voter" / "ballot.html"]
    # No script creates the element anywhere else (review.js only reads it by id).
    for js in STATIC.glob("*.js"):
        text = js.read_text(encoding="utf-8")
        if "ballot-section" in text:
            assert js.name == "review.js" and 'getElementById("ballot-section")' in text
            assert "createElement" not in text.split("ballot-section")[0][-200:]


def test_option_a_adds_no_markup_hook():
    ballot = (TEMPLATES / "voter" / "ballot.html").read_text(encoding="utf-8")
    assert "body_attrs" not in ballot
    assert '{% block body_attrs %}{% endblock %}' in (TEMPLATES / "base.html").read_text(encoding="utf-8")
