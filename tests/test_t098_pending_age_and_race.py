import pytest
import psycopg
import threading
import time
from app.security import compute_code_hmac

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
HMAC_KEY = b"k" * 32

def reset_test_election():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())
            cur.execute("UPDATE election SET roster_frozen = true;")

def test_t098_canonical_pending_age_and_race():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM voter LIMIT 1;")
            voter_id = cur.fetchone()[0]

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            batch_id = cur.fetchone()[0]["batch_id"]
            code_hmac = compute_code_hmac("CODE11223344", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, code_hmac))
            res = cur.fetchone()[0]
            code_id = res["code_id"]
            record_id = res["send_record_id"]

    # 1. Boundary test: pending record aged exactly 119 minutes (less than 2 hours) is NOT stale
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voting_code SET issued_at = clock_timestamp() - interval '119 minutes' WHERE id = %s;", (code_id,))
            cur.execute("SELECT sender_finish_batch(%s, 'completed', 'done');", (batch_id,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            batch2_id = cur.fetchone()[0]["batch_id"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM send_record WHERE id = %s;", (record_id,))
            assert cur.fetchone()[0] == "pending", "Pending record < 2h was prematurely cleaned up!"
            cur.execute("SELECT sender_finish_batch(%s, 'completed', 'done');", (batch2_id,))

    # 2. Boundary test: pending record aged 121 minutes IS stale and marked failed
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voting_code SET issued_at = clock_timestamp() - interval '121 minutes' WHERE id = %s;", (code_id,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, failure_note FROM send_record WHERE id = %s;", (record_id,))
            status, note = cur.fetchone()
            assert status == "failed"
            assert note == "stale_pending"

    # 3. Race condition test: stale cleanup must NOT overwrite a concurrent send
    # If sender_mark_sent marks a record 'sent' concurrently, cleanup must not revert it to 'failed'
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM voter LIMIT 1;")
            voter_id = cur.fetchone()[0]

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            batch_id = cur.fetchone()[0]["batch_id"]
            code_hmac = compute_code_hmac("CODE55667788", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, code_hmac))
            res = cur.fetchone()[0]
            code_id = res["code_id"]
            record_id = res["send_record_id"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voting_code SET issued_at = clock_timestamp() - interval '3 hours' WHERE id = %s;", (code_id,))

    # Race sender_mark_sent and sender_start_batch
    barrier = threading.Barrier(2)
    def do_send():
        barrier.wait()
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, code_id))

    def do_cleanup():
        barrier.wait()
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT sender_start_batch(1);")

    t1 = threading.Thread(target=do_send)
    t2 = threading.Thread(target=do_cleanup)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM send_record WHERE id = %s;", (record_id,))
            status = cur.fetchone()[0]
            # Must be either sent (if send won) or failed (if cleanup won), but if send won it must NOT be overwritten!
            if status == "sent":
                # Ensure voting_code was NOT left void while send_record is sent
                cur.execute("SELECT state FROM voting_code WHERE id = %s;", (code_id,))
                code_state = cur.fetchone()[0]
                assert code_state == "active"


def test_t098_unissued_reservation_stale_boundary_and_crash_recovery():
    reset_test_election()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            res = cur.fetchone()[0]
            batch_id = res["batch_id"]
            voter_id = res["voters"][0]["voter_id"]

    # 1. Unissued reservation aged 119 minutes (< 2 hours) is NOT stale
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE send_batch
                SET started_at = clock_timestamp() - interval '119 minutes'
                WHERE id = %s;
            """, (batch_id,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Active batch still protects in-flight sends
            cur.execute("SELECT sender_start_batch(1);")
            assert cur.fetchone()[0]["status"] == "batch_already_running"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, code_id FROM send_record WHERE batch_id = %s;", (batch_id,))
            status, code_id = cur.fetchone()
            assert status == "pending"
            assert code_id is None

    # 2. Unissued reservation aged 121 minutes (> 2 hours) IS stale
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE send_batch
                SET started_at = clock_timestamp() - interval '121 minutes'
                WHERE id = %s;
            """, (batch_id,))

    # Crash recovery: next sender_start_batch cleans up the stale batch and stale unissued reservation
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            res2 = cur.fetchone()[0]
            assert res2["status"] == "ok"
            batch2_id = res2["batch_id"]
            # The voter whose reservation was stale-failed is re-eligible and re-reserved
            assert res2["voters"][0]["voter_id"] == voter_id

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, note FROM send_batch WHERE id = %s;", (batch_id,))
            assert cur.fetchone() == ("failed", "stale_batch")
            cur.execute("SELECT status, failure_note FROM send_record WHERE batch_id = %s;", (batch_id,))
            assert cur.fetchone() == ("failed", "stale_pending")


def test_t098_stale_recovery_racing_late_issue_preserves_one_message_and_quota():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET daily_send_cap = 5;")

    # Start Batch 1 reserving 1 voter
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            batch1_id = res["batch_id"]
            voter_id = res["voters"][0]["voter_id"]

    # Age batch 1 right around stale boundary (e.g. 120 minutes + 1 second)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE send_batch
                SET started_at = clock_timestamp() - interval '121 minutes'
                WHERE id = %s;
            """, (batch1_id,))

    # Race: thread 1 calls sender_start_batch (stale recovery)
    #        thread 2 calls sender_issue_code on the stale batch 1
    barrier = threading.Barrier(2)
    start_results = []
    issue_results = []
    hmac = compute_code_hmac("CODE99998888", HMAC_KEY)

    def do_recovery():
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                cur.execute("SELECT sender_start_batch(5);")
                start_results.append(cur.fetchone()[0])

    def do_late_issue():
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch1_id, voter_id, hmac))
                issue_results.append(cur.fetchone()[0])

    t1 = threading.Thread(target=do_recovery)
    t2 = threading.Thread(target=do_late_issue)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(start_results) == 1
    assert len(issue_results) == 1

    rec_res = start_results[0]
    iss_res = issue_results[0]

    # Analysis of race outcomes:
    # Because batch 1 was > 2h old:
    # Case A (recovery ran first): batch 1 is cleaned up (failed, stale_batch).
    #         sender_issue_code sees batch 1 status <> 'running' or started_at <= 2h and returns batch_not_running.
    #         sender_start_batch re-reserved voter_id in batch 2.
    # Case B (late issue ran first): sender_issue_code checks batch.started_at <= clock_timestamp() - interval '2 hours'
    #         and returns batch_not_running!
    # In all cases, late issue is safely rejected because the batch is stale.
    assert iss_res["status"] == "batch_not_running"
    assert rec_res["status"] == "ok"

    # Verify quota accounting and message integrity
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_quota_status();")
            qs = cur.fetchone()[0]
            # 0 sent in last 24h + 5 fresh pending active reservations (in batch 2) = 5 used against daily cap
            assert qs["sent_last_24h"] == 5
            assert qs["cap"] == 5
            assert qs["remaining"] == 0

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Stale batch 1 records are failed
            cur.execute("SELECT status, failure_note FROM send_record WHERE batch_id = %s;", (batch1_id,))
            assert cur.fetchone() == ("failed", "stale_pending")
            # Exactly one active/pending reservation exists across the system for this voter
            cur.execute("SELECT count(*) FROM send_record WHERE voter_id = %s AND status = 'pending';", (voter_id,))
            assert cur.fetchone()[0] == 1
