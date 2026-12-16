from datetime import datetime
from zoneinfo import ZoneInfo

import psycopg
import pytest

from scripts.send_codes import (
    MOST_RECENT_SENTENCE,
    build_email_body,
    group_code,
    load_sender_settings,
)

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"


def test_load_sender_settings_requires_https_and_defaults_to_blocked():
    env = {
        "DATABASE_URL_ADMIN": OWNER_URL,
        "VOTING_CODE_HMAC_KEY": "k" * 32,
        "GMAIL_ADDRESS": "sender@example.edu",
        "GMAIL_APP_PASSWORD": "app-password",
        "VOTING_URL": "http://insecure.example.edu",
    }
    with pytest.raises(ValueError, match="https"):
        load_sender_settings(env)

    env["VOTING_URL"] = "https://vote.example.edu"
    loaded = load_sender_settings(env)
    assert loaded.allow_real_batch is False
    assert loaded.smtp_security == "starttls"
    assert loaded.batch_limit == 50

    env["SENDER_ALLOW_REAL_BATCH"] = "1"
    env["SENDER_BATCH_LIMIT"] = "75"
    loaded = load_sender_settings(env)
    assert loaded.allow_real_batch is True
    assert loaded.batch_limit == 75

    env["SENDER_BATCH_LIMIT"] = "101"
    with pytest.raises(ValueError, match="SENDER_BATCH_LIMIT"):
        load_sender_settings(env)


def test_group_code_and_body_contain_no_clickable_code_link():
    assert group_code("ABCDEFGH2345") == "ABCD-EFGH-2345"
    body = build_email_body(
        "ABCDEFGH2345",
        "https://vote.example.edu",
        datetime(2026, 11, 9, 17, 0, tzinfo=ZoneInfo("Africa/Lagos")),
        "Africa/Lagos",
        "Help desk: use the commission's announced arrangement.",
    )
    assert "ABCD-EFGH-2345" in body
    assert MOST_RECENT_SENTENCE in body
    assert "https://vote.example.edu" in body
    assert "2026-11-09 17:00 WAT" in body


def test_sender_functions_have_no_active_app_grant():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for signature in (
                "sender_start_batch(integer)",
                "sender_issue_code(uuid, uuid, bytea)",
                "sender_mark_sent(uuid, uuid)",
                "sender_mark_failed(uuid, uuid, text)",
                "sender_finish_batch(uuid, text, text)",
                "sender_quota_status()",
                "sender_get_schedule()",
            ):
                cur.execute("SELECT has_function_privilege('admin_app', %s, 'EXECUTE');", (signature,))
                assert cur.fetchone()[0] is False, signature
                cur.execute("SELECT has_function_privilege('voter_app', %s, 'EXECUTE');", (signature,))
                assert cur.fetchone()[0] is False, signature
