"""Voter Portal routes and presentation for Online Student Election.

Implements:
- GET /: Voter login form
- POST /login: Voter authentication, session creation
- POST /logout: Voter session termination (voter_logout)
- GET /ballot: Ballot presentation with mobile-first layout
- POST /vote: Ballot submission through cast_vote
- GET /done: Count-free confirmation page (no choices repeated)
- GET /already-voted: Count-free already-voted view
- GET /closed: Polls closed page with the published closing time T
- GET /results: Count-only per-position results for a matric-authenticated results session
- GET /verify: Public election information page (hashes appear at their publication point)
- GET /not-open: Polls not open page
- GET /healthz: Unauthenticated health check (SELECT 1 through the voter pool)
"""

import json
import secrets
from datetime import datetime, timezone
from flask import Blueprint, Response, render_template, request, redirect, make_response, current_app, url_for, session
from app import ballot_screens, candidate_images
from app.db import get_voter_connection
from app.security import (
    generate_session_token,
    hash_token,
)

voter_bp = Blueprint("voter", __name__)

SESSION_COOKIE_NAME = "v_session"
LOGIN_CSRF_COOKIE_NAME = "login_csrf"
LOGIN_GENERIC_ERROR = "Matric number not valid. Check it and try again."
LOGIN_STALE_ERROR = "This page was out of date. Enter your matric number again."
EXPIRED_NOTICE = "Your time ran out. Log in again."
# Stale review, vote or logout form: reloading resends the same form, so the page links to the site root,
# which always recovers (a fresh ballot, or the recorded-vote page). Logging in again is not suggested:
# during the extra minutes after closing a fresh login is refused while the root keeps the old session.
STALE_FORM_ERROR = "This page is out of date."


def get_current_session_token():
    return request.cookies.get(SESSION_COOKIE_NAME)


def _clear_voter_session_state():
    session.pop("voter_expires_at", None)


def _parse_expiry(raw):
    if not raw:
        return None
    try:
        expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires


def _normalise_expiry(value):
    expires = _parse_expiry(value)
    return expires.astimezone(timezone.utc).isoformat() if expires else None


def _session_expired():
    expires = _parse_expiry(session.get("voter_expires_at"))
    if expires is None:
        return False
    try:
        with get_voter_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT clock_timestamp();")
                database_now = cur.fetchone()[0]
    except Exception:
        return False
    return expires <= database_now


def _timer_context():
    """Ballot countdown inputs: the absolute expiry plus the server's time at render (T336).

    server_now is display-only: the script uses it to measure how far the phone clock is from the
    server's, so a fast or slow phone neither loses time nor loops to login. Every decision about
    expiry stays on the database clock (_session_expired and the voter functions).
    """
    return {
        "session_expires_at": session.get("voter_expires_at"),
        "server_now": datetime.now(timezone.utc).isoformat(),
    }


