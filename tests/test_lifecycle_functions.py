import json
import math
import os
from datetime import datetime, timedelta

import psycopg
import pytest

from tests.helpers import force_open_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
CLOSE_URL = "postgresql://close_role@localhost:5432/voting_dev?host=/tmp"


def reset_election():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session,
                         choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def start_admin(step_up=True):
    token = os.urandom(32)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            if step_up:
                cur.execute("SELECT admin_step_up(%s);", (token,))
                assert cur.fetchone()[0] == "ok"
    return token


def freeze_all(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"


def set_scheduled_past(window_minutes=None):
    """Owner-side fixture: make the manual opening gate due."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            if window_minutes is None:
                cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")
            else:
                cur.execute(
                    "UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '30 minutes', "
                    "window_minutes = %s;",
                    (window_minutes,),
                )


def open_election(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            result = cur.fetchone()[0]
            assert result["status"] == "ok", result
            return result


def test_set_schedule_requires_step_up_draft_and_valid_values():
    reset_election()
    token = start_admin(step_up=False)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT scheduled_opens_at + interval '1 hour' FROM election;")
            future = cur.fetchone()[0]

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_schedule(%s, %s, %s);", (token, future, 480))
            assert cur.fetchone()[0]["status"] == "step_up_required"

            cur.execute("SELECT admin_step_up(%s);", (token,))
            assert cur.fetchone()[0] == "ok"

            cur.execute("SELECT admin_set_schedule(%s, %s, %s);", (token, future, 480))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert result["window_minutes"] == 480
            assert "scheduled_closes_at" not in result
            assert "automatic_close_at" not in result

            cur.execute("SELECT admin_set_schedule(%s, %s, %s);", (token, future, 0))
            assert cur.fetchone()[0]["status"] == "invalid_schedule"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT scheduled_opens_at, window_minutes FROM election;")
            scheduled, window = cur.fetchone()
            assert scheduled == future
            assert window == 480
            cur.execute("""
                SELECT details FROM admin_action WHERE action = 'schedule' ORDER BY created_at DESC LIMIT 1;
            """)
            details = cur.fetchone()[0]
            assert details["new"]["window_minutes"] == 480
            assert details["old"]["window_minutes"] == 480


def test_open_refuses_before_scheduled_time_then_publishes_t_and_window():
    reset_election()
    token = start_admin()
    freeze_all(token)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT scheduled_opens_at, window_minutes FROM election;")
            future, window = cur.fetchone()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_schedule(%s, %s, %s);", (token, future, window))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_open_yet"

    set_scheduled_past()
    result = open_election(token)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT status, opens_at, closes_at, published_at, published_closes_at,
                       published_window_minutes, window_minutes
                FROM election;
            """)
            status, opens_at, closes_at, published_at, pub_closes, pub_window, window = cur.fetchone()
            assert status == "open"
            assert opens_at is not None
            assert datetime.fromisoformat(result["opens_at"]) == opens_at
            assert closes_at == datetime.fromisoformat(result["closes_at"])
            assert closes_at == opens_at + timedelta(minutes=window)
            assert published_at is not None
            assert pub_closes == closes_at
            assert pub_window == window
            cur.execute("SELECT action FROM admin_action WHERE action = 'open';")
            assert cur.fetchone()[0] == "open"

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"


