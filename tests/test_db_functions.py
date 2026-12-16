import json
import pytest
import psycopg
from helpers import force_open_election
from app.config import Config
from app.security import (
    compute_code_hmac,
    generate_session_token,
    hash_token,
)

HMAC_KEY = b"k" * 32
OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"
DORMANT_URL = OWNER_URL
APP_ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


def reset_test_election():
    """Resets the voting_dev database using test seed data."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Set purge session variable to permit cleanup of append-only tables in test
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, choice, position, voter;
                DELETE FROM election;
            """)
            # Apply test seed
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def test_code_generation_and_issuance():
    reset_test_election()
    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Freeze roster first
            with psycopg.connect(OWNER_URL, autocommit=True) as owner_conn:
                with owner_conn.cursor() as owner_cur:
                    owner_cur.execute("UPDATE election SET roster_frozen = true, voter_count = 50;")

            # 1. Start batch
            cur.execute("SELECT sender_start_batch(10);")
            batch_res = cur.fetchone()[0]
            assert batch_res["status"] == "ok"
            assert len(batch_res["voters"]) == 10
            batch_id = batch_res["batch_id"]

            voter1 = batch_res["voters"][0]
            # 2. Generate code
            cur.execute("SELECT generate_voting_code();")
            raw_code = cur.fetchone()[0]
            assert len(raw_code) == 12

            hmac = compute_code_hmac(raw_code, HMAC_KEY)
            # 3. Issue code
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter1["voter_id"], hmac))
            issue_res = cur.fetchone()[0]
            assert issue_res["status"] == "ok"
            code_id = issue_res["code_id"]

            # 4. Mark sent
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, code_id))

            # 5. Finish batch
            cur.execute("SELECT sender_finish_batch(%s, 'completed', 'batch done');", (batch_id,))


def test_voter_login_flow():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _, tok_hash_a = generate_session_token()
            _, tok_hash_b = generate_session_token()

            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash_a))
            assert cur.fetchone()[0]["status"] == "ok"

            cur.execute("SELECT voter_login(%s, %s, %s);", (matric, b"x" * 32, tok_hash_b))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM voter_session WHERE token_hash = %s;", (tok_hash_a,))
            assert cur.fetchone()[0] == "void"
            cur.execute("SELECT state FROM voter_session WHERE token_hash = %s;", (tok_hash_b,))
            assert cur.fetchone()[0] == "active"

            cur.execute("UPDATE voter SET has_voted = true WHERE matric_number = %s;", (matric,))

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _, tok_hash_c = generate_session_token()
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash_c))
            assert cur.fetchone()[0] == {"status": "already_voted"}


def _canonical_matric_variants(matric):
    """Synthetic canonically equivalent spellings of an already canonical matric number."""
    import unicodedata

    fullwidth = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in matric)
    variants = [
        matric.lower(),
        "\u00a0" + matric + "\u00a0",  # no-break space
        "\u3000" + matric + "\u3000",  # ideographic space
        " \t" + matric + "\n ",
        fullwidth,
        "\u3000" + fullwidth.lower() + "\u00a0",
    ]
    for variant in variants:
        # Independent check that each variant really is canonically equivalent (NFKC, trim, upper).
        assert unicodedata.normalize("NFKC", variant).strip().upper() == matric, repr(variant)
    return variants