def _invalid_session_response():
    expired = _session_expired()
    resp = redirect("/?reason=expired" if expired else "/", code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    if not expired:
        # When expired, /?reason=expired re-checks the expiry (T336) and clears it itself.
        _clear_voter_session_state()
    return resp


def _get_or_create_login_csrf():
    login_csrf_cookie = request.cookies.get(LOGIN_CSRF_COOKIE_NAME)
    set_cookie = False
    if not login_csrf_cookie:
        login_csrf_cookie = secrets.token_hex(16)
        set_cookie = True
    csrf_token = current_app.csrf_manager.generate_token(f"login_form_{login_csrf_cookie}")
    return csrf_token, login_csrf_cookie, set_cookie


def _read_public_election_info():
    """Return public_election_info() for the public pages, or None if it is unavailable.

    public_election_info is the only function safe to call with no session, and it already
    withholds each hash and count until its publication point (roster hash and counts from
    the roster-freeze commit, ballot_hash and published times from the open commit,
    roster_additions_hash from the close commit). The routes therefore never decide
    visibility themselves; they only present what the database has published.
    """
    try:
        with get_voter_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT public_election_info();")
                row = cur.fetchone()
    except Exception:
        # The app's error handler renders a generic page; never leak connection detail.
        return None
    return row[0] if row else None


def _voters_can_view_results() -> bool:
    """Return True if the election is closed and results_audience is 'voters'.

    voter_app has no direct SELECT on election; voter_login('', NULL, NULL) when
    closed returns 'invalid_credentials' if results_audience == 'voters' and
    'polls_closed' if results_audience == 'admin_only'.
    """
    try:
        with get_voter_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_login(%s, NULL, %s);", ("", None))
                row = cur.fetchone()
                if row and row[0].get("status") == "invalid_credentials":
                    return True
    except Exception:
        pass
    return False


def _render_closed_page(results_allowed: bool | None = None):
    """Polls-closed page: the result-release message and the published closing time T.

    Shows no tallies, no turnout and no counts (contracts/http-voter.md, GET /closed).
    """
    info = _read_public_election_info() or {}
    if results_allowed is None:
        if info.get("status") == "closed":
            results_allowed = _voters_can_view_results()
        else:
            results_allowed = False
    return make_response(
        render_template(
            "voter/closed.html",
            published_closes_at=info.get("published_closes_at"),
            results_allowed=results_allowed,
        ),
        200,
    )


def _render_not_open_page():
    """Polls-not-open page with the database-published scheduled opening."""
    info = _read_public_election_info() or {}
    return make_response(
        render_template(
            "voter/not_open.html",
            scheduled_opens_at=info.get("scheduled_opens_at"),
        ),
        200,
    )


def _apply_login_csrf_cookie(resp, cookie_val, needed):
    if needed:
        resp.set_cookie(
            LOGIN_CSRF_COOKIE_NAME,
            cookie_val,
            httponly=True,
            secure=True,
            samesite="Strict",
            path="/"
        )
    return resp


@voter_bp.route("/", methods=["GET"])
def login_page():
    if request.args.get("reason") == "expired":
        # T336: the phone's own clock must not end a live session. Only the existing server-side
        # expiry check (database clock) may clear the cookie and show the notice.
        if not _session_expired():
            return redirect("/", code=303)
        session["login_notice"] = "expired"
        _clear_voter_session_state()
        resp = redirect("/", code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    notice = session.pop("login_notice", None)
    raw_token = get_current_session_token()
    if raw_token:
        token_hash = hash_token(raw_token)
        try:
            with get_voter_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT voter_ballot(%s);", (token_hash,))
                    ballot_res = cur.fetchone()[0]
                    if ballot_res and ballot_res.get("status") == "ok":
                        return redirect("/ballot", code=303)

                    cur.execute("SELECT voter_confirmation(%s);", (token_hash,))
                    conf_res = cur.fetchone()[0]
                    if conf_res and conf_res.get("status") == "ok":
                        return redirect("/done", code=303)

                    cur.execute("SELECT voter_results(%s);", (token_hash,))
                    results_res = cur.fetchone()[0]
                    if results_res and results_res.get("status") == "ok":
                        return redirect("/results", code=303)
        except Exception:
            pass

    _clear_voter_session_state()

    # New login form: create cookie-bound CSRF token (T103)
    csrf_token, cookie_val, needed = _get_or_create_login_csrf()
    resp = make_response(render_template(
        "voter/login.html",
        csrf_token=csrf_token,
        notice_message=EXPIRED_NOTICE if notice == "expired" else None,
    ))
    return _apply_login_csrf_cookie(resp, cookie_val, needed)


@voter_bp.route("/login", methods=["POST"])
def login_submit():
    session.pop("login_notice", None)
    login_csrf_cookie = request.cookies.get(LOGIN_CSRF_COOKIE_NAME)
    csrf_token = request.form.get("csrf_token")
    if not login_csrf_cookie or not current_app.csrf_manager.validate_token(csrf_token, f"login_form_{login_csrf_cookie}"):
        csrf, cookie_val, needed = _get_or_create_login_csrf()
        resp = make_response(render_template(
            "voter/login.html",
            error_message=LOGIN_STALE_ERROR,
            csrf_token=csrf,
        ), 400)
        return _apply_login_csrf_cookie(resp, cookie_val, needed)

    raw_matric = request.form.get("matric_number", "")
    raw_session_token, session_hash = generate_session_token()

    with get_voter_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT voter_login(%s, NULL, %s);",
                (raw_matric, session_hash)
            )
            res = cur.fetchone()[0]
            conn.commit()

    status = res.get("status") if res else "invalid_credentials"

    if status == "ok":
        # The database decides the mode: a voting session while polls are open, a results
        # session after committed close when results_audience allows voters. Anything but
        # an explicit "results" is treated as a voting session, which can never see results.
        if res.get("mode") == "results":
            _clear_voter_session_state()
        else:
            expires_at = _normalise_expiry(res.get("session_expires_at"))
            if expires_at:
                session["voter_expires_at"] = expires_at
            else:
                _clear_voter_session_state()
        resp = redirect("/results" if res.get("mode") == "results" else "/ballot", code=303)
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            raw_session_token,
            httponly=True,
            secure=True,
            samesite="Lax",
            path="/"
        )
        resp.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/")
        return resp

    elif status == "invalid_credentials":
        csrf, cookie_val, needed = _get_or_create_login_csrf()
        resp = make_response(render_template("voter/login.html", error_message=LOGIN_GENERIC_ERROR, csrf_token=csrf), 200)
        return _apply_login_csrf_cookie(resp, cookie_val, needed)

    elif status == "already_voted":
        _clear_voter_session_state()
        resp = make_response(render_template("voter/already_voted.html"))
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        resp.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/")
        return resp, 200

    elif status == "polls_not_open":
        _clear_voter_session_state()
        resp = _render_not_open_page()
        resp.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/")
        return resp

    elif status == "polls_closed":
        _clear_voter_session_state()
        resp = _render_closed_page()
        resp.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/")
        return resp

    else:
        csrf, cookie_val, needed = _get_or_create_login_csrf()
        resp = make_response(render_template("voter/login.html", error_message=LOGIN_GENERIC_ERROR, csrf_token=csrf), 200)
        return _apply_login_csrf_cookie(resp, cookie_val, needed)


