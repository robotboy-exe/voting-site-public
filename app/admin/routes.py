"""Admin console routes and authentication handling for Online Student Election.

Implements:
- Admin session management with dedicated commit boundaries for admin_touch and admin_step_up
- GET /admin/login, POST /admin/login
- POST /admin/logout
- GET /admin/step-up, POST /admin/step-up
- GET /admin/ and GET /admin/results: admin live (open) and final (closed) candidate results
- GET /admin/reconciliation, GET /admin/reconciliation/addendum, POST /admin/results/certify
"""

import csv
import io
import json
import os
import re
import uuid
from functools import wraps
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
import zoneinfo
import subprocess
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    make_response,
    current_app,
    Response,
    jsonify,
)
from werkzeug.security import check_password_hash
from app import ballot_form, ballot_screens, candidate_images, candidate_upload
from app.db import get_admin_connection
from app.voter.routes import _with_vetted_images
from app.security import (
    generate_session_token,
    hash_token,
    verify_totp,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

ADMIN_COOKIE_NAME = "a_session"
ADMIN_LOGIN_ERROR = "The password or code is wrong."

# T275: plain wording for the status codes the admin database functions return. Display only: the
# routes still branch on the codes themselves, and nothing stored or compared uses this text.
STATUS_TEXT = {
    "invalid_image": "the picture details are not valid",
    "invalid_ballot": "the ballot is not valid (every position needs a title and at least one candidate)",
    "invalid_settings": "one number is too small or too big",
    "already_frozen": "it is already frozen",
    "ballot_frozen": "the ballot is already frozen",
    "roster_frozen": "the roster is already frozen",
    "roster_not_frozen": "freeze the roster first",
    "not_draft": "the election has already opened",
    "invalid_schedule": "the opening time or length of voting is not valid",
    "election_closed": "the election has already closed",
    "already_closed": "the election has already closed",
    "not_open": "the election is not open",
    "not_open_yet": "it is not yet the scheduled opening time",
    "too_early": "it is too early for this",
    "too_late": "the closing time has already passed",
    "invalid_new_closes_at": "the new closing time must be later than the current one",
    "reason_required": "give a reason",
    "empty_roster": "the roster is empty",
    "invalid_matric": "the matric number is not valid",
    "invalid_name": "the name is not valid (1 to 200 characters, no hidden characters)",
    "invalid_authorization_reference": "the approval reference is empty or not valid",
    "duplicate_matric": "that matric number is already on the roster",
    "invalid_rows": "some rows in the file are not valid",
    "conflicts": "some matric numbers are repeated",
    "invalid_state": "you cannot do this at this stage",
    "invalid_roster_hash": "the roster no longer matches its fingerprint",
    "invalid_ballot_hash": "the ballot no longer matches its fingerprint",
    "ballot_hash_mismatch": "the ballot changed after it was frozen and no longer matches its fingerprint",
    "not_closed": "the election has not closed yet",
    "already_certified": "the results were already certified",
    "no_election": "no election is set up",
    "invalid_session": "you are signed out; sign in again",
    "step_up_required": "type the code from your app",
    "picture_in_use": "a candidate on the saved ballot still uses this picture",
    "official_window_mismatch": "the voting length does not match what was set",
    "invalid_official_window": "the voting length is not valid",
}


def _plain_status(status) -> str:
    """Plain sentence for a database status code; an unknown code is named so the operator can trace it."""
    return STATUS_TEXT.get(status, f"the server said no (code {status!s})")


SETTING_LABELS = {
    "session_minutes": "Time Per Voter",
    "max_wrong_attempts": "Max wrong attempts",
    "cooldown_minutes": "Cooldown",
    "helpdesk_code_minutes": "Help desk code lifetime",
    "admin_idle_minutes": "Sign Out When Idle",
    "step_up_minutes": "Code Counts For",
    "dispute_window_days": "Dispute Period",
}


def get_current_admin_token() -> str:
    """Retrieve raw admin session token from cookie."""
    return request.cookies.get(ADMIN_COOKIE_NAME, "")


def is_safe_admin_path(target: str) -> bool:
    """Validate that target redirect URL is strictly an internal admin path."""
    if not target:
        return False
    parsed = urlparse(target)
    if parsed.netloc or parsed.scheme:
        return False
    return parsed.path.startswith("/admin")


def admin_touch_session(session_hash: bytes) -> str:
    """Execute admin_touch in its own transaction and commit immediately."""
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_touch(%s);", (session_hash,))
            res = cur.fetchone()[0]
        conn.commit()
    if not res or not isinstance(res, dict):
        return "invalid_session"
    return res.get("status", "invalid_session")


def admin_step_up_session(session_hash: bytes) -> str:
    """Execute admin_step_up in its own transaction and commit immediately."""
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_step_up(%s);", (session_hash,))
            res = cur.fetchone()[0]
        conn.commit()
    return res if isinstance(res, str) else "invalid_session"


def _signed_out_reply(api: bool):
    """Where a request goes when there is no valid admin session: JSON for script calls, else the login page."""
    if api:
        resp = jsonify({"ok": False, "signed_out": True,
                        "message": "You were signed out. Sign in again. What you typed stays on this page until you leave it."})
        resp.status_code = 401
    else:
        resp = redirect("/admin/login", code=303)
    resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
    return resp


def require_admin(csrf_context=None, *, api=False, on_csrf_fail=None):
    """Decorator ensuring a valid, touched admin session exists before running the view.

    If csrf_context is provided (or callable returning context), CSRF is validated
    BEFORE admin_touch is called, adhering to contracts/http-admin.md.
    admin_touch commits in its own transaction before the view function executes.

    T286: `api=True` answers script calls in JSON instead of redirecting to the login page.
    `on_csrf_fail(token_hash, info)` lets a page answer an EXPIRED token with the page itself (so typed
    edits are not lost). T296: only a token whose signature and context are valid and whose age alone
    failed gets that answer, and then the session is read with the read-only `admin_status` (never
    `admin_touch`, which writes); `info` is that answer. A missing, forged or wrong-context token gets
    the plain 400 with no database write and no new token (contracts/http-admin.md). The handler must
    not act on the submission.
    """
    def decorator(view_func):
        @wraps(view_func)
        def wrapped_view(*args, **kwargs):
            raw_token = get_current_admin_token()
            if not raw_token:
                return _signed_out_reply(api)

            token_hash = hash_token(raw_token)

            token_expired = False
            # If this is a POST request and csrf_context is configured, validate CSRF first
            if request.method == "POST" and csrf_context is not None:
                if callable(csrf_context):
                    ctx = csrf_context(token_hash)
                else:
                    ctx = csrf_context.format(token_hash=token_hash.hex())

                verdict = current_app.csrf_manager.check_token(request.form.get("csrf_token"), ctx)
                if verdict != "ok":
                    if verdict == "invalid" or on_csrf_fail is None:
                        # No database write, no new token.
                        return render_template(
                            "base.html",
                            page_error="This page is out of date. Reload it and try again.",
                        ), 400
                    token_expired = True

            if token_expired:
                # Renew the page: the token was genuine for this page and only too old. Read-only session check.
                try:
                    info = get_admin_status_dict(token_hash)
                except Exception:
                    info = {}
                if info.get("status") != "ok":
                    return _signed_out_reply(api)
                return on_csrf_fail(token_hash, info)

            try:
                status = admin_touch_session(token_hash)
            except Exception:
                status = "invalid_session"

            if status != "ok":
                return _signed_out_reply(api)

            return view_func(*args, token_hash=token_hash, **kwargs)

        return wrapped_view

    if callable(csrf_context):
        # Used as plain @require_admin without parentheses
        func = csrf_context
        csrf_context = None
        return decorator(func)

    return decorator


@admin_bp.route("/login", methods=["GET"])
def login_page():
    raw_token = get_current_admin_token()
    if raw_token:
        token_hash = hash_token(raw_token)
        try:
            status = admin_touch_session(token_hash)
            if status == "ok":
                return redirect("/admin/", code=303)
        except Exception:
            pass

    csrf_token = current_app.csrf_manager.generate_token("admin_login_form")
    resp = make_response(render_template("admin/login.html", csrf_token=csrf_token))
    return resp


@admin_bp.route("/login", methods=["POST"])
def login_submit():
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, "admin_login_form"):
        csrf = current_app.csrf_manager.generate_token("admin_login_form")
        return render_template(
            "admin/login.html",
            error_message="This page is out of date. Reload it and try again.",
            csrf_token=csrf,
        ), 400

    cfg = current_app.config["VOTING_CONFIG"]
    password = request.form.get("password", "")
    totp_code = request.form.get("totp", "")

    if not cfg.admin_password_hash or not cfg.admin_totp_secret:
        # Misconfigured admin credentials - return generic failure
        csrf = current_app.csrf_manager.generate_token("admin_login_form")
        return render_template("admin/login.html", error_message=ADMIN_LOGIN_ERROR, csrf_token=csrf), 200

    # T340: the cheap authenticator check goes first; the scrypt password hash runs only when the code
    # matches. Both failures take the same branch below, so the page says the same thing either way.
    totp_ok = verify_totp(cfg.admin_totp_secret, totp_code, valid_window=1)
    pwd_ok = totp_ok and check_password_hash(cfg.admin_password_hash, password)

    if not (pwd_ok and totp_ok):
        csrf = current_app.csrf_manager.generate_token("admin_login_form")
        return render_template("admin/login.html", error_message=ADMIN_LOGIN_ERROR, csrf_token=csrf), 200

    raw_token, token_hash = generate_session_token()
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()

    if not res or res.get("status") != "ok":
        csrf = current_app.csrf_manager.generate_token("admin_login_form")
        return render_template("admin/login.html", error_message=ADMIN_LOGIN_ERROR, csrf_token=csrf), 200

    resp = redirect("/admin/", code=303)
    resp.set_cookie(
        ADMIN_COOKIE_NAME,
        raw_token,
        httponly=True,
        secure=True,
        samesite="Strict",
        path="/admin",
    )
    return resp