def test_extend_moves_t_later_recomputes_window_and_logs_reason():
    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()
    open_election(token)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT opens_at, closes_at, scheduled_opens_at, published_at FROM election;")
            opens_at, old_closes, scheduled, published_at = cur.fetchone()
            cur.execute("SELECT %s::timestamptz + interval '1 hour';", (old_closes,))
            new_closes = cur.fetchone()[0]

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_extend_election(%s, %s, %s);", (token, new_closes, "network issue"))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert datetime.fromisoformat(result["closes_at"]) == new_closes
            # The automatic close follows the extended T by exactly the frozen session window.
            assert datetime.fromisoformat(result["automatic_close_at"]) == new_closes + timedelta(minutes=20)

            cur.execute("SELECT admin_extend_election(%s, %s, %s);", (token, new_closes, "again"))
            assert cur.fetchone()[0]["status"] == "invalid_new_closes_at"

            cur.execute("SELECT %s::timestamptz + interval '1 hour';", (new_closes,))
            even_later = cur.fetchone()[0]
            cur.execute("SELECT admin_extend_election(%s, %s, %s);", (token, even_later, "   "))
            assert cur.fetchone()[0]["status"] == "reason_required"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT closes_at, published_closes_at, window_minutes,
                       published_window_minutes, published_at
                FROM election;
            """)
            closes_at, pub_closes, window, pub_window, after_published = cur.fetchone()
            assert closes_at == new_closes
            assert pub_closes == new_closes
            assert window == pub_window
            assert window == math.ceil((new_closes - opens_at).total_seconds() / 60)
            assert window != math.ceil((new_closes - scheduled).total_seconds() / 60)
            assert after_published == published_at
            cur.execute("""
                SELECT details FROM admin_action WHERE action = 'extend' ORDER BY created_at DESC LIMIT 1;
            """)
            details = cur.fetchone()[0]
            assert details["reason"] == "network issue"
            assert datetime.fromisoformat(details["old_closes_at"]) == old_closes
            assert datetime.fromisoformat(details["new_closes_at"]) == new_closes
            assert datetime.fromisoformat(details["old_automatic_close_at"]) == old_closes + timedelta(minutes=20)
            assert datetime.fromisoformat(details["new_automatic_close_at"]) == new_closes + timedelta(minutes=20)


def test_extend_refuses_after_t_and_when_not_open():
    reset_election()
    token = start_admin()
    freeze_all(token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur, window_minutes=1, opened_minutes_ago=30)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '1 hour';")
            later = cur.fetchone()[0]

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_extend_election(%s, %s, %s);", (token, later, "late"))
            assert cur.fetchone()[0]["status"] == "too_late"

    with psycopg.connect(CLOSE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_extend_election(%s, %s, %s);", (token, later, "late"))
            assert cur.fetchone()[0]["status"] == "not_open"


def test_close_waits_for_t_plus_grace_and_is_idempotent():
    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()
    open_election(token)

    with psycopg.connect(CLOSE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "too_early"

    reset_election()
    token = start_admin()
    freeze_all(token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur, window_minutes=1, opened_minutes_ago=30)

    with psycopg.connect(CLOSE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert result["closed_at"] is not None

            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "already_closed"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, closed_at FROM election;")
            status, closed_at = cur.fetchone()
            assert status == "closed"
            assert closed_at is not None
            cur.execute("SELECT actor FROM admin_action WHERE action = 'close';")
            assert cur.fetchone()[0] == "scheduler"


def test_admin_close_requires_reason_and_same_time_gate():
    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()
    open_election(token)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_close_election(%s, %s);", (token, "too soon"))
            assert cur.fetchone()[0]["status"] == "too_early"

    reset_election()
    token = start_admin()
    freeze_all(token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur, window_minutes=1, opened_minutes_ago=30)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_close_election(%s, %s);", (token, "   "))
            assert cur.fetchone()[0]["status"] == "reason_required"

            cur.execute("SELECT admin_close_election(%s, %s);", (token, "recovery"))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT actor, details FROM admin_action WHERE action = 'close';")
            actor, details = cur.fetchone()
            assert actor == "chairman"
            assert details["reason"] == "recovery"


def test_close_role_is_the_only_caller_of_close_election():
    reset_election()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT close_election('scheduler');")
            conn.rollback()

    with psycopg.connect(CLOSE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "not_open"


def test_admin_configures_total_and_session_windows_while_draft_and_audits():
    reset_election()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '3 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 90);", (token, opens))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert "scheduled_closes_at" not in res
            assert "automatic_close_at" not in res
            # Grace is derived from the (still default) 20-minute session window.
            assert res["grace_minutes"] == 20

            cur.execute("""SELECT admin_set_settings(%s, '{"session_minutes": 10}'::jsonb);""", (token,))
            settings = cur.fetchone()[0]
            assert settings["status"] == "ok"
            assert settings["settings"]["session_minutes"] == 10
            assert settings["settings"]["grace_minutes"] == 10

            cur.execute("SELECT admin_get_settings(%s);", (token,))
            read = cur.fetchone()[0]
            assert read["window_minutes"] == 90
            assert read["session_minutes"] == 10
            assert read["grace_minutes"] == 10
            assert "scheduled_closes_at" not in read
            assert read["closes_at"] is None
            assert read["automatic_close_at"] is None

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT scheduled_opens_at, window_minutes, session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (opens, 90, 10, 10)

            cur.execute("SELECT actor, details FROM admin_action WHERE action = 'schedule';")
            actor, details = cur.fetchone()
            assert actor == "chairman"
            assert details["old"]["window_minutes"] == 480
            assert details["new"]["window_minutes"] == 90

            cur.execute("SELECT actor, details FROM admin_action WHERE action = 'settings';")
            actor, details = cur.fetchone()
            assert actor == "chairman"
            assert details["old"]["session_minutes"] == 20
            assert details["new"]["session_minutes"] == 10
            assert details["new"]["grace_minutes"] == 10


def test_window_configuration_needs_a_stepped_up_admin_and_the_owner_function_is_gone():
    reset_election()
    token = start_admin(step_up=False)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '2 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 60);", (token, opens))
            assert cur.fetchone()[0]["status"] == "step_up_required"
            cur.execute("""SELECT admin_set_settings(%s, '{"session_minutes": 15}'::jsonb);""", (token,))
            assert cur.fetchone()[0]["status"] == "step_up_required"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regprocedure('owner_configure_official_window(timestamptz,integer,integer)');")
            assert cur.fetchone()[0] is None
            cur.execute("SELECT count(*) FROM admin_action WHERE action IN ('schedule', 'settings');")
            assert cur.fetchone()[0] == 0


def test_grace_cannot_be_set_independently_by_owner_or_application():
    reset_election()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT admin_set_settings(%s, '{"grace_minutes": 5}'::jsonb);""", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_settings"
            cur.execute("""SELECT admin_set_settings(%s, '{"official_grace_minutes": 5}'::jsonb);""", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_settings"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.GeneratedAlways):
                cur.execute("UPDATE election SET grace_minutes = 5;")
            cur.execute("SELECT session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (20, 20)

            # Changing the session window is the only way grace moves, and it moves with it.
            cur.execute("UPDATE election SET session_minutes = 7;")
            cur.execute("SELECT session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (7, 7)


def test_schedule_and_open_use_the_chairman_set_window():
    reset_election()
    token = start_admin()
    freeze_all(token)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '2 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 123);", (token, opens))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_open_yet"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            opened = cur.fetchone()[0]
            assert opened["status"] == "ok"
            assert datetime.fromisoformat(opened["closes_at"]) == (
                datetime.fromisoformat(opened["opens_at"]) + timedelta(minutes=123)
            )

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT window_minutes, published_window_minutes, session_minutes FROM election;")
            assert cur.fetchone() == (123, 123, 20)
            cur.execute("SELECT details FROM admin_action WHERE action = 'open';")
            details = cur.fetchone()[0]
            assert details["window_minutes"] == 123
            assert details["session_minutes"] == 20
            assert "official_window_minutes" not in details


def test_window_and_session_settings_are_frozen_after_open():
    reset_election()
    token = start_admin()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '1 hour';")
            later = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 60);", (token, later))
            assert cur.fetchone()[0]["status"] == "not_draft"
            cur.execute("""SELECT admin_set_settings(%s, '{"session_minutes": 5}'::jsonb);""", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for statement in (
                "UPDATE election SET session_minutes = 5;",
                "UPDATE election SET window_minutes = 90;",
                "UPDATE election SET scheduled_opens_at = scheduled_opens_at + interval '1 hour';",
            ):
                with pytest.raises(psycopg.errors.RaiseException):
                    cur.execute(statement)
            cur.execute("SELECT session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (20, 20)


# ---------------------------------------------------------------------------
# T207: every timing boundary is T plus the frozen session window
# ---------------------------------------------------------------------------

VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def _open_with_session_window(token, session_minutes, window_minutes=480):
    """Set the session window, make the opening gate due, and open canonically."""
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT admin_set_settings(%s, %s::jsonb);",
                (token, '{"session_minutes": %d}' % session_minutes),
            )
            assert cur.fetchone()[0]["status"] == "ok"
    freeze_all(token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '30 minutes', "
                "window_minutes = %s;",
                (window_minutes,),
            )
    return open_election(token)


@pytest.mark.parametrize("closer", ["scheduler", "chairman"])
@pytest.mark.parametrize("session_minutes, expected", [(28, "ok"), (30, "too_early")])
def test_close_gate_is_t_plus_the_frozen_session_window(closer, session_minutes, expected):
    # Move stored T to 29 minutes ago after opening. A 28-minute session is due;
    # a 30-minute session still has about one minute left.
    reset_election()
    token = start_admin()
    opened = _open_with_session_window(token, session_minutes, window_minutes=1)
    assert datetime.fromisoformat(opened["automatic_close_at"]) == (
        datetime.fromisoformat(opened["closes_at"]) + timedelta(minutes=session_minutes)
    )
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.setting_write = 'extend';")
            cur.execute(
                "UPDATE election SET closes_at = clock_timestamp() - interval '29 minutes', "
                "published_closes_at = clock_timestamp() - interval '29 minutes';"
            )

    if closer == "scheduler":
        url, sql, args = CLOSE_URL, "SELECT close_election('scheduler');", ()
    else:
        url, sql, args = ADMIN_URL, "SELECT admin_close_election(%s, %s);", (token, "boundary check")
    with psycopg.connect(url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            assert cur.fetchone()[0]["status"] == expected

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM election;")
            assert cur.fetchone()[0] == ("closed" if expected == "ok" else "open")


def _login_before_t_then_move_t_back(session_minutes, minutes_past_t):
    """Open with a future T, log a voter in (session issued before T), then place T in the past.

    The session is back-dated to have been issued 40 minutes ago, so it was issued
    before the moved T; its expiry still runs a full session window from the real login.
    Returns the session token hash.
    """
    reset_election()
    token = start_admin()
    _open_with_session_window(token, session_minutes, window_minutes=480)
    session_hash = os.urandom(32)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, session_hash))
            assert cur.fetchone()[0]["status"] == "ok"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter_session SET issued_at = clock_timestamp() - interval '40 minutes';")
            cur.execute("SET voting.setting_write = 'extend';")
            cur.execute(
                "UPDATE election SET closes_at = clock_timestamp() - make_interval(mins => %s), "
                "published_closes_at = clock_timestamp() - make_interval(mins => %s);",
                (minutes_past_t, minutes_past_t),
            )
    return session_hash


@pytest.mark.parametrize(
    "session_minutes, minutes_past_t, expected_open",
    [
        (30, 25, True),   # T + 30 is five minutes ahead: still inside the frozen session window
        (20, 25, False),  # T + 20 passed five minutes ago: polls closed although the session is unexpired
        (20, 15, True),   # T + 20 is five minutes ahead
    ],
)
def test_voter_ballot_and_cast_vote_after_t_use_the_frozen_session_window(
    session_minutes, minutes_past_t, expected_open
):
    session_hash = _login_before_t_then_move_t_back(session_minutes, minutes_past_t)

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (session_hash,))
            ballot = cur.fetchone()[0]
            if not expected_open:
                assert ballot["status"] == "polls_closed"
                cur.execute("SELECT cast_vote(%s, '[]'::jsonb);", (session_hash,))
                assert cur.fetchone()[0] == "polls_closed"
                return
            assert ballot["status"] == "ok"
            payload = [
                {"position_id": p["id"], "choice_id": p["choices"][0]["id"]}
                for p in ballot["positions"]
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (session_hash, json.dumps(payload)))
            assert cur.fetchone()[0] == "ok"