@voter_bp.route("/logout", methods=["POST"])
def logout_submit():
    raw_token = get_current_session_token()
    if raw_token:
        token_hash = hash_token(raw_token)
        csrf_token = request.form.get("csrf_token")
        if not current_app.csrf_manager.validate_token(csrf_token, token_hash.hex()):
            return render_template("base.html", page_error=STALE_FORM_ERROR, start_again_link=True), 400

        try:
            with get_voter_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT voter_logout(%s);", (token_hash,))
                conn.commit()
        except Exception:
            pass

    _clear_voter_session_state()
    resp = redirect("/", code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@voter_bp.route("/already-voted", methods=["GET"])
def already_voted_page():
    resp = make_response(render_template("voter/already_voted.html"), 200)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


def _with_vetted_images(positions):
    """Copy positions, adding choice["image"] = {url, width, height} for vetted pictures only.

    A picture is shown only when its file passes the same-origin, WebP, size, filename and
    digest checks; otherwise the candidate is shown without a picture. Never a remote URL.
    """
    vetted = []
    for position in positions or []:
        choices = []
        for choice in position.get("choices", []):
            choice = dict(choice)
            check = candidate_images.validate_image_cached(
                choice.get("image_path"), choice.get("image_sha256"),
                current_app.static_folder,
            )
            if check.ok and check.path:
                choice["image"] = {
                    "url": url_for("static", filename=check.path),
                    "width": check.width,
                    "height": check.height,
                }
            choices.append(choice)
        # A position with exactly one candidate is unopposed (derived, never stored). The ballot
        # shows it pre-selected and locked; nothing is added or synthesized server-side.
        vetted.append({**position, "choices": choices, "unopposed": len(choices) == 1})
    return vetted


def _mark_outcomes(positions):
    """Add choice["outcome"] to each contested position from the counts the page already holds.

    "winner": exactly one candidate has the highest count. "tied": two or more share a highest
    count above zero (each of them is marked, nobody is "winner"). No mark: a position with fewer
    than two candidates (unopposed), and a position where every candidate is on zero votes. No
    other data is read or added; certification changes no number, so it changes nothing here.
    """
    marked = []
    for position in positions or []:
        choices = [dict(choice) for choice in position.get("choices", [])]

        def votes(choice):
            value = choice.get("votes")
            return value if isinstance(value, int) and not isinstance(value, bool) else 0

        if len(choices) >= 2:
            top = max(votes(choice) for choice in choices)
            leaders = [choice for choice in choices if votes(choice) == top]
            if top > 0:
                for choice in leaders:
                    choice["outcome"] = "winner" if len(leaders) == 1 else "tied"
        marked.append({**position, "choices": choices})
    return marked


def _screen_context(positions, submitted=None):
    """Template context for the grouped ballot screens (T241): the screens and where to start."""
    screens = ballot_screens.build_screens(positions)
    chosen = ballot_screens.valid_selections(positions, submitted or {})
    return {
        "screens": screens,
        "start_screen": ballot_screens.first_incomplete_screen(screens, chosen) if submitted else 1,
    }


@voter_bp.route("/ballot", methods=["GET"])
def ballot_page():
    raw_token = get_current_session_token()
    if not raw_token:
        return redirect("/", code=303)

    token_hash = hash_token(raw_token)
    with get_voter_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (token_hash,))
            res = cur.fetchone()[0]

    refusal = _ballot_refusal(res)
    if refusal is not None:
        return refusal

    csrf_token = current_app.csrf_manager.generate_token(token_hash.hex())
    positions = _with_vetted_images(res.get("positions", []))
    return render_template(
        "voter/ballot.html",
        election_title=res.get("election_title", "Student Election"),
        positions=positions,
        **_screen_context(positions),
        voter_name=res.get("voter_name"),
        csrf_token=csrf_token,
        **_timer_context(),
    )