@admin_bp.route("/logout", methods=["POST"])
@require_admin("admin_session_{token_hash}")
def logout_submit(token_hash: bytes):
    csrf_token = request.form.get("csrf_token")
    ctx = f"admin_session_{token_hash.hex()}"
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    try:
        with get_admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_end_session(%s);", (token_hash,))
            conn.commit()
    except Exception:
        pass

    resp = redirect("/admin/login", code=303)
    resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
    return resp


@admin_bp.route("/step-up", methods=["GET"])
@require_admin
def step_up_page(token_hash: bytes):
    next_url = request.args.get("next", "/admin/")
    if not is_safe_admin_path(next_url):
        next_url = "/admin/"

    ctx = f"admin_step_up_{token_hash.hex()}"
    csrf_token = current_app.csrf_manager.generate_token(ctx)
    return render_template(
        "admin/step_up.html",
        csrf_token=csrf_token,
        next_url=next_url,
    )


@admin_bp.route("/step-up", methods=["POST"])
@require_admin("admin_step_up_{token_hash}")
def step_up_submit(token_hash: bytes):
    ctx = f"admin_step_up_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    next_url = request.form.get("next", "/admin/")
    if not is_safe_admin_path(next_url):
        next_url = "/admin/"

    cfg = current_app.config["VOTING_CONFIG"]
    totp_code = request.form.get("totp", "")

    if not cfg.admin_totp_secret or not verify_totp(cfg.admin_totp_secret, totp_code, valid_window=1):
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/step_up.html",
            csrf_token=csrf,
            next_url=next_url,
            error_message="That code did not work. Try the current code.",
        ), 200

    # Record step-up in dedicated committed transaction
    res = admin_step_up_session(token_hash)
    if res != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    return redirect(next_url, code=303)


# ------------------------------------------------------------------------------
# Roster and Ballot Management Routes (T038 + T116)
# ------------------------------------------------------------------------------

def get_admin_status_dict(token_hash: bytes) -> dict:
    """Fetch current election overview from admin_status function."""
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_status(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()
    return res if isinstance(res, dict) else {}


@admin_bp.route("/roster/template.csv", methods=["GET"])
@require_admin
def roster_template_csv(token_hash: bytes):
    """Download template CSV for bulk roster import."""
    csv_content = "matric_number,name\nRUN/2026/0001,Synthetic Voter\n"
    resp = Response(csv_content, mimetype="text/csv")
    resp.headers["Content-Disposition"] = 'attachment; filename="roster_template.csv"'
    return resp


@admin_bp.route("/roster", methods=["GET"])
@require_admin
def roster_page(token_hash: bytes):
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    ctx = f"admin_roster_{token_hash.hex()}"
    csrf_token = current_app.csrf_manager.generate_token(ctx)
    return render_template(
        "admin/roster.html",
        election=info,
        csrf_token=csrf_token,
    )


@admin_bp.route("/roster", methods=["POST"])
@require_admin("admin_roster_{token_hash}")
def roster_import(token_hash: bytes):
    ctx = f"admin_roster_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    if info.get("roster_frozen"):
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="The roster is already frozen, so you cannot import a file.",
        ), 200

    uploaded_file = request.files.get("roster_file")
    if not uploaded_file or uploaded_file.filename == "":
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="Choose a CSV file to upload.",
        ), 200

    # Max 2 MB limit check
    raw_content = uploaded_file.read(2 * 1024 * 1024 + 1)
    if len(raw_content) > 2 * 1024 * 1024:
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="The file is too large. The limit is 2 MB.",
        ), 200

    try:
        text_stream = io.StringIO(raw_content.decode("utf-8-sig"))
        reader = csv.DictReader(text_stream)
        # T239: exactly the ordered header matric_number,name; no email or other column.
        if reader.fieldnames != ["matric_number", "name"]:
            csrf = current_app.csrf_manager.generate_token(ctx)
            return render_template(
                "admin/roster.html",
                election=info,
                csrf_token=csrf,
                error_message="The first line of the file must be exactly 'matric_number,name'. Save the file as CSV UTF-8.",
            ), 200

        rows = []
        for row in reader:
            m = (row.get("matric_number") or "").strip()
            n = (row.get("name") or "").strip()
            # A row with more fields than the header lands under the None key.
            if not m or not n or None in row:
                csrf = current_app.csrf_manager.generate_token(ctx)
                return render_template(
                    "admin/roster.html",
                    election=info,
                    csrf_token=csrf,
                    error_message="Some rows are wrong. Each needs just a matric number and a name.",
                ), 200
            rows.append({"matric_number": m, "name": n})
    except Exception:
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="We could not read the file. Save it as CSV UTF-8 and try again.",
        ), 200

    if not rows:
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="The file has no voters in it.",
        ), 200

    # A page cannot keep a chosen file, so a refusal for the code says to choose it again.
    file_again = " This page cannot keep your file. Choose it again, then type the code."

    def ask(message):
        return _render_roster(token_hash, code_form="import", code_message=message)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem + file_again)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_import_roster(%s, %s::jsonb);", (token_hash, json.dumps(rows)))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("import the roster") + file_again)

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        msg = f"Imported {res.get('imported', 0)} voters. The roster now has {res.get('voter_count', 0)}."
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200

    elif status == "conflicts":
        conflicts = res.get("conflicts", [])
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            conflicts=conflicts,
        ), 200

    else:
        err = f"Import failed: {_plain_status(status)}."
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=err,
        ), 200


