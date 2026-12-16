import os
from datetime import datetime, timedelta

import psycopg
import pytest

from tests.helpers import assert_reporting_dormant

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def reset_test_election():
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
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            if step_up:
                cur.execute("SELECT admin_step_up(%s);", (token,))
                assert cur.fetchone()[0] == "ok"
    return token


def test_admin_get_ballot_hierarchy_and_permissions():
    """T170: admin_get_ballot returns full hierarchy and denies unauthorized roles."""
    reset_test_election()
    token = start_admin(step_up=False)

    # 1. Unprivileged roles and PUBLIC execution denied
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT admin_get_ballot(%s);", (token,))
    # reporting is dormant (T219): it cannot log in, so its denial is a catalog fact.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert_reporting_dormant(cur, [("function", "admin_get_ballot(bytea)", "EXECUTE")])

    # 2. Invalid session returns invalid_session
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (b"invalid_token_hash_bytes_32_bytes!",))
            assert cur.fetchone()[0]["status"] == "invalid_session"

    # 3. Valid admin session returns all positions and choices in canonical order
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["ballot_frozen"] is False
            assert res["ballot_hash"] is None
            assert res["position_count"] == 3
            positions = res["positions"]
            assert len(positions) == 3

            # Position 1: President
            p1 = positions[0]
            assert p1["title"] == "President"
            assert p1["display_order"] == 1
            labels = [c["label"] for c in p1["choices"]]
            assert labels == ["Alice Johnson", "Bob Smith"]
            assert all(c["is_abstain"] is False for c in p1["choices"])
            # T214: image metadata is present as explicit null when absent.
            assert all("image_path" in c and c["image_path"] is None
                       for c in p1["choices"])
            assert all("image_sha256" in c and c["image_sha256"] is None
                       for c in p1["choices"])

            # Position 2: Vice President
            p2 = positions[1]
            assert p2["title"] == "Vice President"
            assert p2["display_order"] == 2

            # Position 3: General Secretary
            p3 = positions[2]
            assert p3["title"] == "General Secretary"
            assert p3["display_order"] == 3


def test_admin_get_settings_reads_all_actual_settings_and_chairman_window():
    """T170: admin_get_settings exposes every actual setting and the configured official window."""
    reset_test_election()
    token = start_admin(step_up=True)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_settings(%s);", (token,))
            settings = cur.fetchone()[0]
            assert settings["status"] == "ok"
            assert settings["election_status"] == "draft"
            assert settings["session_minutes"] == 20
            assert settings["grace_minutes"] == 20
            assert settings["max_wrong_attempts"] == 5
            assert settings["cooldown_minutes"] == 15
            assert settings["helpdesk_code_minutes"] == 15
            assert settings["admin_idle_minutes"] == 15
            assert settings["step_up_minutes"] == 5
            assert settings["dispute_window_days"] == 14
            assert settings["daily_send_cap"] == 300
            assert settings["turnout_audience"] == "logged_in_voters"
            assert settings["results_audience"] == "voters"

            # T302: the duration is known, but no absolute close exists before Open.
            assert settings["window_minutes"] == 480
            assert settings["scheduled_opens_at"] is not None
            assert "scheduled_closes_at" not in settings
            assert settings["closes_at"] is None
            assert settings["automatic_close_at"] is None
            assert not any(key.startswith("official_") for key in settings)

    # Update draft settings and the window as the chairman, then verify admin_get_settings reflects it
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT admin_set_settings(%s, '{"session_minutes": 25}'::jsonb);
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT clock_timestamp() + interval '2 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 120);", (token, opens))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_settings(%s);", (token,))
            updated = cur.fetchone()[0]
            assert updated["session_minutes"] == 25
            assert updated["grace_minutes"] == 25
            assert updated["window_minutes"] == 120
            assert updated["turnout_audience"] == "logged_in_voters"
            assert datetime.fromisoformat(updated["scheduled_opens_at"]) == opens
            assert "scheduled_closes_at" not in updated
            assert updated["closes_at"] is None
            assert updated["automatic_close_at"] is None


def test_admin_sender_status_is_privacy_safe_and_aggregates_state():
    """T170: admin_sender_status provides privacy-safe aggregate metrics without exposing voter identity."""
    reset_test_election()
    token = start_admin(step_up=True)

    # Initial sender status
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_sender_status(%s);", (token,))
            status = cur.fetchone()[0]
            assert status["status"] == "ok"
            assert status["roster_frozen"] is False
            assert status["voter_count"] == 50
            assert status["codes_issued"] == 0
            assert status["codes_sent"] == 0
            assert status["codes_pending"] == 0
            assert status["codes_failed"] == 0
            assert status["last_batch_id"] is None
            assert status["last_batch_status"] is None
            assert status["quota"]["cap"] == 300
            assert status["quota"]["remaining"] == 300

    # Freeze roster and run batch transitions
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

            cur.execute("SELECT sender_start_batch(3);")
            batch_res = cur.fetchone()[0]
            assert batch_res["status"] == "ok"
            batch_id = batch_res["batch_id"]
            voters = batch_res["voters"]

            # Voter 0: issued and marked sent
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voters[0]["voter_id"], b"hmac1_32_bytes_long_exact_00001!"))
            c0 = cur.fetchone()[0]["code_id"]
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, c0))

            # Voter 1: issued and marked failed
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voters[1]["voter_id"], b"hmac2_32_bytes_long_exact_00002!"))
            c1 = cur.fetchone()[0]["code_id"]
            cur.execute("SELECT sender_mark_failed(%s, %s, 'smtp_550');", (batch_id, c1))

            # Finish batch with stopped_quota to test quota-stop state
            cur.execute("SELECT sender_finish_batch(%s, 'stopped_quota', 'quota_exceeded');", (batch_id,))

    # Verify admin_sender_status reflects exact aggregate counts and last batch state
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_sender_status(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["roster_frozen"] is True
            assert res["voter_count"] == 50
            assert res["codes_issued"] == 2
            assert res["codes_sent"] == 1
            assert res["codes_failed"] == 2  # 1 marked failed + 1 unissued reservation failed on finish
            assert res["last_batch_id"] == batch_id
            assert res["last_batch_status"] == "stopped_quota"
            assert res["last_batch_note"] == "quota_exceeded"
            assert res["last_batch_recipient_count"] == 1
            assert res["sent_last_24h"] == 1
            assert res["sent_count"] == 1
            assert res["reserved_count"] == 0
            assert res["remaining"] == 299
            assert res["window_resets_at"] is not None

            # PRIVACY INVARIANT: Ensure zero individual participation or secret fields leaked
            serialized = str(res)
            assert "@example.edu" not in serialized
            assert "RUN/2026/" not in serialized
            assert "hmac" not in serialized
            assert "token" not in serialized


def test_t240_admin_get_ballot_returns_group_only_when_assigned():
    """T240: the seed groups Vice President and General Secretary (1); President is ungrouped."""
    reset_test_election()
    token = start_admin(step_up=False)
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token,))
            positions = cur.fetchone()[0]["positions"]
    assert [p.get("group") for p in positions] == [None, 1, 1]
    assert "group" not in positions[0]
    assert all(set(p) - {"group"} == {"id", "title", "display_order", "choices"} for p in positions)
