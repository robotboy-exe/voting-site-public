"""T300: results certification no longer drops the page when the authenticator code has lapsed.

Same cause as T286 and T295: `results_certify` answered `step_up_required` with
`redirect("/admin/step-up?next=/admin/reconciliation")`, a plain GET, so the ticked confirmation was lost and the
admin had to start again. The refused certification now shows the same page, asks for the code beside the button
and gives that box focus; a code typed beside the button certifies in one press. The confirmation box and the
irreversibility are unchanged: the server still requires the box, and after a refusal it is shown unticked.
"""
import re

import psycopg
import pyotp

from tests.test_admin_routes import (  # noqa: F401
    ADMIN_URL, OWNER_URL, TEST_PASSWORD_HASH, TEST_TOTP_SECRET, _close_now, _results_csrf, _seed_open_with_two_ballots, _snapshot_counts, app, client,
    login_admin,
)


def certify_rows():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        return conn.execute("SELECT count(*) FROM admin_action WHERE action = 'certify_results'").fetchone()[0]


def closed_election(client, app):
    raw, token_hash = login_admin(client, app, step_up=False)      # a fresh login: no fresh-code period
    _seed_open_with_two_ballots()
    _close_now()
    return token_hash


def form_of(page):
    return page.split('action="/admin/results/certify"')[1].split("</form>")[0]


def test_certify_with_a_lapsed_code_answers_on_the_same_page_and_asks_for_the_code(client, app):  # noqa: F811
    th = closed_election(client, app)
    res = client.post("/admin/results/certify", data={"csrf_token": _results_csrf(app, th), "confirm_certify": "yes"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200                                   # not a redirect to the fresh-code page
    assert "Enter your authenticator code to certify the results." in page
    form = form_of(page)
    assert 'name="totp"' in form and "autofocus" in form            # the box beside the button has focus
    box = re.search(r'<input type="checkbox" name="confirm_certify"[^>]*>', form).group(0)
    assert "checked" not in box and "required" in box                # confirmed again, with the code
    assert "Certify Results" in form and "Results Check After Closing" in page    # the same page and checks
    assert _snapshot_counts() == (0, 0) and certify_rows() == 0


def test_certify_with_the_code_beside_the_button_certifies_in_one_press_in_a_throwaway_database(app):  # noqa: F811
    """Permanent snapshots cannot be removed, so the successful path runs against a scratch copy (as T227 does)."""
    from app import create_app
    from app.config import Config
    from app.db import close_db_pools
    from test_voter_results_snapshot import SCRATCH, SUPERUSER, _close, _open_with_two_ballots as seed, _url

    close_db_pools()
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {SCRATCH} TEMPLATE voting_dev")
    try:
        with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session, choice, position, voter;
                    DELETE FROM election;
                """)
                cur.execute(open("db/seed/test_election.sql").read())
                cur.execute("UPDATE election SET admin_idle_minutes = 15, step_up_minutes = 5;")
        seed(SCRATCH)
        _close(SCRATCH)
        scratch_app = create_app(Config(
            secret_key=b"test-secret-key-at-least-32-bytes-long!", database_url_voter=_url("voter_app", SCRATCH),
            database_url_admin=_url("admin_app", SCRATCH), election_timezone="Africa/Lagos",
            admin_password_hash=TEST_PASSWORD_HASH, admin_totp_secret=TEST_TOTP_SECRET))
        client = scratch_app.test_client()
        _, th = login_admin(client, scratch_app, step_up=False)       # a fresh login: no fresh-code period

        def counts():
            with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
                return conn.execute(
                    "SELECT (SELECT count(*) FROM tally_snapshot), (SELECT count(*) FROM reconciliation_snapshot),"
                    " (SELECT count(*) FROM admin_action WHERE action = 'certify_results');").fetchone()

        # Lapsed code, nothing typed: refused on the same page, nothing written.
        refused = client.post("/admin/results/certify", data={"csrf_token": _results_csrf(scratch_app, th), "confirm_certify": "yes"})
        assert refused.status_code == 200 and "Enter your authenticator code to certify the results." in refused.get_data(as_text=True)
        assert counts() == (0, 0, 0)
        # Press again with the code typed beside the button: certified, once.
        code = pyotp.TOTP(TEST_TOTP_SECRET).now()
        res = client.post("/admin/results/certify", data={"csrf_token": _results_csrf(scratch_app, th), "confirm_certify": "yes", "totp": code})
        page = res.get_data(as_text=True)
        assert res.status_code == 200 and "Results certified." in page and "Enter your authenticator code" not in page
        assert counts() == (1, 1, 1)
    finally:
        close_db_pools()
        with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")


def test_certify_with_a_wrong_code_says_so_and_writes_nothing(client, app):  # noqa: F811
    th = closed_election(client, app)
    res = client.post("/admin/results/certify", data={"csrf_token": _results_csrf(app, th), "confirm_certify": "yes", "totp": "000000"})
    page = res.get_data(as_text=True)
    assert res.status_code == 200 and "That code did not work." in page
    assert 'name="totp"' in form_of(page) and "autofocus" in form_of(page)
    assert _snapshot_counts() == (0, 0) and certify_rows() == 0


def test_certify_still_needs_the_confirmation_box_even_with_a_valid_code(client, app):  # noqa: F811
    th = closed_election(client, app)
    code = pyotp.TOTP(TEST_TOTP_SECRET).now()
    res = client.post("/admin/results/certify", data={"csrf_token": _results_csrf(app, th), "totp": code})
    assert res.status_code == 400 and "Tick the box to certify the results." in res.get_data(as_text=True)
    assert _snapshot_counts() == (0, 0) and certify_rows() == 0


def test_the_certify_form_has_a_code_box_that_is_not_focused_until_a_code_is_needed(client, app):  # noqa: F811
    closed_election(client, app)
    form = form_of(client.get("/admin/reconciliation").get_data(as_text=True))
    assert 'name="totp"' in form and "Authenticator code" in form and "autofocus" not in form
    assert 'name="confirm_certify" value="yes" required>' in form    # the confirmation box is exactly as before
