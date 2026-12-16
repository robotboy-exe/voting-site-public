import json
import os
from datetime import datetime, timedelta

import psycopg
import pytest

from test_roster_ballot_functions import expected_ballot_hash
from tests.helpers import assert_reporting_dormant

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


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


def freeze_roster(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"


def freeze_ballot(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"


def freeze_all(token):
    freeze_roster(token)
    freeze_ballot(token)


def set_scheduled_past():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")


def open_election(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            return cur.fetchone()[0]


def direct_open_sql(cur):
    cur.execute("""
        WITH t AS (SELECT clock_timestamp() AS opened_at)
        UPDATE election
        SET status = 'open',
            opens_at = t.opened_at,
            closes_at = t.opened_at + (window_minutes || ' minutes')::interval,
            published_at = t.opened_at,
            published_closes_at = t.opened_at + (window_minutes || ' minutes')::interval,
            published_window_minutes = window_minutes
        FROM t;
    """)


def test_open_refuses_without_roster_freeze_and_valid_roster_hash():
    reset_election()
    token = start_admin()
    freeze_ballot(token)
    set_scheduled_past()

    result = open_election(token)
    assert result["status"] == "roster_not_frozen"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE election
                SET roster_frozen = true,
                    roster_hash = NULL,
                    initial_voter_count = 50,
                    voter_count = 50;
            """)
    result = open_election(token)
    assert result["status"] == "invalid_roster_hash"

    reset_election()
    token = start_admin()
    freeze_ballot(token)
    set_scheduled_past()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_roster_hash();")
            roster_hash = cur.fetchone()[0]
            cur.execute("""
                UPDATE election
                SET roster_frozen = true,
                    roster_hash = %s,
                    initial_voter_count = NULL,
                    voter_count = 50;
            """, (roster_hash,))
    result = open_election(token)
    assert result["status"] == "invalid_roster_hash"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, ballot_frozen FROM election;")
            assert cur.fetchone() == ("draft", True)


def test_open_validates_ballot_then_auto_freezes_it():
    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                DELETE FROM choice
                WHERE position_id = (SELECT id FROM position WHERE title = 'President');
            """)

    result = open_election(token)
    assert result["status"] == "invalid_ballot"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT status, ballot_frozen, ballot_hash, frozen_ballot_at
                FROM election;
            """)
            status, ballot_frozen, ballot_hash, frozen_ballot_at = cur.fetchone()
            assert status == "draft"
            assert ballot_frozen is False
            assert ballot_hash is None
            assert frozen_ballot_at is None

    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()

    result = open_election(token)
    assert result["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT status, ballot_frozen, ballot_hash, frozen_ballot_at,
                       published_at, opens_at, closes_at,
                       published_closes_at, published_window_minutes
                FROM election;
            """)
            (status, ballot_frozen, ballot_hash, frozen_ballot_at,
             published_at, opens_at, closes_at, pub_closes, pub_window) = cur.fetchone()
            assert status == "open"
            assert ballot_frozen is True
            assert ballot_hash == result["hashes"]["ballot_hash"]
            assert frozen_ballot_at is not None
            assert published_at is not None
            assert opens_at is not None
            assert closes_at is not None
            assert closes_at == opens_at + timedelta(minutes=pub_window)
            assert pub_closes == closes_at
            assert pub_window is not None

            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election LIMIT 1));")
            assert cur.fetchone()[0] == ballot_hash

            cur.execute("""
                SELECT details FROM admin_action WHERE action = 'open' ORDER BY created_at DESC LIMIT 1;
            """)
            details = cur.fetchone()[0]
            assert details["voted"] == 0
            assert details["ballot_rows"] == 0
            assert details["roster_hash"] is not None
            assert details["ballot_hash"] == ballot_hash


def test_open_recomputes_frozen_ballot_and_rejects_mismatch():
    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE election
                SET ballot_frozen = true,
                    ballot_hash = repeat('a', 64),
                    frozen_ballot_at = clock_timestamp();
            """)

    result = open_election(token)
    assert result["status"] == "ballot_hash_mismatch"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM election;")
            assert cur.fetchone()[0] == "draft"

    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_hash FROM election;")
            frozen_hash = cur.fetchone()[0]

    result = open_election(token)
    assert result["status"] == "ok"
    assert result["hashes"]["ballot_hash"] == frozen_hash

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_hash FROM election;")
            assert cur.fetchone()[0] == frozen_hash


def test_direct_draft_to_open_is_rejected_by_the_database():
    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException, match="published opening time"):
                cur.execute("UPDATE election SET status = 'open';")

    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException, match="frozen ballot"):
                direct_open_sql(cur)

    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE election
                SET ballot_frozen = true,
                    ballot_hash = repeat('b', 64),
                    frozen_ballot_at = clock_timestamp();
            """)
            with pytest.raises(psycopg.errors.RaiseException, match="ballot hash"):
                direct_open_sql(cur)

    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter SET has_voted = true WHERE id = (SELECT id FROM voter LIMIT 1);")
            with pytest.raises(psycopg.errors.RaiseException, match="existing vote"):
                direct_open_sql(cur)

    reset_election()
    token = start_admin()
    freeze_all(token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '1 hour';")
            future = cur.fetchone()[0]
            cur.execute("UPDATE election SET scheduled_opens_at = %s;", (future,))
            with pytest.raises(psycopg.errors.RaiseException, match="announced opening time"):
                direct_open_sql(cur)


def test_direct_open_rejects_a_close_not_based_on_actual_opening():
    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException, match="full window from the actual opening"):
                cur.execute(
                    """
                    WITH t AS (SELECT clock_timestamp() AS opened_at)
                    UPDATE election
                    SET status = 'open',
                        opens_at = t.opened_at,
                        closes_at = t.opened_at + (window_minutes || ' minutes')::interval - interval '1 second',
                        published_at = t.opened_at,
                        published_closes_at = t.opened_at + (window_minutes || ' minutes')::interval - interval '1 second',
                        published_window_minutes = window_minutes
                    FROM t;
                    """
                )