@admin_bp.route("/roster/freeze", methods=["POST"])
@require_admin("admin_roster_{token_hash}")
def roster_freeze(token_hash: bytes):
    ctx = f"admin_roster_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    # Explicit confirmation check (T116)
    if request.form.get("confirm_freeze") != "yes":
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="Tick the box to freeze the roster.",
        ), 400

    def ask(message):
        return _render_roster(token_hash, code_form="freeze", code_message=message)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("freeze the roster"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        msg = (f"Roster frozen. It has {res.get('initial_voter_count')} voters. "
               f"Fingerprint (roster hash): {res.get('roster_hash')}.")
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200
    else:
        err = f"Not frozen: {_plain_status(status)}."
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=err,
        ), 200


@admin_bp.route("/roster/add-voter", methods=["POST"])
@require_admin("admin_roster_{token_hash}")
def roster_add_voter(token_hash: bytes):
    ctx = f"admin_roster_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    matric = request.form.get("matric_number", "").strip()
    name = request.form.get("name", "").strip()
    auth_ref = request.form.get("authorization_reference", "").strip()

    # Explicit confirmation check (T116)
    if request.form.get("confirm_add") != "yes":
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="Tick the box to add the voter.",
        ), 400

    if not matric or not name or not auth_ref:
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/roster.html",
            election=info,
            csrf_token=csrf,
            error_message="Matric number, name and approval reference are all required.",
        ), 200

    typed = {"matric_number": matric, "name": name, "authorization_reference": auth_ref}

    def ask(message):
        return _render_roster(token_hash, code_form="add", code_message=message, typed=typed)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT admin_add_voter(%s, %s, %s, %s);",
                (token_hash, matric, name, auth_ref)
            )
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("add the voter"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        msg = f"Added {res.get('matric_number')}. The roster now has {res.get('voter_count')} voters."
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200
    elif status == "duplicate_matric":
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=f"{matric} is already on the roster.",
        ), 200
    else:
        return render_template(
            "admin/roster.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=f"The voter was not added: {_plain_status(status)}.",
        ), 200


def _image_checks_by_choice(positions) -> dict:
    return {
        c.get("id"): candidate_images.validate_image_cached(
            c.get("image_path"), c.get("image_sha256"), _static_root())
        for p in positions
        for c in p.get("choices", [])
        if c.get("image_path") is not None or c.get("image_sha256") is not None
    }


def _static_root() -> str:
    return current_app.static_folder


def _ballot_export(positions):
    """Editable ballot JSON for the textarea; image metadata round-trips (explicit null when absent)."""
    return [
        {
            "title": p.get("title"),
            "display_order": p.get("display_order"),
            # T241: the optional presentation group round-trips; the key is absent when unassigned.
            **({"group": p["group"]} if p.get("group") is not None else {}),
            "choices": [
                {
                    "label": c.get("label"),
                    "display_order": c.get("display_order"),
                    "image_path": c.get("image_path"),
                    "image_sha256": c.get("image_sha256"),
                }
                for c in p.get("choices", [])
            ],
        }
        for p in positions
    ]


def _image_problem_message(problems) -> str:
    """Operator-facing text naming the first few invalid image references."""
    shown = "; ".join(
        f"{title} / {label}: {candidate_images.plain_reason(reason)}" for title, label, reason in problems[:5]
    )
    more = f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""
    limit_kb = candidate_images.MAX_IMAGE_BYTES // 1024
    oversize = "".join(
        f" {label or 'A candidate'}'s picture is over the {limit_kb} KB limit. Choose a smaller picture."
        for _title, label, reason in problems[:5] if reason == "too_large"
    )
    return f"Picture check failed: {shown}{more}.{oversize}"


def _stored_ballot_image_problems(token_hash: bytes):
    """Check the files behind the stored draft/frozen ballot's image references."""
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token_hash,))
            ballot_res = cur.fetchone()[0]
        conn.commit()
    if not isinstance(ballot_res, dict) or ballot_res.get("status") != "ok":
        return []
    return candidate_images.ballot_image_problems(ballot_res.get("positions", []), _static_root())


def _editor_positions(rows):
    """Rows for the form editor: title, whether it joins the screen above, its screen number, and per
    candidate the label, picture reference and its check.

    Accepts the editor's own rows (`joined` set), or positions in the ballot shape (`group` set), whose
    adjacent equal groups show as joined.
    """
    rows = [row for row in (rows or []) if isinstance(row, dict)]
    if rows and not any("joined" in row for row in rows):
        joins = ballot_screens.joins_from_positions(rows)
    else:
        joins = [bool(row.get("joined")) and index > 0 for index, row in enumerate(rows)]
    screens = ballot_screens.screen_numbers(joins)
    out = []
    for row, joined, screen in zip(rows, joins, screens):
        choices = []
        for c in row.get("choices") or []:
            if not isinstance(c, dict):
                continue
            path, digest = c.get("image_path"), c.get("image_sha256")
            check = candidate_images.validate_image_cached(path, digest, _static_root()) if path or digest else None
            choices.append({"label": c.get("label") or "", "image_path": path, "image_sha256": digest, "check": check})
        out.append({"title": row.get("title") or "", "joined": joined, "screen": screen, "choices": choices})
    return out


def _load_stored_ballot(token_hash: bytes):
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token_hash,))
            ballot_res = cur.fetchone()[0]
        conn.commit()
    if isinstance(ballot_res, dict) and ballot_res.get("status") == "ok":
        return ballot_res.get("positions", [])
    return []