def test_voter_login_uses_canonical_matric_normalization():
    """T237: voter_login normalizes through internal_normalize_matric(), like roster import."""
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
            for variant in _canonical_matric_variants(matric):
                cur.execute("SELECT internal_normalize_matric(%s);", (variant,))
                assert cur.fetchone()[0] == matric, repr(variant)

    for variant in _canonical_matric_variants(matric):
        _, tok_hash = generate_session_token()
        with psycopg.connect(VOTER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_login(%s, NULL, %s);", (variant, tok_hash))
                result = cur.fetchone()[0]
                assert result["status"] == "ok", (repr(variant), result)
                cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
                assert cur.fetchone()[0]["status"] == "ok", repr(variant)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Every login resolved to the one stored voter; each new login voided the previous session.
            cur.execute(
                "SELECT count(*) FILTER (WHERE state = 'active'), count(DISTINCT voter_id) FROM voter_session;"
            )
            active, voters = cur.fetchone()
            assert (active, voters) == (1, 1)

    # Not equivalent: still the generic invalid result, and no session is created for it.
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _, tok_hash = generate_session_token()
            for bad in (matric + "X", matric[:-1], "\u00a0", "", matric.replace("/", "\\")):
                cur.execute("SELECT voter_login(%s, NULL, %s);", (bad, tok_hash))
                assert cur.fetchone()[0] == {"status": "invalid_credentials"}, repr(bad)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter_session WHERE state = 'active';")
            assert cur.fetchone()[0] == 1
            # Signature, grants and pinned search_path preserved.
            cur.execute(
                """
                SELECT pronargs, prosecdef, proconfig::text,
                       has_function_privilege('voter_app', oid, 'EXECUTE'),
                       has_function_privilege('admin_app', oid, 'EXECUTE'),
                       has_function_privilege('reporting', oid, 'EXECUTE'),
                       has_function_privilege('public', oid, 'EXECUTE')
                FROM pg_proc WHERE proname = 'voter_login';
                """
            )
            nargs, secdef, config, voter_ok, admin_ok, reporting_ok, public_ok = cur.fetchone()
            assert nargs == 3 and secdef
            assert "search_path=pg_catalog, public, pg_temp" in config
            assert (voter_ok, admin_ok, reporting_ok, public_ok) == (True, False, False, False)


def test_ballot_fetch_and_cast_vote():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number, name FROM voter ORDER BY matric_number LIMIT 1;")
            matric, voter_name = cur.fetchone()

    raw_tok, tok_hash = generate_session_token()

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
            login = cur.fetchone()[0]
            assert login["status"] == "ok"
            # T238: the login payload is nameless.
            assert voter_name not in str(login)

            # Fetch ballot
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]
            assert ballot["status"] == "ok"
            # T238: the voter's own registry name, on the valid voting path only.
            assert ballot["voter_name"] == voter_name == "Synthetic Voter 0001"
            assert len(ballot["positions"]) == 3
            assert voter_name not in str(ballot["positions"])

            # Cast valid vote
            vote_payload = [
                {"position_id": pos["id"], "choice_id": pos["choices"][0]["id"]}
                for pos in ballot["positions"]
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(vote_payload)))
            res = cur.fetchone()[0]
            assert res == "ok"

            # Check voter_confirmation
            cur.execute("SELECT voter_confirmation(%s);", (tok_hash,))
            conf = cur.fetchone()[0]
            assert conf == {"status": "ok", "voter_name": voter_name}


def test_cast_vote_reads_clock_after_lock():
    """Verify cast_vote reads clock_timestamp() after acquiring FOR SHARE lock on election."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT prosrc FROM pg_proc WHERE proname = 'cast_vote';
            """)
            src = cur.fetchone()[0]
            # Verify clock_timestamp() occurs after 'FOR SHARE' in cast_vote function body
            for_share_idx = src.find("FOR SHARE")
            assert for_share_idx != -1, "FOR SHARE lock not found in cast_vote"
            clock_idx = src.find("clock_timestamp()", for_share_idx)
            assert clock_idx != -1, "clock_timestamp() must be called after FOR SHARE election lock"


def test_sender_daily_cap_enforced_in_sender_issue_code():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET roster_frozen = true, daily_send_cap = 2;")
            cur.execute("SELECT id FROM voter LIMIT 3;")
            voter_ids = [row[0] for row in cur.fetchall()]

    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(5);")
            batch_id = cur.fetchone()[0]["batch_id"]

            # Issue 1st code
            hmac1 = compute_code_hmac("CODE11111111", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[0], hmac1))
            res1 = cur.fetchone()[0]
            assert res1["status"] == "ok"
            # It is pending (not sent yet)

            # Issue 2nd code
            hmac2 = compute_code_hmac("CODE22222222", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[1], hmac2))
            res2 = cur.fetchone()[0]
            assert res2["status"] == "ok"

            # Issue 3rd code: should fail with quota_exceeded because pending + sent = 2 = daily_send_cap
            hmac3 = compute_code_hmac("CODE33333333", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[2], hmac3))
            res3 = cur.fetchone()[0]
            assert res3["status"] == "quota_exceeded"