def test_application_roles_and_owner_cannot_clear_or_rewrite_freezes():
    reset_election()
    token = start_admin()
    freeze_all(token)

    for url in (ADMIN_URL, VOTER_URL):
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("UPDATE election SET roster_frozen = false;")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("UPDATE election SET ballot_frozen = false;")
    # reporting is dormant (T219): it cannot log in, so its denial is a catalog fact.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert_reporting_dormant(cur, [("table", "election", "UPDATE")])

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException, match="roster_frozen cannot be cleared"):
                cur.execute("UPDATE election SET roster_frozen = false;")
            with pytest.raises(psycopg.errors.RaiseException, match="ballot_frozen cannot be cleared"):
                cur.execute("UPDATE election SET ballot_frozen = false;")
            with pytest.raises(psycopg.errors.RaiseException, match="roster_hash is immutable"):
                cur.execute("UPDATE election SET roster_hash = repeat('c', 64);")
            with pytest.raises(psycopg.errors.RaiseException, match="ballot_hash is immutable"):
                cur.execute("UPDATE election SET ballot_hash = repeat('d', 64);")
            with pytest.raises(psycopg.errors.RaiseException, match="frozen_ballot_at is immutable"):
                cur.execute("UPDATE election SET frozen_ballot_at = clock_timestamp();")
            with pytest.raises(psycopg.errors.RaiseException, match="initial_voter_count is immutable"):
                cur.execute("UPDATE election SET initial_voter_count = 1;")


def test_open_publishes_only_when_the_transaction_commits():
    reset_election()
    token = start_admin()
    freeze_all(token)
    set_scheduled_past()

    with psycopg.connect(ADMIN_URL, autocommit=False) as opener:
        with opener.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

        with psycopg.connect(VOTER_URL, autocommit=True) as observer:
            with observer.cursor() as cur:
                cur.execute("SELECT public_election_info();")
                before = cur.fetchone()[0]
                assert before["status"] == "draft"
                assert before.get("opens_at") is None
                assert before.get("closes_at") is None
                assert before.get("published_closes_at") is None
                assert before.get("automatic_close_at") is None

        opener.commit()

    with psycopg.connect(VOTER_URL, autocommit=True) as observer:
        with observer.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            after = cur.fetchone()[0]
            assert after["status"] == "open"
            assert after["opens_at"] is not None
            assert after["closes_at"] is not None
            assert after["published_closes_at"] is not None
            assert after["window_minutes"] is not None
            assert datetime.fromisoformat(after["closes_at"]) == (
                datetime.fromisoformat(after["opens_at"])
                + timedelta(minutes=after["published_window_minutes"])
            )


# ---------------------------------------------------------------------------
# T214: the candidate-image digest is part of the opening-gate ballot hash
# ---------------------------------------------------------------------------

IMAGE_DIGEST = "d" * 64


def set_image_on_first_choice(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token,))
            ballot = cur.fetchone()[0]
            positions = [
                {"title": p["title"], "display_order": p["display_order"],
                 "choices": [{"label": c["label"], "display_order": c["display_order"]}
                             for c in p["choices"]]}
                for p in ballot["positions"]
            ]
            positions[0]["choices"][0]["image_path"] = f"candidates/{IMAGE_DIGEST}.webp"
            positions[0]["choices"][0]["image_sha256"] = IMAGE_DIGEST
            cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);",
                        (token, json.dumps(positions)))
            assert cur.fetchone()[0]["status"] == "ok"


def test_open_auto_freeze_records_hash_that_binds_the_image_digest():
    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()
    set_image_on_first_choice(token)
    result = open_election(token)
    assert result["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_hash, ballot_frozen FROM election;")
            ballot_hash, ballot_frozen = cur.fetchone()
            assert ballot_frozen is True
            assert ballot_hash == result["hashes"]["ballot_hash"]
            assert ballot_hash == expected_ballot_hash()
            cur.execute("""
                SELECT count(*) FROM choice
                WHERE image_sha256 = %s AND image_path = %s;
            """, (IMAGE_DIGEST, f"candidates/{IMAGE_DIGEST}.webp"))
            assert cur.fetchone()[0] == 1


def test_open_recomputes_an_already_frozen_image_ballot_and_matches():
    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_scheduled_past()
    set_image_on_first_choice(token)
    freeze_ballot(token)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_hash FROM election;")
            frozen_hash = cur.fetchone()[0]
    assert frozen_hash == expected_ballot_hash()

    result = open_election(token)
    assert result["status"] == "ok"
    assert result["hashes"]["ballot_hash"] == frozen_hash