def _picture_usage(positions) -> dict:
    """Picture digest -> ["Position: Candidate", ...] for the saved ballot (T288)."""
    usage = {}
    for position in positions or []:
        for choice in position.get("choices") or []:
            digest = choice.get("image_sha256")
            if digest:
                usage.setdefault(digest, []).append(f"{position.get('title')}: {choice.get('label')}")
    return usage


def _screen_notice(positions) -> str:
    """Plain notice when the saved ballot shares a voter screen between positions that are not adjacent (T287)."""
    bad = ballot_screens.nonadjacent_groups(positions)
    if not bad:
        return ""
    parts = []
    for group in bad:
        titles = [p.get("title") for p in positions if p.get("group") == group]
        parts.append(" and ".join(f"{t}" for t in titles) if len(titles) <= 3 else f"{titles[0]} and {len(titles) - 1} more")
    return (
        "In the saved ballot, " + "; ".join(parts) + " are set to share a screen but are not next to each other. "
        "Nothing has been moved. For now the Screens list shows each on its own screen. "
        "Pressing Save Ballot would save them that way. "
        "To keep them together, put them side by side with the arrows, then use the link between them."
    )


def _render_ballot(token_hash: bytes, info, *, error_message=None, success_message=None, raw_json=None,
                   editor_rows=None, code_needed=False, freeze_code_message=None, status=200):
    """The Ballot Management page. The stored ballot is shown; editor_rows/raw_json carry unsaved typing back."""
    ctx = f"admin_ballot_{token_hash.hex()}"
    positions = _load_stored_ballot(token_hash)
    if raw_json is None:
        raw_json = json.dumps(_ballot_export(positions), indent=2) if positions else ""
    if editor_rows is None:
        editor_rows = _editor_positions(positions)
    return render_template(
        "admin/ballot.html",
        election=info,
        positions=positions,
        current_ballot_json=raw_json,
        editor_positions=editor_rows,
        csrf_token=current_app.csrf_manager.generate_token(ctx),
        image_checks=_image_checks_by_choice(positions),
        screens=ballot_screens.build_screens(positions),
        preloaded_images=candidate_images.list_preloaded(_static_root()),
        picture_usage=_picture_usage(positions),
        screen_notice=_screen_notice(positions),
        code_needed=code_needed,
        freeze_code_message=freeze_code_message,
        success_message=success_message,
        error_message=error_message,
    ), status


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


@admin_bp.route("/ballot", methods=["GET"])
@require_admin
def ballot_page(token_hash: bytes):
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp
    saved = None
    if request.args.get("saved") == "1":
        # Shown after a successful save: what is stored now, read back from the database.
        stored = _load_stored_ballot(token_hash)
        if stored:
            saved = "Ballot saved. It now has {}, {} and {}.".format(
                _plural(len(stored), "position"),
                _plural(sum(len(p.get("choices") or []) for p in stored), "candidate"),
                _plural(len(ballot_screens.build_screens(stored)), "voter screen"))
    return _render_ballot(token_hash, info, success_message=saved)


def _inline_code(token_hash: bytes):
    """Use an authenticator code typed beside a button (T286).

    Returns (state, message): "none" when no code was typed, "ok" when it was accepted and a fresh-code
    period was recorded, "bad" when it was not accepted, "signed_out" when the session had ended. The code
    is checked exactly as on the fresh-code page; the database still decides whether the period is fresh.
    """
    code = (request.form.get("totp") or "").strip()
    if not code:
        return "none", ""
    cfg = current_app.config["VOTING_CONFIG"]
    if not cfg.admin_totp_secret or not verify_totp(cfg.admin_totp_secret, code, valid_window=1):
        return "bad", "That code did not work. Type the 6-digit code your app shows now."
    if admin_step_up_session(token_hash) != "ok":
        return "signed_out", ""
    return "ok", ""


def _code_problem(token_hash: bytes):
    """T295: use the authenticator code typed beside an action's button, before the action runs.

    Returns None to go on (no code typed, or a good one that started a fresh-code period), "signed_out" when the
    session had ended, or the plain message to show with the page when the code was not accepted. The database
    still decides whether the fresh-code period is valid: a request without a typed code that the database
    refuses with step_up_required is answered by the page itself (see the *_again helpers), never by a redirect
    that would drop what was typed.
    """
    state, message = _inline_code(token_hash)
    if state == "signed_out":
        return "signed_out"
    return message if state == "bad" else None


def _asks_for_code(what: str) -> str:
    return f"Enter your authenticator code to {what}."


def _render_election(token_hash: bytes, *, error_message=None, success_message=None, code_form=None,
                     code_message=None, typed=None, status=200):
    """The Election Lifecycle page again, with what was typed and, when a code is needed, the box that takes focus."""
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        return _signed_out_reply(False)
    csrf = current_app.csrf_manager.generate_token(f"admin_election_{token_hash.hex()}")
    return render_template(
        "admin/election.html", election=info, csrf_token=csrf, error_message=error_message,
        success_message=success_message, code_form=code_form, code_message=code_message, typed=typed or {},
    ), status


def _render_roster(token_hash: bytes, *, error_message=None, success_message=None, code_form=None,
                   code_message=None, typed=None, status=200):
    """The Roster page again, with what was typed (a chosen file cannot be kept by a page) and the code box."""
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        return _signed_out_reply(False)
    csrf = current_app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    return render_template(
        "admin/roster.html", election=info, csrf_token=csrf, error_message=error_message,
        success_message=success_message, code_form=code_form, code_message=code_message, typed=typed or {},
    ), status


def _ballot_csrf_expired(token_hash: bytes, info: dict):
    """An expired page token on Save: show the page again with the typed edits and a fresh token (T296: `info`
    is the read-only admin_status answer the decorator already got)."""
    raw_json, editor_rows = None, None
    if "ballot_json" in request.form:
        raw_json = request.form.get("ballot_json", "")
    else:
        editor_rows = _editor_positions(ballot_form.form_to_editor(request.form))
    return _render_ballot(
        token_hash, info, raw_json=raw_json, editor_rows=editor_rows, status=400,
        error_message="This page was open too long, so nothing was saved. Your changes are still here. Press Save again.")


