import pytest
import psycopg
import threading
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

def test_sender_mark_failed_does_not_modify_sent_record():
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
            code_id = cur.fetchone()[0]["code_id"]

            # Mark sent
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, code_id))

            # Attempt to mark failed on already sent record
            cur.execute("SELECT sender_mark_failed(%s, %s, 'failed note');", (batch_id, code_id))

    # Verify status is still 'sent' and failure_note is null, and code remains 'active' (not voided)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, failure_note FROM send_record WHERE code_id = %s;", (code_id,))
            status, note = cur.fetchone()
            assert status == "sent", f"sender_mark_failed overwrote sent status to {status}!"
            assert note is None, f"failure_note was set on sent record: {note}"

            cur.execute("SELECT state FROM voting_code WHERE id = %s;", (code_id,))
            assert cur.fetchone()[0] == "active", "voting_code was voided after being sent!"

def test_concurrent_sender_start_batch_no_duplicate_voter_selection():
    reset_test_election()
    # Run two concurrent sender_start_batch calls using separate database connections
    results = []
    barrier = threading.Barrier(2)

    def start_batch_worker():
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                cur.execute("SELECT sender_start_batch(10);")
                results.append(cur.fetchone()[0])

    t1 = threading.Thread(target=start_batch_worker)
    t2 = threading.Thread(target=start_batch_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(results) == 2
    statuses = [r["status"] for r in results]
    assert sorted(statuses) == ["batch_already_running", "ok"], f"Expected one ok and one batch_already_running, got {statuses}"
    # Ensure no voter was returned in BOTH batches
    voters1 = {v["voter_id"] for v in results[0].get("voters", [])}
    voters2 = {v["voter_id"] for v in results[1].get("voters", [])}
    duplicates = voters1.intersection(voters2)
    assert len(duplicates) == 0, f"Concurrent start_batch returned duplicate voters: {duplicates}"

    # Verify that in send_record each voter across the election is reserved at most once as pending
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT voter_id, count(*)
                FROM send_record
                WHERE status = 'pending'
                GROUP BY voter_id
                HAVING count(*) > 1;
            """)
            assert len(cur.fetchall()) == 0, "Duplicate pending reservations found!"


def test_batch_recipients_persistently_reserved_at_start():
    reset_test_election()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(5);")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            batch_id = res["batch_id"]
            returned_voters = [v["voter_id"] for v in res["voters"]]
            assert len(returned_voters) == 5

    # Verify persistent reservation in send_record
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT voter_id::text, status, code_id
                FROM send_record
                WHERE batch_id = %s
                ORDER BY voter_id;
            """, (batch_id,))
            rows = cur.fetchall()
            assert len(rows) == 5
            reserved_ids = [r[0] for r in rows]
            assert sorted(reserved_ids) == sorted(returned_voters)
            for _, status, code_id in rows:
                assert status == "pending"
                assert code_id is None

            # Enforced by partial unique index send_record_voter_pending_uniq
            with pytest.raises(psycopg.errors.UniqueViolation):
                cur.execute("""
                    INSERT INTO send_record (batch_id, voter_id, email, status, code_id)
                    VALUES (%s, %s, 'dup@example.edu', 'pending', NULL);
                """, (batch_id, returned_voters[0]))


def test_sender_issue_code_requires_running_batch_reservation_membership():
    reset_test_election()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(2);")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            batch_id = res["batch_id"]
            reserved_voters = [v["voter_id"] for v in res["voters"]]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Find an unreserved voter
            cur.execute("""
                SELECT id FROM voter
                WHERE id NOT IN (%s, %s)
                ORDER BY matric_number LIMIT 1;
            """, (reserved_voters[0], reserved_voters[1]))
            unreserved_voter_id = cur.fetchone()[0]

    hmac = compute_code_hmac("CODE12345678", HMAC_KEY)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # 1. Non-existent batch -> batch_not_found
            cur.execute("""
                SELECT sender_issue_code(gen_random_uuid(), %s, %s);
            """, (reserved_voters[0], hmac))
            assert cur.fetchone()[0]["status"] == "batch_not_found"

            # 2. Voter not reserved in the batch -> not_reserved
            cur.execute("""
                SELECT sender_issue_code(%s, %s, %s);
            """, (batch_id, unreserved_voter_id, hmac))
            assert cur.fetchone()[0]["status"] == "not_reserved"

            # 3. Batch not running (finish batch first)
            cur.execute("SELECT sender_finish_batch(%s, 'completed', 'done');", (batch_id,))
            cur.execute("""
                SELECT sender_issue_code(%s, %s, %s);
            """, (batch_id, reserved_voters[0], hmac))
            assert cur.fetchone()[0]["status"] == "batch_not_running"