def test_concurrent_issuers_respect_daily_cap():
    import threading
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET roster_frozen = true, daily_send_cap = 1;")
            cur.execute("SELECT id FROM voter LIMIT 2;")
            voter_ids = [row[0] for row in cur.fetchall()]

    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(5);")
            batch_id = cur.fetchone()[0]["batch_id"]

    results = []
    def issue_worker(v_id, code_str):
        with psycopg.connect(DORMANT_URL, autocommit=True) as c:
            with c.cursor() as cur:
                h = compute_code_hmac(code_str, HMAC_KEY)
                cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, v_id, h))
                results.append(cur.fetchone()[0]["status"])

    t1 = threading.Thread(target=issue_worker, args=(voter_ids[0], "C11111111111"))
    t2 = threading.Thread(target=issue_worker, args=(voter_ids[1], "C22222222222"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(results) == ["ok", "quota_exceeded"]


def test_voter_login_generic_failure_and_election_gate():
    reset_test_election()
    # T222: results_audience is a draft setting; 'admin_only' keeps the closed answer polls_closed.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("UPDATE election SET results_audience = 'admin_only';")
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _, tok_hash = generate_session_token()

            cur.execute("SELECT voter_login('UNKNOWN/MATRIC', NULL, %s);", (tok_hash,))
            assert cur.fetchone()[0] == {"status": "polls_not_open"}

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _, tok_hash = generate_session_token()
            cur.execute("SELECT voter_login('UNKNOWN/MATRIC', NULL, %s);", (tok_hash,))
            assert cur.fetchone()[0] == {"status": "invalid_credentials"}

            cur.execute("SELECT voter_login(NULL, NULL, %s);", (tok_hash,))
            assert cur.fetchone()[0] == {"status": "invalid_credentials"}

            cur.execute("SELECT voter_login('RUN/2026/0001', NULL, NULL);")
            assert cur.fetchone()[0] == {"status": "invalid_credentials"}

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM security_event;")
            assert cur.fetchone()[0] == 0

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET status = 'closed';")

    # T222: closed with results_audience 'admin_only' keeps the polls_closed answer for every
    # input; closed with 'voters' creates a results session instead (see test_results_functions).
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            _, tok_hash = generate_session_token()
            cur.execute("SELECT voter_login('RUN/2026/0001', NULL, %s);", (tok_hash,))
            assert cur.fetchone()[0] == {"status": "polls_closed"}
            cur.execute("SELECT voter_login('UNKNOWN/MATRIC', NULL, %s);", (tok_hash,))
            assert cur.fetchone()[0] == {"status": "polls_closed"}


def test_dormant_code_functions_have_no_active_app_grant():
    reset_test_election()
    dormant = [
        ("admin_reset_daily_cap(bytea, integer)", (b"x" * 32, 1)),
        ("admin_request_send(bytea)", (b"x" * 32,)),
        ("admin_issue_helpdesk_code(bytea, text, bytea)", (b"x" * 32, "RUN/2026/0001", b"x" * 32)),
        ("admin_void_code(bytea, uuid, text)", (b"x" * 32, "00000000-0000-0000-0000-000000000000", "reason")),
        ("admin_sender_status(bytea)", (b"x" * 32,)),
        ("generate_voting_code()", ()),
        ("sender_start_batch(integer)", (1,)),
        ("sender_issue_code(uuid, uuid, bytea)", ("00000000-0000-0000-0000-000000000000", "00000000-0000-0000-0000-000000000000", b"x" * 32)),
        ("sender_mark_sent(uuid, uuid)", ("00000000-0000-0000-0000-000000000000", "00000000-0000-0000-0000-000000000000")),
        ("sender_mark_failed(uuid, uuid, text)", ("00000000-0000-0000-0000-000000000000", "00000000-0000-0000-0000-000000000000", "note")),
        ("sender_finish_batch(uuid, text, text)", ("00000000-0000-0000-0000-000000000000", "completed", "note")),
        ("sender_quota_status()", ()),
        ("sender_get_schedule()", ()),
        ("purge_expired_codes()", ()),
    ]
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for signature, _ in dormant:
                cur.execute(
                    "SELECT has_function_privilege('admin_app', %s, 'EXECUTE');",
                    (signature,),
                )
                assert cur.fetchone()[0] is False, signature
                cur.execute(
                    "SELECT has_function_privilege('voter_app', %s, 'EXECUTE');",
                    (signature,),
                )
                assert cur.fetchone()[0] is False, signature

    with psycopg.connect(APP_ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for signature, args in dormant:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    if args:
                        placeholders = ", ".join(["%s"] * len(args))
                        cur.execute(f"SELECT {signature.split('(')[0]}({placeholders});", args)
                    else:
                        cur.execute(f"SELECT {signature.split('(')[0]}();")
                conn.rollback()


def test_sender_mark_sent_increments_recipient_count_only_on_change():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET roster_frozen = true;")
            cur.execute("SELECT id FROM voter LIMIT 1;")
            voter_id = cur.fetchone()[0]

    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            batch_id = cur.fetchone()[0]["batch_id"]
            code_hmac = compute_code_hmac("CODE12345678", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, code_hmac))
            code_id = cur.fetchone()[0]["code_id"]

            # First mark_sent: changes pending -> sent, recipient_count should become 1
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, code_id))

            # Second mark_sent on already sent record (0 rows updated): recipient_count must remain 1
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, code_id))

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT recipient_count FROM send_batch WHERE id = %s;", (batch_id,))
            count = cur.fetchone()[0]
            assert count == 1, f"Expected recipient_count=1, got {count}"


