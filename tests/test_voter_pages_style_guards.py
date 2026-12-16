"""Voter pages style 1: the remaining voter pages (not open, closed, already voted, done, results,
verify and the no-script review) are restyled in CSS only, in one block appended after the ballot block.

Pins: every selector of the block starts with exactly one of the eight page guards, each a :has() test
(so a browser without :has() drops every rule); the guards are disjoint on the rendered pages they are
meant for and match no login, ballot, entry or error page; the block defines only --vp- custom
properties, generates no text, loads nothing and touches no login, ballot or console rule; the --ds- and
--bal- tokens keep their values; no template gained a body hook. The real-browser side, including every
admin page, is tests/test_voter_pages_style_browser.py.
"""
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

CSS = Path("app/static/app.css").read_text(encoding="utf-8")
MARKER = "VOTER PAGES restyle (voter-pages-style-1)"
BALLOT_MARKER = "VOTER BALLOT restyle (ballot-redesign-1)"
TEMPLATES = Path("app/templates")

GUARDS = {
    "not_open": 'body.entry:not(:has(form)):has(> .main-content > .card > h2 + p:not([class]))',
    "closed": 'body:not([class]):has(> .main-content > .card > h2 + p:not([class]))',
    "already_voted": 'body:not([class]):has(> .main-content > .card > h2 + .alert-success + p.text-muted:not(.mt-1))',
    "done": 'body:not([class]):has(> .main-content > .card > h2 + .alert-success + p.text-muted.mt-1)',
    "results": 'body:not([class]):has(> .main-content > .card > form[action="/logout"])',
    "review": 'body:not([class]):has(> .main-content > form#ballot-form[action="/vote"] > .card > .review-list)'
              ':not(:has(#ballot-section))',
    "verify": 'body:not([class]):has(> .main-content > .card > .table-info)',
    "verify_none": 'body:not([class]):has(> .main-content > .card:only-child > h2:first-child + p.text-muted:last-child)',
}

# Rendered page -> the one guard it must match (None: it must match no guard). The cases are the shared
# T273 contexts for every voter page and entry page, plus the variants they do not cover.
PAGE_EXPECT = {
    "not_open": "not_open", "not_open_scheduled": "not_open",
    "closed": "closed", "closed_unpublished": "closed", "closed_results_allowed": "closed",
    "already_voted": "already_voted", "done": "done", "done_without_name": "done",
    "results": "results", "results_empty": "results", "review": "review",
    "verify": "verify", "verify_closed": "verify", "verify_draft": "verify", "verify_unavailable": "verify_none",
    "ballot": None, "ballot_error": None, "error_page": None, "error_page_404": None,
    "voter_login": None, "voter_login_error": None, "voter_login_expired": None,
    "admin_login": None, "admin_login_error": None, "admin_step_up": None,
    # The stale review, vote and logout forms (master 0c853ba): alert plus "Start again", no card, no form.
    "stale_form_page": None,
}


def _block():
    start = CSS.index(MARKER)
    return CSS[CSS.rindex("/*", 0, start):]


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