def test_sender_issue_code_prevents_duplicate_replayed_issuance():
    reset_test_election()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(2);")
            res = cur.fetchone()[0]
            batch_id = res["batch_id"]
            voter_id = res["voters"][0]["voter_id"]

            hmac1 = compute_code_hmac("CODEAAA11111", HMAC_KEY)
            hmac2 = compute_code_hmac("CODEBBB22222", HMAC_KEY)

            # First issue succeeds
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, hmac1))
            res1 = cur.fetchone()[0]
            assert res1["status"] == "ok"
            code_id1 = res1["code_id"]

            # Second issue for the same voter in the same batch is rejected
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, hmac2))
            res2 = cur.fetchone()[0]
            assert res2["status"] == "already_issued"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Only exactly 1 code exists for this voter
            cur.execute("SELECT count(*) FROM voting_code WHERE voter_id = %s;", (voter_id,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT id FROM voting_code WHERE voter_id = %s;", (voter_id,))
            assert str(cur.fetchone()[0]) == code_id1


def test_concurrent_sender_issue_code_yields_exactly_one_issuance():
    reset_test_election()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(2);")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            batch_id = res["batch_id"]
            voter_id = res["voters"][0]["voter_id"]

    results = []
    barrier = threading.Barrier(2)

    def issue_worker(code_str):
        hmac = compute_code_hmac(code_str, HMAC_KEY)
        with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, hmac))
                results.append(cur.fetchone()[0])

    t1 = threading.Thread(target=issue_worker, args=("CODE11112222",))
    t2 = threading.Thread(target=issue_worker, args=("CODE33334444",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(results) == 2
    statuses = [r["status"] for r in results]
    assert sorted(statuses) == ["already_issued", "ok"], f"Expected one ok and one already_issued, got {statuses}"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Exactly one voting_code row for this voter
            cur.execute("SELECT count(*) FROM voting_code WHERE voter_id = %s;", (voter_id,))
            assert cur.fetchone()[0] == 1
            # send_record has code_id set to the winning code
            ok_res = next(r for r in results if r["status"] == "ok")
            cur.execute("SELECT code_id::text, status FROM send_record WHERE batch_id = %s AND voter_id = %s;", (batch_id, voter_id))
            code_id, status = cur.fetchone()
            assert code_id == ok_res["code_id"]
            assert status == "pending"


def test_crash_recovery_preserves_one_message_per_voter_and_quota_accounting():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET daily_send_cap = 10;")

    # Start Batch 1 with 3 voters
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(3);")
            res1 = cur.fetchone()[0]
            assert res1["status"] == "ok"
            batch1_id = res1["batch_id"]
            voters = res1["voters"]
            v1, v2, v3 = voters[0]["voter_id"], voters[1]["voter_id"], voters[2]["voter_id"]

            # Voter 1: issued and sent
            h1 = compute_code_hmac("CODE1111AAAA", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch1_id, v1, h1))
            code1 = cur.fetchone()[0]["code_id"]
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch1_id, code1))

            # Voter 2: issued, but simulated crash during SMTP (stays pending)
            h2 = compute_code_hmac("CODE2222BBBB", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch1_id, v2, h2))
            code2 = cur.fetchone()[0]["code_id"]

            # Voter 3: unissued reservation (code_id IS NULL)

    # Simulate crash: process dies without calling sender_finish_batch.
    # Age the batch and records past 2 hours
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE send_batch
                SET started_at = clock_timestamp() - interval '3 hours'
                WHERE id = %s;
            """, (batch1_id,))
            cur.execute("""
                UPDATE voting_code
                SET issued_at = clock_timestamp() - interval '3 hours'
                WHERE id = %s;
            """, (code2,))

    # At this point, quota status shows: 1 sent (v1). V2 and V3 are stale (>2h), so excluded from quota!
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_quota_status();")
            qs = cur.fetchone()[0]
            assert qs["sent_last_24h"] == 1
            assert qs["remaining"] == 9

            # Next sender_start_batch cleans up crashed batch and records
            cur.execute("SELECT sender_start_batch(10);")
            res2 = cur.fetchone()[0]
            assert res2["status"] == "ok"
            batch2_id = res2["batch_id"]
            new_voter_ids = {v["voter_id"] for v in res2["voters"]}

            # v1 was sent in last 24h -> must NOT be selected (one-message-per-voter preserved)
            assert v1 not in new_voter_ids
            # v2 and v3 were not sent -> re-eligible and re-reserved in batch 2
            assert v2 in new_voter_ids
            assert v3 in new_voter_ids

    # Verify DB state of crashed batch 1
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, note FROM send_batch WHERE id = %s;", (batch1_id,))
            assert cur.fetchone() == ("failed", "stale_batch")

            cur.execute("SELECT status, failure_note FROM send_record WHERE batch_id = %s AND voter_id = %s;", (batch1_id, v1))
            assert cur.fetchone() == ("sent", None)

            cur.execute("SELECT status, failure_note FROM send_record WHERE batch_id = %s AND voter_id = %s;", (batch1_id, v2))
            assert cur.fetchone() == ("failed", "stale_pending")

            cur.execute("SELECT status, failure_note FROM send_record WHERE batch_id = %s AND voter_id = %s;", (batch1_id, v3))
            assert cur.fetchone() == ("failed", "stale_pending")

            # Code for v2 was voided
            cur.execute("SELECT state FROM voting_code WHERE id = %s;", (code2,))
            assert cur.fetchone()[0] == "void"