def test_sender_finish_batch_validates_status_and_records_count():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET roster_frozen = true;")
            cur.execute("SELECT id FROM voter LIMIT 2;")
            voter_ids = [row[0] for row in cur.fetchall()]

    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(2);")
            batch_id = cur.fetchone()[0]["batch_id"]

            code_hmac1 = compute_code_hmac("CODE11112222", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[0], code_hmac1))
            code_id1 = cur.fetchone()[0]["code_id"]
            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, code_id1))

            # Directly update send_batch recipient_count to an incorrect value (e.g. 99)
            # to verify sender_finish_batch recalculates and records the actual count of sent records per contract
            with psycopg.connect(OWNER_URL, autocommit=True) as o_conn:
                with o_conn.cursor() as o_cur:
                    o_cur.execute("UPDATE send_batch SET recipient_count = 99 WHERE id = %s;", (batch_id,))

            # Calling with invalid status should return 'invalid_status'
            cur.execute("SELECT sender_finish_batch(%s, 'running', 'cannot finish as running');", (batch_id,))
            res_invalid = cur.fetchone()[0]
            assert res_invalid == "invalid_status"

            # Calling with valid status should succeed and record count of sent records
            cur.execute("SELECT sender_finish_batch(%s, 'completed', 'batch done');", (batch_id,))
            res_valid = cur.fetchone()[0]
            assert res_valid == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, recipient_count, finished_at, note FROM send_batch WHERE id = %s;", (batch_id,))
            status, recipient_count, finished_at, note = cur.fetchone()
            assert status == "completed"
            assert recipient_count == 1
            assert finished_at is not None
            assert note == "batch done"