def _ballot_refusal(res):
    """Response for a voter_ballot result that has no ballot to show, else None."""
    status = res.get("status") if res else "invalid_session"

    if status == "invalid_session":
        return _invalid_session_response()

    if status == "polls_not_open":
        return _render_not_open_page()

    if status == "polls_closed":
        return _render_closed_page()

    return None


@voter_bp.route("/review", methods=["POST"])
def review_submit():
    """Server-rendered review step for voters without JavaScript (T171).

    The submitted choices are echoed back into a review page and nothing is stored or
    logged; the only write is the later POST /vote through cast_vote.
    """
    raw_token = get_current_session_token()
    if not raw_token:
        return redirect("/", code=303)

    token_hash = hash_token(raw_token)
    if not current_app.csrf_manager.validate_token(request.form.get("csrf_token"), token_hash.hex()):
        return render_template("base.html", page_error=STALE_FORM_ERROR, start_again_link=True), 400

    submitted_choices = {
        key[len("choice_"):]: val
        for key, val in request.form.items() if key.startswith("choice_")
    }

    with get_voter_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (token_hash,))
            res = cur.fetchone()[0]

    refusal = _ballot_refusal(res)
    if refusal is not None:
        return refusal

    positions = _with_vetted_images(res.get("positions", []))
    csrf = current_app.csrf_manager.generate_token(token_hash.hex())

    screen_of = {
        str(p.get("id")): number
        for number, screen in enumerate(ballot_screens.build_screens(positions), start=1)
        for p in screen
    }
    # Review rows follow the voter's screen order, then display order within a screen.
    positions = [p for screen in ballot_screens.build_screens(positions) for p in screen]
    rows = []
    problem_titles = []
    for pos in positions:
        chosen = next(
            (c for c in pos.get("choices", [])
             if str(c.get("id")) == submitted_choices.get(str(pos.get("id")))),
            None,
        )
        if chosen is None:
            problem_titles.append(pos.get("title", "Unknown Position"))
        else:
            rows.append({"position_id": pos.get("id"), "title": pos.get("title"), "choice": chosen, "unopposed": pos["unopposed"],
                         "screen": screen_of.get(str(pos.get("id")), 1)})

    if request.form.get("edit") or problem_titles:
        error_msg = None
        if problem_titles and not request.form.get("edit"):
            error_msg = ("Choose a candidate for every position. Missing: "
                         + ", ".join(problem_titles))
        return render_template(
            "voter/ballot.html",
            election_title=res.get("election_title", "Student Election"),
            positions=positions,
            **_screen_context(positions, submitted_choices),
            submitted_choices=submitted_choices,
            error_message=error_msg,
            voter_name=res.get("voter_name"),
            csrf_token=csrf,
            **_timer_context(),
        ), 200

    return render_template(
        "voter/review.html",
        election_title=res.get("election_title", "Student Election"),
        rows=rows,
        voter_name=res.get("voter_name"),
        csrf_token=csrf,
    ), 200