def _selectors(prelude):
    """Split a selector list on top-level commas only."""
    out, depth, cur = [], 0, ""
    for ch in prelude:
        depth += {"(": 1, ")": -1, "[": 1, "]": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    out.append(cur.strip())
    return out


def test_block_exists_once_after_the_ballot_block_at_the_end():
    assert CSS.count(MARKER) == 1
    assert CSS.index(MARKER) > CSS.index(BALLOT_MARKER)
    # Nothing follows the block except its own rules: it is the last block in the stylesheet.
    assert "==========" not in _strip_comments(_block())
    assert _block().count("/* ====") == 1


def test_every_selector_starts_with_exactly_one_page_guard():
    rules = list(_rules(_block()))
    assert len(rules) > 80
    used = set()
    for prelude, _body in rules:
        if prelude == ":root":
            continue
        for selector in _selectors(prelude):
            hits = [name for name, guard in GUARDS.items()
                    if selector == guard or selector.startswith(guard + " ")
                    or (selector.startswith(guard) and selector[len(guard)] in ":")]
            # A longer guard never starts with a shorter one, so a selector has exactly one owner.
            assert len(hits) == 1, selector
            used.add(hits[0])
            # Whatever follows the guard is a descendant target, never another body-level test.
            rest = selector[len(GUARDS[hits[0]]):]
            assert not rest.strip().startswith("body"), selector
    assert used == set(GUARDS), used


def test_every_guard_needs_has_so_old_browsers_drop_the_whole_block():
    for name, guard in GUARDS.items():
        assert guard.startswith("body"), name
        assert ":has(" in guard, name
    for prelude, _body in _rules(_block()):
        if prelude != ":root":
            for selector in _selectors(prelude):
                assert ":has(" in selector, selector


def test_only_media_and_container_queries_are_used_as_at_rules():
    at_rules = set(re.findall(r"@[a-z-]+", _strip_comments(_block())))
    assert at_rules == {"@media", "@container"}, at_rules


def test_block_defines_only_vp_custom_properties_used_nowhere_else():
    roots = [body for prelude, body in _rules(_block()) if prelude == ":root"]
    assert len(roots) == 1
    defined = re.findall(r"(--[\w-]+)\s*:", roots[0])
    assert defined and all(name.startswith("--vp-") for name in defined), defined
    for prelude, body in _rules(_block()):
        if prelude != ":root":
            assert not re.search(r"(?<![\w(])--[\w-]+\s*:", body), prelude
    before = CSS[:CSS.index(MARKER)]
    assert "--vp-" not in before
    # Every token the block reads exists.
    for name in set(re.findall(r"var\((--[\w-]+)", _block())):
        assert re.search(rf"{re.escape(name)}\s*:", CSS), name


def test_ds_and_bal_tokens_keep_their_values_and_are_defined_once():
    expected = {
        "--ds-hero-top": "#A002A2", "--ds-hero-bottom": "#6E0A6C", "--ds-gold": "#E3CA94",
        "--ds-gold-deep": "#D6B97F", "--ds-page-bg": "#EBEAF0", "--ds-page-dot": "rgba(65, 58, 115, 0.10)",
        "--ds-card-bg": "#FAFAFC", "--ds-card-line": "#E4E1EC", "--ds-ink": "var(--ink)",
        "--ds-ink-muted": "var(--muted-plum)", "--ds-primary": "var(--convocation-violet)",
        "--ds-primary-hover": "var(--violet-hover)", "--ds-field-line": "#857F99", "--ds-placeholder": "#6B6479",
        "--ds-on-hero": "#FFFFFF", "--ds-danger": "var(--warning-red)", "--ds-danger-tint": "var(--warning-red-tint)",
        "--ds-danger-line": "var(--red-line)", "--ds-info-tint": "var(--lavender-tint)", "--ds-info-line": "var(--line)",
        "--ds-space-1": "0.25rem", "--ds-space-2": "0.5rem", "--ds-space-3": "0.75rem", "--ds-space-4": "1rem",
        "--ds-space-5": "1.5rem", "--ds-space-6": "2rem", "--ds-space-7": "3rem",
        "--ds-radius-sm": "10px", "--ds-radius-md": "14px", "--ds-radius-lg": "24px",
        "--ds-text-base": "1.0625rem", "--ds-text-input": "1.125rem", "--ds-text-title": "1.75rem",
        "--ds-text-heading": "2rem",
        "--ds-shadow-card": "0 2px 4px rgba(31, 26, 43, 0.05), 0 18px 40px rgba(65, 58, 115, 0.14)",
        "--ds-shadow-button": "0 10px 20px rgba(65, 58, 115, 0.28)",
        "--ds-shadow-logo": "0 4px 12px rgba(0, 0, 0, 0.25)",
        "--ds-focus-ring": "0 0 0 4px rgba(65, 58, 115, 0.22)",
        "--bal-tile-line": "var(--ds-field-line)", "--bal-selected-bg": "#F1ECF7", "--bal-gold-tint": "#FBF6EA",
        "--bal-tap": "3rem", "--bal-shadow-tile": "0 6px 16px rgba(65, 58, 115, 0.16)",
        "--bal-shadow-current": "4px 4px 0 var(--ds-primary)",
    }
    css = _strip_comments(CSS)
    defined = set(re.findall(r"(--(?:ds|bal)-[\w-]+)\s*:", css))
    assert defined == set(expected), defined ^ set(expected)
    for name, value in expected.items():
        found = re.findall(rf"{re.escape(name)}\s*:\s*([^;]+);", css)
        assert found == [value], (name, found)


def test_block_touches_no_login_ballot_or_console_rule():
    code = _strip_comments(_block())
    for other in (".console", 'form[action="/login"]', "body:has(#ballot-section)", "body.entry:has(",
                  ".entry ", "body.console"):
        assert other not in code, other


def test_no_text_no_url_no_import_no_important():
    code = _strip_comments(_block())
    for banned in ("url(", "@import", "!important", "attr(", "counter(", "expression(", "@font-face"):
        assert banned not in code, banned
    for prelude, body in _rules(_block()):
        for value in re.findall(r"(?<![\w-])content\s*:\s*([^;]+);", body):
            assert value.strip() in ('""', "none"), (prelude, value)
            assert prelude.endswith("::before"), prelude


def test_no_template_gained_a_body_hook():
    hooks = sorted(str(p) for p in TEMPLATES.rglob("*.html") if "body_attrs" in p.read_text(encoding="utf-8"))
    assert [h for h in hooks if "/voter/" in h] == ["app/templates/voter/login.html", "app/templates/voter/not_open.html"]
    for name in ("already_voted", "closed", "done", "results", "review", "verify", "ballot"):
        assert "body_attrs" not in (TEMPLATES / "voter" / f"{name}.html").read_text(encoding="utf-8"), name
    # Every admin template is body.console or body.entry with a form, which no guard can match.
    for p in (TEMPLATES / "admin").glob("*.html"):
        if p.name.startswith("_"):
            continue
        text = p.read_text(encoding="utf-8")
        assert ('{% block body_attrs %} class="console"{% endblock %}' in text
                or ('{% block body_attrs %} class="entry"{% endblock %}' in text and "<form" in text)), p.name


# --- A small structural matcher for the fixture pages (the browser test runs the real selectors) ----

class _Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    @property
    def classes(self):
        return set((self.attrs.get("class") or "").split())


class _Tree(HTMLParser):
    VOID = {"meta", "link", "img", "input", "br", "hr"}

    def __init__(self, html):
        super().__init__()
        self.root = _Node("#root", [], None)
        self.cur = self.root
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in self.VOID:
            self.cur = node

    def handle_endtag(self, tag):
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root:
            self.cur = n.parent


def _find(node, pred):
    if pred(node):
        yield node
    for c in node.children:
        yield from _find(c, pred)


def _structure(html):
    """The facts the guards test, read from the parsed page."""
    tree = _Tree(html)
    body = next(_find(tree.root, lambda n: n.tag == "body"))
    main = next(c for c in body.children if "main-content" in c.classes)
    cards = [c for c in main.children if "card" in c.classes]
    forms = [c for c in main.children if c.tag == "form"]

    def seq(card):
        return [(c.tag, c.classes) for c in card.children]

    def h2_then(card, *preds):
        s = seq(card)
        for i, (tag, _cls) in enumerate(s):
            if tag == "h2" and len(s) > i + len(preds) and all(p(s[i + 1 + k]) for k, p in enumerate(preds)):
                return True
        return False

    plain_p = lambda t: t[0] == "p" and not t[1]  # noqa: E731
    success = lambda t: "alert-success" in t[1]  # noqa: E731
    muted = lambda t: t[0] == "p" and "text-muted" in t[1] and "mt-1" not in t[1]  # noqa: E731
    muted_mt = lambda t: t[0] == "p" and {"text-muted", "mt-1"} <= t[1]  # noqa: E731
    body_class = body.attrs.get("class")
    has_form = any(True for _ in _find(body, lambda n: n.tag == "form"))
    has_ballot_section = any(True for _ in _find(body, lambda n: n.attrs.get("id") == "ballot-section"))
    no_class = body_class is None
    return {
        "not_open": body.classes == {"entry"} and not has_form and any(h2_then(c, plain_p) for c in cards),
        "closed": no_class and any(h2_then(c, plain_p) for c in cards),
        "already_voted": no_class and any(h2_then(c, success, muted) for c in cards),
        "done": no_class and any(h2_then(c, success, muted_mt) for c in cards),
        "results": no_class and any(ch.tag == "form" and ch.attrs.get("action") == "/logout"
                                    for c in cards for ch in c.children),
        "review": no_class and not has_ballot_section and any(
            f.attrs.get("id") == "ballot-form" and f.attrs.get("action") == "/vote"
            and any("card" in c.classes and any("review-list" in x.classes for x in c.children) for c in f.children)
            for f in forms),
        "verify": no_class and any(any("table-info" in x.classes for x in c.children) for c in cards),
        "verify_none": no_class and len(main.children) == 1 and len(cards) == 1
                       and [t for t, _ in seq(cards[0])] == ["h2", "p"] and "text-muted" in seq(cards[0])[1][1],
    }


@pytest.fixture(scope="module")
def rendered():
    from app import create_app
    from app.config import Config
    from t273_voter_page_cases import CSRF, ENTRY_CASES, VERIFY_INFO, VOTER_FLOW_CASES, render_cases
    app = create_app(Config(
        secret_key=b"voter-pages-style-guard-key-32by", election_timezone="Africa/Lagos",
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin="postgresql://admin_app@localhost:5432/voting_dev?host=/tmp",
        max_pool_conn=1, min_pool_conn=0))
    draft = {**VERIFY_INFO, "status": "draft", "opens_at": None, "published_closes_at": None,
             "published_window_minutes": None, "roster_hash": None, "initial_voter_count": None,
             "voter_count": None, "post_freeze_additions_count": None, "ballot_hash": None, "published_at": None}
    extra = [
        ("closed_results_allowed", "voter/closed.html",
         {"published_closes_at": "2026-11-09T11:00:02+01:00", "results_allowed": True}),
        ("done_without_name", "voter/done.html", {}),
        ("results_empty", "voter/results.html", {"positions": [], "csrf_token": CSRF}),
        ("verify_draft", "voter/verify.html", {"election": draft}),
        ("error_page_404", "base.html", {"page_error": "Page not found."}),
        ("voter_login_expired", "voter/login.html", {"csrf_token": CSRF, "notice_message": "Session ended."}),
        ("admin_step_up", "admin/step_up.html", {"csrf_token": CSRF}),
    ]
    return render_cases(app, VOTER_FLOW_CASES + ENTRY_CASES + extra)


def test_every_page_case_is_checked(rendered):
    assert set(rendered) == set(PAGE_EXPECT)


@pytest.mark.parametrize("name", sorted(PAGE_EXPECT))
def test_each_rendered_page_matches_exactly_its_own_guard(rendered, name):
    facts = _structure(rendered[name])
    matched = sorted(k for k, v in facts.items() if v)
    want = PAGE_EXPECT[name]
    assert matched == ([want] if want else []), (name, matched)


def test_stale_form_page_matches_no_guard(rendered):
    """The page the stale review, vote and logout forms render (base.html with page_error and the Start again
    link) has no card and no form in the main column, so it fails every guard and keeps its look."""
    html = rendered["stale_form_page"]
    assert '<a class="btn" href="/">Start again</a>' in html and "This page is out of date." in html
    facts = _structure(html)
    assert not any(facts.values()), facts
    assert 'class="card' not in html and "<form" not in html.split('<main class="main-content">')[1]


# --- The existing login and ballot blocks are pinned to the reference commit, read from git -------------

REFERENCE = "0c853ba"  # origin/master when voter-pages-style-1 was merged with it
LOGIN_START = "DESIGN TOKENS v1"
BALLOT_START = "VOTER BALLOT restyle (ballot-redesign-1)"


def _banner_start(css, marker):
    return css.rindex("/* ====", 0, css.index(marker))


def _reference_css():
    proc = subprocess.run(["git", "show", f"{REFERENCE}:app/static/app.css"], capture_output=True, text=True)
    assert proc.returncode == 0, f"reference commit {REFERENCE} not in this clone: {proc.stderr.strip()}"
    return proc.stdout


def test_login_and_ballot_blocks_are_byte_identical_to_the_reference_commit():
    ref = _reference_css()
    assert MARKER not in ref
    # In the reference the ballot block runs to the end of the file; on the branch the voter-pages block follows.
    ref_login = ref[_banner_start(ref, LOGIN_START):_banner_start(ref, BALLOT_START)]
    ref_ballot = ref[_banner_start(ref, BALLOT_START):]
    login = CSS[_banner_start(CSS, LOGIN_START):_banner_start(CSS, BALLOT_START)]
    ballot = CSS[_banner_start(CSS, BALLOT_START):_banner_start(CSS, MARKER)]
    assert login == ref_login, "the login block (--ds- tokens and login rules) differs from " + REFERENCE
    assert ballot.rstrip("\n") == ref_ballot.rstrip("\n"), "the ballot block differs from " + REFERENCE
    assert len(login) > 5000 and len(ballot) > 15000
