import json
import os

import psycopg
import pytest

from helpers import force_open_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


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


def open_election():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)


def test_admin_set_settings_updates_values_and_logs_old_new():
    reset_election()
    token = start_admin()
    changes = {
        "session_minutes": 25,
        "max_wrong_attempts": 4,
        "cooldown_minutes": 20,
        "helpdesk_code_minutes": 12,
        "admin_idle_minutes": 30,
        "step_up_minutes": 3,
        "dispute_window_days": 21,
    }

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token, json.dumps(changes)))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert {k: v for k, v in result["settings"].items() if k in changes} == changes

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT session_minutes, grace_minutes, max_wrong_attempts,
                       cooldown_minutes, helpdesk_code_minutes, admin_idle_minutes,
                       step_up_minutes, dispute_window_days, daily_send_cap
                FROM election;
            """)
            assert cur.fetchone() == (25, 25, 4, 20, 12, 30, 3, 21, 300)
            cur.execute("SELECT details FROM admin_action WHERE action = 'settings';")
            details = cur.fetchone()[0]
            assert details["old"]["session_minutes"] == 20
            assert details["new"]["session_minutes"] == 25
            # Grace is derived: it follows the session window and is audited as such.
            assert details["old"]["grace_minutes"] == 20
            assert details["new"]["grace_minutes"] == 25
            assert "daily_send_cap" not in details["new"]


def test_admin_set_settings_rejects_window_unknown_and_out_of_range():
    reset_election()
    token = start_admin()
    invalid_payloads = [
        {"window_minutes": 60},
        {"unknown_setting": 1},
        {"session_minutes": 0},
        {"session_minutes": -1},
        {"session_minutes": 1.5},
        {"grace_minutes": -1},
        {"turnout_audience": "public"},
        {"official_grace_minutes": 10},
        {"daily_send_cap": 250},
        {"daily_send_cap": 0},
    ]

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for payload in invalid_payloads:
                cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token, json.dumps(payload)))
                assert cur.fetchone()[0]["status"] == "invalid_settings"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT session_minutes, grace_minutes, daily_send_cap, turnout_audience FROM election;")
            assert cur.fetchone() == (20, 20, 300, "logged_in_voters")
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'settings';")
            assert cur.fetchone()[0] == 0


def test_admin_set_settings_requires_step_up_and_is_refused_after_open():
    reset_election()
    token = start_admin(step_up=False)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token, json.dumps({"session_minutes": 30})))
            assert cur.fetchone()[0]["status"] == "step_up_required"
            cur.execute("SELECT admin_step_up(%s);", (token,))
            assert cur.fetchone()[0] == "ok"

    open_election()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token, json.dumps({"session_minutes": 30})))
            assert cur.fetchone()[0]["status"] == "not_draft"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT session_minutes FROM election;")
            assert cur.fetchone()[0] == 20
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'settings';")
            assert cur.fetchone()[0] == 0
            with pytest.raises(psycopg.errors.RaiseException, match="settings cannot be modified"):
                cur.execute("UPDATE election SET session_minutes = 30;")