@voter_bp.route("/results", methods=["GET"])
def results_page():
    """Count-only closed results for a matric-authenticated results session (FR-026).

    Everything is decided by voter_results: valid results-mode session, committed close and
    results_audience = 'voters'. The page shows candidate counts and vetted same-origin
    pictures only: no registered, voted or turnout figure, percentage, name or ballot row.
    """
    raw_token = get_current_session_token()
    if not raw_token:
        return redirect("/", code=303)

    token_hash = hash_token(raw_token)
    with get_voter_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_results(%s);", (token_hash,))
            res = cur.fetchone()[0]

    status = res.get("status") if res else "invalid_session"

    if status == "ok":
        csrf_token = current_app.csrf_manager.generate_token(token_hash.hex())
        return render_template(
            "voter/results.html",
            positions=_mark_outcomes(_with_vetted_images(res.get("positions", []))),
            csrf_token=csrf_token,
        ), 200

    if status == "audience_refused":
        return _render_closed_page()

    if status in ("invalid_session", "not_closed"):
        resp = redirect("/", code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    return render_template("base.html", page_error="Something went wrong. Contact the commission."), 500


@voter_bp.route("/vote", methods=["POST"])
def vote_submit():
    raw_token = get_current_session_token()
    if not raw_token:
        return redirect("/", code=303)

    token_hash = hash_token(raw_token)
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, token_hash.hex()):
        return render_template("base.html", page_error=STALE_FORM_ERROR, start_again_link=True), 400

    # Parse submitted choices: fields starting with choice_<pos_id>
    ballot_entries = []
    submitted_choices = {}
    for key, val in request.form.items():
        if key.startswith("choice_"):
            pos_id = key[len("choice_"):]
            ballot_entries.append({"position_id": pos_id, "choice_id": val})
            submitted_choices[pos_id] = val

    ballot_json = json.dumps(ballot_entries)

    with get_voter_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (token_hash, ballot_json))
            status = cur.fetchone()[0]
            conn.commit()

    if status == "ok":
        _clear_voter_session_state()
        return redirect("/done", code=303)

    elif status == "invalid_session":
        return _invalid_session_response()

    elif status == "already_voted":
        _clear_voter_session_state()
        resp = make_response(render_template("voter/already_voted.html"), 200)
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    elif status == "polls_closed":
        _clear_voter_session_state()
        return _render_closed_page()

    elif status == "invalid_ballot":
        # Re-fetch ballot positions to re-render form and derive canonical missing/invalid position titles (T104)
        with get_voter_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_ballot(%s);", (token_hash,))
                b_res = cur.fetchone()[0]

        positions = b_res.get("positions", []) if b_res else []
        problem_titles = []
        for pos in positions:
            pos_id = str(pos.get("id"))
            selected_choice_id = submitted_choices.get(pos_id)
            if not selected_choice_id:
                problem_titles.append(pos.get("title", "Unknown Position"))
            else:
                valid_choice_ids = {str(c.get("id")) for c in pos.get("choices", [])}
                if selected_choice_id not in valid_choice_ids:
                    problem_titles.append(pos.get("title", "Unknown Position"))

        if problem_titles:
            error_msg = f"Check your choices for: {', '.join(problem_titles)}. Each position needs one candidate."
        else:
            error_msg = "Check your choices. Each position needs one candidate."

        csrf = current_app.csrf_manager.generate_token(token_hash.hex())
        vetted = _with_vetted_images(positions)
        return render_template(
            "voter/ballot.html",
            election_title=b_res.get("election_title", "Student Election"),
            positions=vetted,
            **_screen_context(vetted, submitted_choices),
            submitted_choices=submitted_choices,
            error_message=error_msg,
            voter_name=b_res.get("voter_name"),
            csrf_token=csrf,
            **_timer_context(),
        ), 200

    else:
        return render_template("base.html", page_error="Something went wrong. Contact the commission."), 500


@voter_bp.route("/done", methods=["GET"])
def done_page():
    raw_token = get_current_session_token()
    if not raw_token:
        return redirect("/", code=303)

    token_hash = hash_token(raw_token)
    with get_voter_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_confirmation(%s);", (token_hash,))
            res = cur.fetchone()[0]

    if not res or res.get("status") != "ok":
        return redirect("/", code=303)

    return render_template(
        "voter/done.html",
        voter_name=res.get("voter_name"),
        csrf_token=current_app.csrf_manager.generate_token(token_hash.hex()),
    )


@voter_bp.route("/closed", methods=["GET"])
def closed_page():
    return _render_closed_page()


@voter_bp.route("/verify", methods=["GET"])
def verify_page():
    info = _read_public_election_info()
    if not info or info.get("status") == "no_election":
        # Nothing has been published because there is no election row to publish.
        # The template renders its own "not available yet" state; base.html has no
        # error block of its own.
        return render_template("voter/verify.html", election=None), 503

    return render_template("voter/verify.html", election=info), 200


@voter_bp.route("/not-open", methods=["GET"])
def not_open_page():
    return _render_not_open_page()


@voter_bp.route("/healthz", methods=["GET"])
def healthz():
    """Health check for the deploy script and systemd (T064).

    Runs only SELECT 1 through the voter pool: no election table, no function, no version or
    connection detail. Any failure, including an exhausted or uninitialized pool, is caught and
    answered with a fixed 503 body so no exception text or statement is raised or logged.
    """
    try:
        with get_voter_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                row = cur.fetchone()
        healthy = row is not None and row[0] == 1
    except Exception:
        healthy = False
    body, status = ("ok", 200) if healthy else ("unavailable", 503)
    return Response(body, status=status, mimetype="text/plain")