@admin_bp.route("/ballot", methods=["POST"])
@require_admin("admin_ballot_{token_hash}", on_csrf_fail=_ballot_csrf_expired)
def ballot_upsert(token_hash: bytes):
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    if info.get("ballot_frozen"):
        return _render_ballot(token_hash, info, error_message="The ballot is frozen and can no longer be changed.")

    is_text = "ballot_json" in request.form
    raw_json = request.form.get("ballot_json", "").strip() if is_text else None
    typed_rows = None if is_text else _editor_positions(ballot_form.form_to_editor(request.form))

    def again(message, *, code_needed=False, raw=None):
        # Every refusal shows the page again with what was typed and says plainly what happened.
        return _render_ballot(token_hash, info, raw_json=raw if raw is not None else raw_json,
                              editor_rows=typed_rows, error_message=message, code_needed=code_needed)

    # A code typed beside Save Ballot is used first, so a lapsed code never costs the typed edits.
    state, code_message = _inline_code(token_hash)
    if state == "signed_out":
        return _signed_out_reply(False)
    if state == "bad":
        return again(f"The ballot was not saved. {code_message}", code_needed=True)

    if is_text:
        # Advanced box: the ballot text exactly as before.
        try:
            ballot_data = json.loads(raw_json)
            if not isinstance(ballot_data, list):
                raise ValueError("The ballot must be a list of positions.")
        except Exception as e:
            return again(f"We could not read the ballot text ({e}).")
    else:
        # Form editor: build the same list of positions, then take the same path.
        ballot_data, problem = ballot_form.form_to_ballot(request.form)
        if problem:
            return again(f"The ballot was not saved. {problem}")
        raw_json = json.dumps(ballot_data, indent=2)

    # The database checks the metadata's shape; the app checks the files (T216).
    image_problems = candidate_images.ballot_image_problems(ballot_data, _static_root())
    if image_problems:
        return again(f"Not saved: {_image_problem_message(image_problems)}")

    try:
        with get_admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (token_hash, json.dumps(ballot_data)))
                res = cur.fetchone()[0]
            conn.commit()
    except Exception:
        return again("The ballot was not saved because the server had a problem. Your changes are still here. Try again.")

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return again("The ballot was not saved. Enter your authenticator code to save.", code_needed=True)
    if status == "invalid_session":
        return _signed_out_reply(False)

    if status == "ok":
        return redirect("/admin/ballot?saved=1#ballot-preview", code=303)
    return again(f"Not saved: {_plain_status(status)}.")


def _picture_reply(ok: bool, message: str, code: int, **extra):
    body = {"ok": ok, "message": message}
    body.update(extra)
    resp = jsonify(body)
    resp.status_code = code
    return resp


def _picture_csrf_expired(token_hash: bytes, info: dict):
    """An expired page token on a picture call: say so in JSON and hand over a fresh token (T286)."""
    fresh = current_app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    return _picture_reply(False, "This page was open too long. It has been renewed. Try again.", 400,
                          csrf_expired=True, csrf_token=fresh)


@admin_bp.before_request
def _limit_picture_upload_size():
    # Only this route takes a file; everything else keeps the default (small) form limits.
    if request.path == "/admin/ballot/picture":
        request.max_content_length = candidate_upload.MAX_UPLOAD_BYTES + 64 * 1024


def _picture_code_gate(token_hash: bytes):
    """Shared code step for picture calls. Returns a JSON reply to send, or None to carry on."""
    state, message = _inline_code(token_hash)
    if state == "signed_out":
        return _signed_out_reply(True)
    if state == "bad":
        return _picture_reply(False, message, 403, code_needed=True)
    return None


@admin_bp.route("/ballot/picture", methods=["POST"])
@require_admin("admin_ballot_{token_hash}", api=True, on_csrf_fail=_picture_csrf_expired)
def ballot_picture(token_hash: bytes):
    """Upload one candidate picture. Stores the vetted WebP and returns its reference; saves nothing else."""
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        return _signed_out_reply(True)
    if info.get("ballot_frozen"):
        return _picture_reply(False, "The ballot is frozen and can no longer be changed.", 409)

    refused = _picture_code_gate(token_hash)
    if refused is not None:
        return refused

    upload = request.files.get("picture")
    data = upload.read(candidate_upload.MAX_UPLOAD_BYTES + 1) if upload else b""
    processed = candidate_upload.process_upload(data)
    if not processed.ok:
        return _picture_reply(False, processed.message, 429 if processed.reason == "busy" else 400)

    # Store first, then audit: a failed store leaves no audit row for a picture that does not exist.
    # If the audit step refuses or fails, remove the file only if this request created it.
    try:
        path, created = candidate_upload.store(processed, _static_root())
    except (OSError, RuntimeError, ValueError):
        return _picture_reply(False, "The picture could not be saved on the server.", 500)

    def _undo():
        if created:
            (Path(_static_root()) / path).unlink(missing_ok=True)

    try:
        with get_admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_record_picture_upload(%s, %s, %s);",
                            (token_hash, processed.sha256, len(processed.data)))
                res = cur.fetchone()[0]
            conn.commit()
    except Exception:
        _undo()
        return _picture_reply(False, "The picture could not be recorded. Try again.", 500)
    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        _undo()
        return _picture_reply(False, "Enter your authenticator code to add this picture.", 403,
                              code_needed=True, step_up_url="/admin/step-up?next=/admin/ballot")
    if status == "invalid_session":
        _undo()
        return _signed_out_reply(True)
    if status != "ok":
        _undo()
        return _picture_reply(False, f"The picture was not added: {_plain_status(status)}.", 409)

    check = candidate_images.validate_image(path, processed.sha256, _static_root())
    if not check.ok:
        _undo()
        return _picture_reply(False, "The saved picture did not pass the check.", 500)
    return _picture_reply(True, "Picture added. Save the ballot to keep it.", 200,
                          image_path=path, image_sha256=processed.sha256,
                          width=check.width, height=check.height, size=check.size)


@admin_bp.route("/ballot/picture/delete", methods=["POST"])
@require_admin("admin_ballot_{token_hash}", api=True, on_csrf_fail=_picture_csrf_expired)
def ballot_picture_delete(token_hash: bytes):
    """Delete one picture file that no saved candidate uses (T288). Draft only, fresh code, audited."""
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        return _signed_out_reply(True)
    if info.get("ballot_frozen") or info.get("election_status") != "draft":
        return _picture_reply(False, "The ballot is frozen and can no longer be changed.", 409)

    digest = (request.form.get("sha256") or "").strip()
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        return _picture_reply(False, "That picture was not recognised.", 400)
    target = Path(_static_root()) / candidate_images.IMAGE_DIRECTORY / f"{digest}.webp"
    if target.is_symlink() or not target.is_file():
        return _picture_reply(False, "That picture is no longer on the server.", 404)

    refused = _picture_code_gate(token_hash)
    if refused is not None:
        return refused

    users = _picture_usage(_load_stored_ballot(token_hash)).get(digest)
    if users:
        return _picture_reply(False, "This picture is used by " + ", ".join(users[:3]) +
                              ". Take it off that candidate and save the ballot first.", 409, in_use=True)

    try:
        with get_admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_record_picture_delete(%s, %s);", (token_hash, digest))
                res = cur.fetchone()[0]
            conn.commit()
    except Exception:
        return _picture_reply(False, "The picture could not be deleted. Try again.", 500)
    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return _picture_reply(False, "Enter your authenticator code to delete this picture.", 403, code_needed=True)
    if status == "invalid_session":
        return _signed_out_reply(True)
    if status == "picture_in_use":
        return _picture_reply(False, "A candidate on the saved ballot still uses this picture. "
                              "Take it off that candidate and save the ballot first.", 409, in_use=True)
    if status != "ok":
        return _picture_reply(False, f"The picture was not deleted: {_plain_status(status)}.", 409)

    # The deletion is recorded; now remove the file.
    try:
        target.unlink()
    except OSError:
        return _picture_reply(False, "The deletion was recorded, but the file is still on the server. "
                              "Tell the operator.", 500)
    return _picture_reply(True, "Picture deleted.", 200, sha256=digest)