def test_stale_pending_marked_failed_even_if_code_not_active():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET roster_frozen = true;")
            cur.execute("SELECT id FROM voter LIMIT 1;")
            voter_id = cur.fetchone()[0]

    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            batch_id = cur.fetchone()[0]["batch_id"]
            code_hmac = compute_code_hmac("CODE99998888", HMAC_KEY)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, code_hmac))
            res = cur.fetchone()[0]
            code_id = res["code_id"]
            send_record_id = res["send_record_id"]

    # Age the voting code and send_batch by 3 hours, and void the voting_code
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE voting_code
                SET issued_at = clock_timestamp() - interval '3 hours',
                    state = 'void'
                WHERE id = %s;
            """, (code_id,))
            cur.execute("""
                UPDATE send_batch
                SET started_at = clock_timestamp() - interval '3 hours'
                WHERE id = %s;
            """, (batch_id,))

    # Now run sender_start_batch which cleans up stale pending records
    with psycopg.connect(DORMANT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")

    # Verify the pending record was marked failed even though code was state='void'
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, failure_note FROM send_record WHERE id = %s;", (send_record_id,))
            status, note = cur.fetchone()
            assert status == "failed"
            assert note == "stale_pending"







# ---------------------------------------------------------------------------
# T215: optional candidate-image metadata in read models
# ---------------------------------------------------------------------------

IMAGE_DIGEST = "e" * 64
IMAGE_PATH = f"candidates/{IMAGE_DIGEST}.webp"


def set_first_candidate_image(cur):
    """Give the first President candidate an image while the ballot is still draft."""
    cur.execute("""
        UPDATE choice SET image_path = %s, image_sha256 = %s
        WHERE id = (
            SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
            WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1
        )
        RETURNING id;
    """, (IMAGE_PATH, IMAGE_DIGEST))
    return cur.fetchone()[0]




def test_voter_ballot_returns_optional_image_metadata_with_explicit_nulls():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            image_choice_id = set_first_candidate_image(cur)
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]

    raw_tok, tok_hash = generate_session_token()
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]
    assert ballot["status"] == "ok"
    seen = 0
    for position in ballot["positions"]:
        for choice in position["choices"]:
            assert set(choice) == {
                "id", "label", "is_abstain", "image_path", "image_sha256", "display_order"}
            if choice["id"] == str(image_choice_id):
                assert choice["image_path"] == IMAGE_PATH
                assert choice["image_sha256"] == IMAGE_DIGEST
                seen += 1
            else:
                assert choice["image_path"] is None and choice["image_sha256"] is None
    assert seen == 1
    assert "http" not in json.dumps(ballot)


def test_t238_voter_name_is_returned_only_on_own_valid_paths():
    """T238: voter_name appears in voter_ballot (valid voting session) and voter_confirmation
    (completed session) only, and every other voter-app payload stays nameless."""
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number, name FROM voter ORDER BY matric_number LIMIT 2;")
            (m1, n1), (m2, n2) = cur.fetchall()
            assert n1 != n2

    _, unknown_hash = generate_session_token()
    _, h1 = generate_session_token()
    _, h2 = generate_session_token()
    names = (n1, n2)

    def nameless(payload):
        return not any(n in str(payload) for n in names)

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Draft: login refused with a nameless status; no session exists for the ballot.
            cur.execute("SELECT voter_login(%s, NULL, %s);", (m1, h1))
            assert nameless(cur.fetchone()[0])
            cur.execute("SELECT voter_login(%s, NULL, %s);", ("NO/SUCH/9999", unknown_hash))
            assert nameless(cur.fetchone()[0])
            cur.execute("SELECT voter_ballot(%s);", (unknown_hash,))
            res = cur.fetchone()[0]
            assert res == {"status": "invalid_session"}
            cur.execute("SELECT voter_confirmation(%s);", (unknown_hash,))
            assert cur.fetchone()[0] == {"status": "invalid_session"}
            cur.execute("SELECT public_election_info();")
            assert nameless(cur.fetchone()[0])

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (m1, h1))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT voter_login(%s, NULL, %s);", (m2, h2))
            assert cur.fetchone()[0]["status"] == "ok"
            # Each session sees only its own voter's name.
            cur.execute("SELECT voter_ballot(%s);", (h1,))
            b1 = cur.fetchone()[0]
            cur.execute("SELECT voter_ballot(%s);", (h2,))
            b2 = cur.fetchone()[0]
            assert (b1["voter_name"], b2["voter_name"]) == (n1, n2)
            # An active (not completed) session has no confirmation and no name.
            cur.execute("SELECT voter_confirmation(%s);", (h1,))
            assert cur.fetchone()[0] == {"status": "invalid_session"}

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter SET has_voted = true WHERE matric_number = %s;", (m2,))

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Already voted: the login payload is nameless.
            cur.execute("SELECT voter_login(%s, NULL, %s);", (m2, generate_session_token()[1]))
            res = cur.fetchone()[0]
            assert res["status"] == "already_voted"
            assert nameless(res)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")

    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Closed: the ballot path refuses without a name.
            cur.execute("SELECT voter_ballot(%s);", (h1,))
            assert nameless(cur.fetchone()[0])
            cur.execute("SELECT public_election_info();")
            assert nameless(cur.fetchone()[0])


def test_t240_voter_ballot_returns_optional_group_and_nothing_else_new():
    reset_test_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]

    _, tok_hash = generate_session_token()
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]
    positions = ballot["positions"]
    assert [p.get("group") for p in positions] == [None, 1, 1]
    assert "group" not in positions[0]
    for position in positions:
        assert set(position) - {"group"} == {"id", "title", "display_order", "choices"}