@admin_bp.route("/ballot/freeze", methods=["POST"])
@require_admin("admin_ballot_{token_hash}")
def ballot_freeze(token_hash: bytes):
    # Explicit confirmation check (T116)
    if request.form.get("confirm_freeze") != "yes":
        info = get_admin_status_dict(token_hash)
        return _render_ballot(token_hash, info, error_message="Tick the box to freeze the ballot.", status=400)

    # Every referenced picture must still match its digest before the ballot hash is fixed (T216).
    image_problems = _stored_ballot_image_problems(token_hash)
    if image_problems:
        info = get_admin_status_dict(token_hash)
        return _render_ballot(token_hash, info,
                              error_message=f"Not frozen: {_image_problem_message(image_problems)}")

    def ask(message):
        return _render_ballot(token_hash, get_admin_status_dict(token_hash), freeze_code_message=message)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("freeze the ballot"))

    if status == "ok":
        return redirect("/admin/ballot", code=303)

    # Surface rejection status in the ballot template (T192)
    info = get_admin_status_dict(token_hash)
    return _render_ballot(token_hash, info, error_message=f"Not frozen: {_plain_status(status)}.")


# ------------------------------------------------------------------------------
# Election Lifecycle Routes (T039 + T116)
# ------------------------------------------------------------------------------

def parse_local_iso_timestamp(ts_str: str, tz_name: str) -> datetime:
    """Parse string formatted as YYYY-MM-DD HH:MM:SS or ISO into timezone-aware datetime."""
    s = ts_str.strip()
    tz = zoneinfo.ZoneInfo(tz_name)
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        # Fallback to standard space-separated format
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


@admin_bp.app_template_filter("election_local_time")
def election_local_time(value) -> str:
    """Render a database timestamp (ISO string or datetime) in the election timezone for forms and tables."""
    if not value:
        return ""
    cfg = current_app.config["VOTING_CONFIG"]
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt.astimezone(zoneinfo.ZoneInfo(cfg.election_timezone)).strftime("%Y-%m-%d %H:%M:%S")


@admin_bp.app_template_filter("picture_reason")
def picture_reason(code) -> str:
    """Plain phrase for a raw picture-check reason code (app.candidate_images.PLAIN_REASON)."""
    return candidate_images.plain_reason(code)


@admin_bp.app_template_filter("readable_time")
def readable_time(value, with_year=True, with_seconds=False) -> str:
    """T273: display-only time for admin pages, e.g. "Mon 9 Nov 2026, 11:08" in the election timezone.

    with_year=False and with_seconds=True give the audit-log form "Mon 9 Nov, 11:08:09". A value that
    cannot be parsed is shown unchanged; nothing stored or compared uses this text."""
    if not value:
        return ""
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if dt.tzinfo is not None:
            cfg = current_app.config["VOTING_CONFIG"]
            dt = dt.astimezone(zoneinfo.ZoneInfo(cfg.election_timezone))
    except (TypeError, ValueError):
        return str(value)
    text = f"{dt:%a} {dt.day} {dt:%b}"
    if with_year:
        text += f" {dt.year}"
    text += f", {dt:%H:%M}"
    if with_seconds:
        text += f":{dt:%S}"
    return text


@admin_bp.route("/election", methods=["GET"])
@require_admin
def election_page(token_hash: bytes):
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    ctx = f"admin_election_{token_hash.hex()}"
    csrf_token = current_app.csrf_manager.generate_token(ctx)
    return render_template(
        "admin/election.html",
        election=info,
        csrf_token=csrf_token,
    )


@admin_bp.route("/election/schedule", methods=["POST"])
@require_admin("admin_election_{token_hash}")
def election_schedule(token_hash: bytes):
    ctx = f"admin_election_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    raw_opens_at = request.form.get("scheduled_opens_at", "").strip()
    raw_window = request.form.get("window_minutes", "").strip()

    try:
        window_minutes = int(raw_window)
        cfg = current_app.config["VOTING_CONFIG"]
        opens_at_dt = parse_local_iso_timestamp(raw_opens_at, cfg.election_timezone)
    except Exception as e:
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/election.html",
            election=info,
            csrf_token=csrf,
            error_message=("The schedule was not saved. Pick an opening date and time, and type the "
                           "voting length in whole minutes."),
        ), 200

    typed = {"scheduled_opens_at": raw_opens_at, "window_minutes": raw_window}

    def ask(message):
        return _render_election(token_hash, code_form="schedule", code_message=message, typed=typed)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT admin_set_schedule(%s, %s, %s);",
                (token_hash, opens_at_dt, window_minutes)
            )
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("save the schedule"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        # Read back from the database: what is stored now, not what was typed.
        msg = (f"Schedule saved. You can open the election from "
               f"{readable_time(updated_info.get('scheduled_opens_at'))}. "
               f"Voting will last {updated_info.get('window_minutes')} minutes "
               "from the moment you open it. The closing time is set then.")
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200
    else:
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=f"The schedule was not saved: {_plain_status(status)}.",
        ), 200


@admin_bp.route("/election/open", methods=["POST"])
@require_admin("admin_election_{token_hash}")
def election_open(token_hash: bytes):
    ctx = f"admin_election_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    # Explicit confirmation check (T116)
    if request.form.get("confirm_open") != "yes":
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/election.html",
            election=info,
            csrf_token=csrf,
            error_message="Tick the box to open the election.",
        ), 400

    # Opening freezes or re-verifies the ballot hash, which binds each picture digest (T216).
    image_problems = _stored_ballot_image_problems(token_hash)
    if image_problems:
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/election.html",
            election=info,
            csrf_token=csrf,
            error_message=f"Not opened: {_image_problem_message(image_problems)}",
        ), 200

    def ask(message):
        return _render_election(token_hash, code_form="open", code_message=message)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("open the election"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        msg = (f"Election opened {readable_time(res.get('opens_at'))}. "
               f"Voting lasts {res.get('window_minutes')} minutes, until "
               f"{readable_time(res.get('closes_at'))}.")
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200
    else:
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=f"Not opened: {_plain_status(status)}.",
        ), 200


@admin_bp.route("/election/extend", methods=["POST"])
@require_admin("admin_election_{token_hash}")
def election_extend(token_hash: bytes):
    ctx = f"admin_election_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    raw_new_closes = request.form.get("new_closes_at", "").strip()
    reason = request.form.get("reason", "").strip()

    if not reason:
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/election.html",
            election=info,
            csrf_token=csrf,
            error_message="Give a reason to extend the closing time.",
        ), 200

    try:
        cfg = current_app.config["VOTING_CONFIG"]
        new_closes_dt = parse_local_iso_timestamp(raw_new_closes, cfg.election_timezone)
    except Exception as e:
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/election.html",
            election=info,
            csrf_token=csrf,
            error_message="We could not read that time. Type it like 2026-11-09 18:00:00.",
        ), 200

    typed = {"new_closes_at": raw_new_closes, "extend_reason": reason}

    def ask(message):
        return _render_election(token_hash, code_form="extend", code_message=message, typed=typed)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT admin_extend_election(%s, %s, %s);",
                (token_hash, new_closes_dt, reason)
            )
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("extend the closing time"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        msg = (f"Extended. Closing time is now {readable_time(res.get('closes_at'))}. "
               f"Voting lasts {res.get('window_minutes')} minutes.")
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200
    else:
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=f"The closing time was not extended: {_plain_status(status)}.",
        ), 200


@admin_bp.route("/election/close", methods=["POST"])
@require_admin("admin_election_{token_hash}")
def election_close(token_hash: bytes):
    ctx = f"admin_election_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    reason = request.form.get("reason", "").strip()
    if not reason:
        info = get_admin_status_dict(token_hash)
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/election.html",
            election=info,
            csrf_token=csrf,
            error_message="Give a reason for closing the election.",
        ), 200

    typed = {"close_reason": reason}

    def ask(message):
        return _render_election(token_hash, code_form="close", code_message=message, typed=typed)

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_close_election(%s, %s);", (token_hash, reason))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("close the election"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        msg = (f"Election closed at {readable_time(res.get('closed_at'))}. Late additions fingerprint "
               f"(roster additions hash): {res.get('roster_additions_hash')}.")
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            success_message=msg,
        ), 200
    else:
        return render_template(
            "admin/election.html",
            election=updated_info,
            csrf_token=csrf,
            error_message=f"The election was not closed: {_plain_status(status)}.",
        ), 200


# ------------------------------------------------------------------------------
# Dashboard and Action Log Routes (T037)
# ------------------------------------------------------------------------------

def _admin_results_view(token_hash: bytes, info: dict, turnout: dict) -> dict:
    """Candidate results for the admin consoles (T226).

    While the election is open the counts come from admin_live_tally, which needs a valid admin
    session and writes nothing; only after close are they read with get_tally. In draft there are
    no results. Every admin session calls the same functions over the same committed state, so
    both chairman consoles show identical figures. Registered, voted and turnout come from
    admin_turnout; the tally contributes count-only candidate totals and vetted same-origin
    pictures, never a voter identity or a ballot row.
    """
    status = info.get("election_status")
    view = {
        "phase": "none",
        "message": "",
        "positions": [],
        "registered": turnout.get("registered", 0),
        "voted": turnout.get("voted", 0),
        "turnout_percent": turnout.get("turnout_percent", 0.0),
    }
    if status == "open":
        sql, params, view["phase"] = "SELECT admin_live_tally(%s);", (token_hash,), "live"
    elif status == "closed":
        sql, params, view["phase"] = "SELECT get_tally();", (), "final"
    else:
        view["message"] = "No results yet: the election has not opened."
        return view

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or None)
            res = cur.fetchone()[0]
        conn.commit()

    if not isinstance(res, dict) or res.get("status") != "ok":
        view["phase"] = "none"
        view["message"] = "Results are not available right now."
        return view

    view["positions"] = _with_vetted_images(res.get("positions", []))
    return view


def _admin_turnout_dict(token_hash: bytes, info: dict) -> dict:
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_turnout(%s);", (token_hash,))
            turnout_res = cur.fetchone()[0]
        conn.commit()

    if not isinstance(turnout_res, dict) or turnout_res.get("status") != "ok":
        turnout_res = {
            "registered": info.get("registered", 0),
            "voted": info.get("voted", 0),
            "turnout_percent": info.get("turnout_percent", 0.0),
            "server_time": info.get("server_time", ""),
        }
    return turnout_res


@admin_bp.route("/", methods=["GET"])
@require_admin
def dashboard_page(token_hash: bytes):
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    turnout_res = _admin_turnout_dict(token_hash, info)
    results = _admin_results_view(token_hash, info, turnout_res)

    ctx = f"admin_session_{token_hash.hex()}"
    csrf_token = current_app.csrf_manager.generate_token(ctx)
    return render_template(
        "admin/dashboard.html",
        election=info,
        turnout=turnout_res,
        results=results,
        csrf_token=csrf_token,
    )


@admin_bp.route("/results", methods=["GET"])
@require_admin
def results_page(token_hash: bytes):
    """Live (open) or final (closed) candidate counts with admin turnout; refreshes every 45 s."""
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    turnout_res = _admin_turnout_dict(token_hash, info)
    results = _admin_results_view(token_hash, info, turnout_res)
    return render_template(
        "admin/results.html",
        election=info,
        turnout=turnout_res,
        results=results,
    )


# ------------------------------------------------------------------------------
# Reconciliation, temporary addendum and certification (T227)
# ------------------------------------------------------------------------------

# Ordered (key, label) pairs for the close checks; the labels are shown to the chairman.
RECONCILIATION_CHECKS = (
    ("ballot_rows_per_position_equal_voted", "Every position has exactly one vote for each voter who voted"),
    ("no_duplicate_ballot_rows", "No position has more votes than voters who voted"),
    ("no_invalid_choice", "No vote names an unknown candidate"),
    ("voted_not_exceeding_registered", "No more people voted than are registered"),
    ("published_closes_at_equals_close", "The published closing time matches the closing time used"),
    ("published_window_equals_close", "The published voting length matches the length used"),
    ("derived_grace_equals_session_window", "The extra time after closing equals the time per voter"),
    ("closed_at_or_after_t_plus_session", "It closed no sooner than closing time plus the time per voter"),
    ("additions_count_matches_actions", "The number of late additions matches the recorded additions"),
    ("additions_hash_matches_recomputed", "The late additions fingerprint matches when recalculated"),
)


def _reconciliation_view(token_hash: bytes):
    """Return (info, recon_or_None, message) for the closed reconciliation pages."""
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        return info, None, None
    if info.get("election_status") != "closed":
        return info, None, "The results check is available only after the election has closed."
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            recon = cur.fetchone()[0]
        conn.commit()
    if not isinstance(recon, dict) or recon.get("status") != "ok":
        return info, None, "The check is unavailable right now."
    return info, recon, None


def _render_reconciliation(token_hash: bytes, info, recon, message, **extra):
    ctx = f"admin_results_{token_hash.hex()}"
    checks = []
    if recon:
        checks = [(label, recon.get(key) is True) for key, label in RECONCILIATION_CHECKS]
    return render_template(
        "admin/reconciliation.html",
        election=info,
        recon=recon,
        checks=checks,
        message=message,
        csrf_token=current_app.csrf_manager.generate_token(ctx),
        **extra,
    )


@admin_bp.route("/reconciliation", methods=["GET"])
@require_admin
def reconciliation_page(token_hash: bytes):
    """Redacted close reconciliation for the chairman: counts, hashes and assertions only."""
    info, recon, message = _reconciliation_view(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp
    return _render_reconciliation(token_hash, info, recon, message)


@admin_bp.route("/reconciliation/addendum", methods=["GET"])
@require_admin
def reconciliation_addendum_page(token_hash: bytes):
    """Temporary identifying close-review addendum (post-freeze additions); admin session only."""
    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation_addendum(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "invalid_session":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    additions = []
    message = None
    if status == "ok":
        additions = (res.get("payload") or {}).get("additions") or []
    elif status == "not_closed":
        message = "The late additions list exists only after the election has closed."
    elif status == "no_addendum":
        message = "There is no late additions list. It is made when the election closes and deleted when the dispute period ends."
    else:
        message = "The late additions list is not available right now."

    return render_template(
        "admin/reconciliation_addendum.html",
        additions=additions,
        payload_hash=res.get("payload_hash") if isinstance(res, dict) else None,
        message=message,
    )


@admin_bp.route("/results/certify", methods=["POST"])
@require_admin("admin_results_{token_hash}")
def results_certify(token_hash: bytes):
    """Stepped-up certification: stores the permanent redacted snapshots and the attestation."""
    ctx = f"admin_results_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    info, recon, message = _reconciliation_view(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    if request.form.get("confirm_certify") != "yes":
        return _render_reconciliation(
            token_hash, info, recon, message,
            error_message="Tick the box to certify the results.",
        ), 400

    def ask(text):
        # T300: the same page again, with the code box beside Certify Results holding focus.
        return _render_reconciliation(token_hash, info, recon, message, code_message=text), 200

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token_hash,))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("certify the results"))
    if status == "invalid_session":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    if status == "ok":
        return _render_reconciliation(
            token_hash, info, recon, message,
            success_message="Results certified. A permanent copy of the tally and checks is saved, with no names.",
            certified=res,
        ), 200
    texts = {
        "not_closed": "Results can be certified only after the election has closed.",
        "already_certified": "Already certified. The saved copy has not changed.",
    }
    return _render_reconciliation(
        token_hash, info, recon, message,
        error_message=texts.get(status, f"Certification failed: {_plain_status(status)}."),
    ), 200


@admin_bp.route("/actions", methods=["GET"])
@require_admin
def actions_page(token_hash: bytes):
    raw_limit = request.args.get("limit", "50")
    try:
        limit = int(raw_limit)
    except Exception:
        limit = 50

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_list_actions(%s, %s);", (token_hash, limit))
            res = cur.fetchone()[0]
        conn.commit()

    if not isinstance(res, dict) or res.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    actions = res.get("actions", [])
    return render_template(
        "admin/actions.html",
        actions=actions,
        limit=limit,
    )


# ------------------------------------------------------------------------------
# Election Settings Routes (T077)
# ------------------------------------------------------------------------------

@admin_bp.route("/settings", methods=["GET"])
@require_admin
def settings_page(token_hash: bytes):
    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_settings(%s);", (token_hash,))
            settings_res = cur.fetchone()[0]
        conn.commit()

    if settings_res.get("status") == "ok":
        current_settings = settings_res
        info.update({
            "window_minutes": settings_res.get("window_minutes"),
            "session_minutes": settings_res.get("session_minutes"),
            "grace_minutes": settings_res.get("grace_minutes"),
        })
    else:
        current_settings = {}

    ctx = f"admin_settings_{token_hash.hex()}"
    csrf_token = current_app.csrf_manager.generate_token(ctx)
    return render_template(
        "admin/settings.html",
        election=info,
        current_settings=current_settings,
        csrf_token=csrf_token,
    )


@admin_bp.route("/settings", methods=["POST"])
@require_admin("admin_settings_{token_hash}")
def settings_submit(token_hash: bytes):
    ctx = f"admin_settings_{token_hash.hex()}"
    csrf_token = request.form.get("csrf_token")
    if not current_app.csrf_manager.validate_token(csrf_token, ctx):
        return render_template("base.html", page_error="This page is out of date. Reload it and try again."), 400

    info = get_admin_status_dict(token_hash)
    if info.get("status") != "ok":
        resp = redirect("/admin/login", code=303)
        resp.delete_cookie(ADMIN_COOKIE_NAME, path="/admin")
        return resp

    if info.get("election_status") != "draft":
        csrf = current_app.csrf_manager.generate_token(ctx)
        return render_template(
            "admin/settings.html",
            election=info,
            current_settings={},
            csrf_token=csrf,
            error_message="Settings can only be changed before the election opens.",
        ), 200

    # Grace is derived (always exactly the session window) and the send cap is not a setting:
    # a crafted field is refused instead of being silently ignored.
    crafted_messages = {
        "grace_minutes": "The extra time after closing is always the time per voter. You cannot set it.",
        "daily_send_cap": "That is not an election setting.",
    }
    for crafted_key, crafted_message in crafted_messages.items():
        if request.form.get(crafted_key, "").strip():
            csrf = current_app.csrf_manager.generate_token(ctx)
            return render_template(
                "admin/settings.html",
                election=info,
                current_settings={},
                csrf_token=csrf,
                error_message=crafted_message,
            ), 200

    payload = {}
    setting_keys = [
        "session_minutes",
        "max_wrong_attempts",
        "cooldown_minutes",
        "helpdesk_code_minutes",
        "admin_idle_minutes",
        "step_up_minutes",
        "dispute_window_days",
    ]

    for key in setting_keys:
        val_str = request.form.get(key, "").strip()
        if val_str:
            try:
                payload[key] = int(val_str)
            except Exception:
                csrf = current_app.csrf_manager.generate_token(ctx)
                return render_template(
                    "admin/settings.html",
                    election=info,
                    current_settings={},
                    csrf_token=csrf,
                    error_message=f"'{SETTING_LABELS.get(key, key)}' must be a whole number.",
                ), 200

    # Post-close results remain configurable; turnout_audience is dormant.
    results_aud = request.form.get("results_audience", "").strip()
    if results_aud:
        payload["results_audience"] = results_aud

    def ask(message):
        # The form is shown again holding every value that was typed (the overview above keeps the stored ones).
        return render_template(
            "admin/settings.html", election=info, current_settings=payload,
            csrf_token=current_app.csrf_manager.generate_token(ctx), code_message=message,
        ), 200

    problem = _code_problem(token_hash)
    if problem == "signed_out":
        return _signed_out_reply(False)
    if problem:
        return ask(problem)

    with get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token_hash, json.dumps(payload)))
            res = cur.fetchone()[0]
        conn.commit()

    status = res.get("status") if isinstance(res, dict) else "error"
    if status == "step_up_required":
        return ask(_asks_for_code("save the settings"))

    updated_info = get_admin_status_dict(token_hash)
    csrf = current_app.csrf_manager.generate_token(ctx)

    if status == "ok":
        return render_template(
            "admin/settings.html",
            election=updated_info,
            current_settings=res.get("settings", payload),
            csrf_token=csrf,
            success_message=("Settings saved. "
                             f"Time per voter is now {(res.get('settings') or {}).get('session_minutes', updated_info.get('session_minutes'))} minutes."),
        ), 200
    else:
        return render_template(
            "admin/settings.html",
            election=updated_info,
            current_settings=payload,
            csrf_token=csrf,
            error_message=f"Not saved: {_plain_status(status)}.",
        ), 200

