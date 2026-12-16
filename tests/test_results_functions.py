import json
import os
import psycopg
import pytest
from tests.helpers import force_open_election, force_close_election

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


def test_tally_and_reconciliation_gated_until_closed():
    reset_election()
    admin_token = start_admin(step_up=False)

    # 1. In draft
    # T218: voter_app no longer holds get_tally (voters read closed results through
    # voter_results, T222); the closed-only gate is exercised through admin_app.
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT get_tally();")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            assert cur.fetchone()[0]["status"] == "not_closed"

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (admin_token,))
            assert cur.fetchone()[0]["status"] == "not_open"

    # 2. In open
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    # T218: voter_app no longer holds get_tally (voters read closed results through
    # voter_results, T222); the closed-only gate is exercised through admin_app.
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT get_tally();")

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            assert cur.fetchone()[0]["status"] == "not_closed"

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "not_closed"
            cur.execute("SELECT admin_live_tally(%s);", (admin_token,))
            live = cur.fetchone()[0]
            assert live["status"] == "ok"
            assert len(live["positions"]) == 3
            assert "registered" not in live
            assert "voted" not in live

    # 3. In closed
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert "positions" in res
            assert res["registered"] == 50
            assert res["voted"] == 0

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["registered"] == 50
            assert res["voted"] == 0
            assert res["ballot_rows_per_position_equal_voted"] is True
            assert res["no_invalid_choice"] is True
            assert "voter" not in str(res).lower() or "initial_voter_count" in str(res)


def test_tally_and_reconciliation_refuse_inside_writing_transaction():
    reset_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            force_close_election(cur)

    # In a transaction where an ID is assigned (e.g. temporary write)
    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_current_xact_id();")  # Forces xid assignment
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
            cur.execute("SELECT get_reconciliation();")
            assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
        conn.rollback()


def test_admin_live_tally_is_read_only_and_get_tally_stays_closed_only():
    reset_election()
    token = start_admin(step_up=False)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute(
                """
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id,
                       p.id,
                       (
                           SELECT c.id
                           FROM choice c
                           WHERE c.position_id = p.id
                           ORDER BY c.display_order, c.id
                           LIMIT 1
                       )
                FROM position p
                ORDER BY p.display_order, p.id;
                """
            )
            cur.execute(
                """
                SELECT (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM tally_snapshot),
                       (SELECT count(*) FROM reconciliation_snapshot);
                """
            )
            before_counts = cur.fetchone()

    with psycopg.connect(ADMIN_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            live = cur.fetchone()[0]
            assert set(live) == {"status", "positions"}
            assert live["status"] == "ok"
            assert sum(
                choice["votes"]
                for position in live["positions"]
                for choice in position["choices"]
            ) == len(live["positions"])
            cur.execute("SELECT pg_current_xact_id_if_assigned();")
            assert cur.fetchone()[0] is None

            cur.execute("SELECT admin_live_tally(%s);", (b"invalid" * 4,))
            assert cur.fetchone()[0]["status"] == "invalid_session"
            cur.execute("SELECT pg_current_xact_id_if_assigned();")
            assert cur.fetchone()[0] is None
        conn.rollback()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "not_closed"

    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE tally_write_guard (id integer);")
            cur.execute("INSERT INTO tally_write_guard VALUES (1);")
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
        conn.rollback()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM tally_snapshot),
                       (SELECT count(*) FROM reconciliation_snapshot);
                """
            )
            assert cur.fetchone() == before_counts
            force_close_election(cur)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_open"
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "ok"


def test_reconciliation_addendum_access():
    reset_election()
    token = start_admin(step_up=True)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            force_close_election(cur)
            # Insert a sample addendum
            cur.execute("""
                INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
                VALUES (
                    (SELECT id FROM election LIMIT 1),
                    '{"additions": [{"matric": "RUN/2026/0001", "ref": "Reg/01"}]}'::jsonb,
                    'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
                );
            """)

    # Accessible by admin_app
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation_addendum(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert "payload" in res
            assert res["payload"]["additions"][0]["matric"] == "RUN/2026/0001"

    # Inaccessible by reporting (dormant, T218) or voter_app: no EXECUTE privilege
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for role in ("reporting", "voter_app"):
                cur.execute(
                    "SELECT has_function_privilege(%s, 'get_reconciliation_addendum(bytea)', 'EXECUTE');",
                    (role,),
                )
                assert cur.fetchone()[0] is False, role


def test_certify_results_creates_immutable_snapshots():
    reset_election()
    token = start_admin(step_up=True)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            force_close_election(cur)

    # Certify results via schema_owner inside an uncommitted transaction so snapshots do not lock
    # the test database fixture for other tests.
    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["tally_hash"] is not None
            assert res["reconciliation_hash"] is not None

            # Second certification returns already_certified
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_certified"

            # Verify snapshots exist inside the transaction
            cur.execute("SELECT count(*) FROM tally_snapshot;")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM reconciliation_snapshot;")
            assert cur.fetchone()[0] == 1

            # Verify append-only guards trigger
            cur.execute("SAVEPOINT guard_test;")
            with pytest.raises(psycopg.errors.RaiseException, match="permanent snapshots are append-only"):
                cur.execute("DELETE FROM tally_snapshot;")
            cur.execute("ROLLBACK TO SAVEPOINT guard_test;")

            cur.execute("SAVEPOINT guard_test;")
            with pytest.raises(psycopg.errors.RaiseException, match="permanent snapshots are append-only"):
                cur.execute("DELETE FROM reconciliation_snapshot;")
            cur.execute("ROLLBACK TO SAVEPOINT guard_test;")

        conn.rollback()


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


def assert_choice_image_metadata(positions, image_choice_id, id_key):
    seen = 0
    for position in positions:
        for choice in position["choices"]:
            assert "image_path" in choice and "image_sha256" in choice
            if choice[id_key] == str(image_choice_id):
                assert choice["image_path"] == IMAGE_PATH
                assert choice["image_sha256"] == IMAGE_DIGEST
                seen += 1
            else:
                assert choice["image_path"] is None
                assert choice["image_sha256"] is None
            # Same-origin relative metadata only: no URL, Abstain or percentage.
            assert not any(key in choice for key in ("url", "image_url", "percent", "percentage"))
            # T225: the active tally is candidate-only; no Abstain key at all.
            assert "is_abstain" not in choice
    assert seen == 1


def test_live_closed_and_certified_tallies_carry_image_metadata():
    reset_election()
    token = start_admin(step_up=True)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            image_choice_id = set_first_candidate_image(cur)
            force_open_election(cur)
            cur.execute("""
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id, p.id,
                       (SELECT c.id FROM choice c WHERE c.position_id = p.id
                        ORDER BY c.display_order LIMIT 1)
                FROM position p;
            """)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (token,))
            live = cur.fetchone()[0]
    assert live["status"] == "ok"
    assert_choice_image_metadata(live["positions"], image_choice_id, "choice_id")
    assert "http" not in json.dumps(live)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            closed = cur.fetchone()[0]
    assert closed["status"] == "ok"
    assert_choice_image_metadata(closed["positions"], image_choice_id, "choice_id")
    # Counts are unchanged by the metadata.
    assert sum(c["votes"] for p in closed["positions"] for c in p["choices"]) == len(closed["positions"])

    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT payload FROM tally_snapshot;")
            payload = cur.fetchone()[0]
        conn.rollback()
    assert_choice_image_metadata(payload["positions"], image_choice_id, "choice_id")
    assert "http" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# T222: voter_results, results-mode sessions and the audience gate
# ---------------------------------------------------------------------------

import hashlib  # noqa: E402

RESULTS_KEYS = {"status", "positions"}
CHOICE_KEYS = {"choice_id", "label", "image_path", "image_sha256", "display_order", "votes"}
POSITION_KEYS = {"position_id", "title", "display_order", "choices"}
FORBIDDEN_RESULT_WORDS = (
    "registered", "voted", "turnout", "percent", "abstain", "reconcil", "matric", "email",
)


def _hash(raw):
    return hashlib.sha256(raw).digest()


def _login(matric, raw=None):
    raw = raw or os.urandom(32)
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, _hash(raw)))
            return cur.fetchone()[0], _hash(raw)


def _voter_results(token_hash):
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_results(%s);", (token_hash,))
            return cur.fetchone()[0]


def _open_with_votes(audience="voters", image=True):
    reset_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET results_audience = %s;", (audience,))
            image_choice_id = set_first_candidate_image(cur) if image else None
            force_open_election(cur)
            cur.execute("""
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id, p.id,
                       (SELECT c.id FROM choice c WHERE c.position_id = p.id
                        ORDER BY c.display_order LIMIT 1)
                FROM position p;
            """)
            cur.execute("UPDATE voter SET has_voted = true WHERE matric_number = 'RUN/2026/0002';")
    return image_choice_id


def _close():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur)


def test_voter_app_gets_voter_results_and_no_other_results_function():
    reset_election()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public'
                  AND has_function_privilege('voter_app', p.oid, 'EXECUTE')
                  AND (p.proname ILIKE '%tally%' OR p.proname ILIKE '%result%'
                       OR p.proname ILIKE '%turnout%' OR p.proname ILIKE '%reconcil%')
            """)
            assert {r[0] for r in cur.fetchall()} == {"voter_results"}
            for role in ("admin_app", "reporting", "close_role"):
                assert cur.execute(
                    "SELECT has_function_privilege(%s, 'voter_results(bytea)', 'EXECUTE');", (role,)
                ).fetchone()[0] is False, role
            assert cur.execute(
                "SELECT has_function_privilege('public', 'voter_results(bytea)', 'EXECUTE');"
            ).fetchone()[0] is False


def test_voter_results_allowed_case_is_count_only_and_image_aware():
    image_choice_id = _open_with_votes("voters")
    # While open: a voter login is a voting session and voter_results refuses it.
    login, voting_hash = _login("RUN/2026/0001")
    assert login["status"] == "ok" and login["mode"] == "voting"
    assert _voter_results(voting_hash)["status"] == "invalid_session"
    _close()

    login, results_hash = _login("RUN/2026/0003")
    assert login["status"] == "ok" and login["mode"] == "results"
    res = _voter_results(results_hash)
    assert set(res) == RESULTS_KEYS and res["status"] == "ok"
    assert res["positions"]
    seen_image = 0
    for position in res["positions"]:
        assert set(position) == POSITION_KEYS
        for choice in position["choices"]:
            assert set(choice) == CHOICE_KEYS
            if choice["choice_id"] == str(image_choice_id):
                seen_image += 1
                assert choice["image_path"] and len(choice["image_sha256"]) == 64
    assert seen_image == 1
    assert sum(c["votes"] for p in res["positions"] for c in p["choices"]) == len(res["positions"])
    text = json.dumps(res).lower()
    for word in FORBIDDEN_RESULT_WORDS:
        assert word not in text, word
    assert "http" not in text

    # Same counts as the admin closed tally.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_compute_tally((SELECT id FROM election));")
            full = cur.fetchone()[0]
    assert [[(c["choice_id"], c["votes"]) for c in p["choices"]] for p in res["positions"]] == \
        [[(c["choice_id"], c["votes"]) for c in p["choices"]] for p in full["positions"]]


def _plant_results_session(matric):
    planted = _hash(os.urandom(32))
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO voter_session (voter_id, token_hash, state, mode, expires_at)
                SELECT id, %s, 'active', 'results', clock_timestamp() + interval '5 minutes'
                FROM voter WHERE matric_number = %s;
            """, (planted, matric))
    return planted


def test_voter_results_refusals_while_open_and_for_bad_sessions():
    _open_with_votes("voters", image=False)
    assert _voter_results(_hash(os.urandom(32)))["status"] == "invalid_session"
    login, voting_hash = _login("RUN/2026/0001")
    assert login["mode"] == "voting"
    assert _voter_results(voting_hash)["status"] == "invalid_session"
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_results(NULL);")
            assert cur.fetchone()[0]["status"] == "invalid_session"
    # A results-mode session planted while polls are still open gets not_closed.
    planted = _plant_results_session("RUN/2026/0004")
    assert _voter_results(planted)["status"] == "not_closed"
    # While open, a login never produces a results session.
    login, _ = _login("RUN/2026/0003")
    assert login["mode"] == "voting"


def test_voter_results_refused_when_audience_is_admin_only():
    _open_with_votes("admin_only", image=False)
    planted = _plant_results_session("RUN/2026/0004")
    _close()
    # No results session is created; unknown, known and empty input get the same answer.
    answers = [_login(m)[0] for m in ("RUN/2026/0003", "NOPE/0000/0000", "")]
    assert answers == [{"status": "polls_closed"}] * 3
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter_session WHERE mode = 'results';")
            assert cur.fetchone()[0] == 1  # only the planted one
    # Even a results session that exists is refused by the function itself.
    assert _voter_results(planted)["status"] == "audience_refused"


def test_voter_results_expired_voided_and_replaced_sessions_refuse():
    _open_with_votes("voters", image=False)
    _close()
    login, results_hash = _login("RUN/2026/0005")
    assert login["mode"] == "results"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter_session SET expires_at = clock_timestamp() - interval '1 second' "
                        "WHERE token_hash = %s;", (results_hash,))
    assert _voter_results(results_hash)["status"] == "invalid_session"
    _, second_hash = _login("RUN/2026/0005")
    assert _voter_results(second_hash)["status"] == "ok"
    _login("RUN/2026/0005")  # a newer login voids the previous results session
    assert _voter_results(second_hash)["status"] == "invalid_session"
    # voter_logout ends a results session too.
    _, third_hash = _login("RUN/2026/0005")
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_logout(%s);", (third_hash,))
    assert _voter_results(third_hash)["status"] == "invalid_session"


def test_voter_results_refuses_inside_writing_transaction():
    _open_with_votes("voters", image=False)
    _close()
    login, results_hash = _login("RUN/2026/0003")
    assert login["mode"] == "results"
    with psycopg.connect(VOTER_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login('RUN/2026/0006', NULL, %s);", (_hash(os.urandom(32)),))
            cur.execute("SELECT voter_results(%s);", (results_hash,))
            assert cur.fetchone()[0] == {"status": "refused_writing_transaction"}
        conn.rollback()


def test_results_session_cannot_fetch_a_ballot_or_vote():
    _open_with_votes("voters", image=False)
    # Mode guard on its own: a results-mode session planted while polls are open is refused by
    # voter_ballot and cast_vote, and no selection or voted flag changes.
    planted = _hash(os.urandom(32))
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO voter_session (voter_id, token_hash, state, mode, expires_at)
                SELECT id, %s, 'active', 'results', clock_timestamp() + interval '5 minutes'
                FROM voter WHERE matric_number = 'RUN/2026/0004';
            """, (planted,))
            cur.execute("SELECT count(*) FROM selection;")
            selections_before = cur.fetchone()[0]
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (planted,))
            assert cur.fetchone()[0] == {"status": "invalid_session"}
            cur.execute("SELECT cast_vote(%s, '[]'::jsonb);", (planted,))
            assert cur.fetchone()[0] == "invalid_session"
            cur.execute("SELECT voter_confirmation(%s);", (planted,))
            assert cur.fetchone()[0] == {"status": "invalid_session"}
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM selection;")
            assert cur.fetchone()[0] == selections_before
            cur.execute("SELECT has_voted FROM voter WHERE matric_number = 'RUN/2026/0004';")
            assert cur.fetchone()[0] is False

    # After close a real results session is refused by both as well.
    _close()
    login, results_hash = _login("RUN/2026/0004")
    assert login["mode"] == "results"
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (results_hash,))
            assert cur.fetchone()[0]["status"] == "invalid_session"
            cur.execute("SELECT cast_vote(%s, '[]'::jsonb);", (results_hash,))
            assert cur.fetchone()[0] in ("invalid_session", "polls_closed")


def test_existing_voter_may_log_in_for_results_even_after_voting():
    _open_with_votes("voters", image=False)
    _close()
    # RUN/2026/0002 voted; results login is not blocked by has_voted and lists no name.
    login, results_hash = _login("RUN/2026/0002")
    assert login["status"] == "ok" and login["mode"] == "results"
    assert "name" not in json.dumps(login).lower()
    assert _voter_results(results_hash)["status"] == "ok"


# ---------------------------------------------------------------------------
# T225: candidate-only closed tally and active redacted reconciliation
# ---------------------------------------------------------------------------

TALLY_KEYS = {"status", "positions", "registered", "initial_registered", "voted"}
TALLY_CHOICE_KEYS = CHOICE_KEYS | {"choice_id"}
# Reconciliation values retired with the dormant code / sender / help-desk / observer
# surfaces and the hardcoded attestation. None may reappear in the active payload.
RETIRED_RECON_KEYS = {
    "codes_issued_total", "codes_issued_email", "codes_issued_helpdesk", "codes_used",
    "codes_void", "codes_active", "send_records_sent", "send_records_failed",
    "review_attestation",
}
FORBIDDEN_RECON_WORDS = ("abstain", "code", "send", "help", "observer", "delivery", "paper")
RECON_ASSERTIONS = (
    "ballot_rows_per_position_equal_voted", "no_duplicate_ballot_rows", "no_invalid_choice",
    "voted_not_exceeding_registered", "published_closes_at_equals_close",
    "published_window_equals_close", "derived_grace_equals_session_window",
    "closed_at_or_after_t_plus_session", "additions_count_matches_actions",
    "additions_hash_matches_recomputed",
)


def _closed_tally_and_recon():
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            tally = cur.fetchone()[0]
            cur.execute("SELECT get_reconciliation();")
            recon = cur.fetchone()[0]
    return tally, recon


def test_closed_tally_is_candidate_only_and_image_aware():
    image_choice_id = _open_with_votes("voters")
    _close()
    tally, _ = _closed_tally_and_recon()
    assert set(tally) == TALLY_KEYS and tally["status"] == "ok"
    assert tally["voted"] == 1
    assert tally["positions"]
    for position in tally["positions"]:
        assert set(position) == POSITION_KEYS
        assert position["choices"]
        for choice in position["choices"]:
            assert set(choice) == TALLY_CHOICE_KEYS
    assert "abstain" not in json.dumps(tally).lower()
    assert_choice_image_metadata(tally["positions"], image_choice_id, "choice_id")
    # One ballot: the first candidate of every position holds the single vote.
    assert sum(c["votes"] for p in tally["positions"] for c in p["choices"]) == len(tally["positions"])


def test_active_reconciliation_has_per_position_counts_and_no_retired_values():
    _open_with_votes("voters", image=False)
    start_admin(step_up=True)
    _close()
    _, recon = _closed_tally_and_recon()
    assert recon["status"] == "ok"
    assert not (RETIRED_RECON_KEYS & set(recon))
    assert not any(word in key for key in recon for word in FORBIDDEN_RECON_WORDS), sorted(recon)

    assert recon["voted"] == 1 and recon["registered"] == 50
    assert len(recon["positions"]) == 3
    for position in recon["positions"]:
        assert set(position) == {"position_id", "title", "display_order", "ballot_rows", "equals_voted"}
        assert position["ballot_rows"] == recon["voted"]
        assert position["equals_voted"] is True
    assert recon["duplicate_ballot_rows_found"] == 0
    for name in RECON_ASSERTIONS:
        assert isinstance(recon[name], bool), name

    access = recon["admin_access"]
    assert set(access) == {"sessions_started", "step_up_sessions", "actions_by_actor", "actions_by_type"}
    assert access["sessions_started"] >= 1 and access["step_up_sessions"] >= 1
    assert recon["admin_actions_count"] == sum(access["actions_by_type"].values())
    assert recon["admin_actions_count"] == sum(access["actions_by_actor"].values())

    # The discrepancy list is exactly the false assertions, by name.
    failed = sorted(name for name in RECON_ASSERTIONS if recon[name] is not True)
    assert recon["discrepancies"] == failed
    assert recon["discrepancy_count"] == len(failed)

    # Non-identifying: no matric, email or voter id from the roster.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number, email, id::text FROM voter;")
            rows = cur.fetchall()
    text = json.dumps(recon)
    for matric, email, voter_id in rows:
        assert matric not in text and voter_id not in text
        if email:
            assert email not in text


def test_reconciliation_flags_duplicate_ballot_rows_as_discrepancies():
    _open_with_votes("voters", image=False)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # One extra ballot row in one position only: more rows than voted voters.
            cur.execute("""
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id, p.id,
                       (SELECT c.id FROM choice c WHERE c.position_id = p.id
                        ORDER BY c.display_order LIMIT 1)
                FROM position p ORDER BY p.display_order LIMIT 1;
            """)
    _close()
    _, recon = _closed_tally_and_recon()
    assert recon["duplicate_ballot_rows_found"] == 1
    assert recon["ballot_rows_per_position_equal_voted"] is False
    assert recon["no_duplicate_ballot_rows"] is False
    assert [p["equals_voted"] for p in recon["positions"]].count(False) == 1
    assert {"ballot_rows_per_position_equal_voted", "no_duplicate_ballot_rows"} <= set(recon["discrepancies"])
    assert recon["discrepancy_count"] == len(recon["discrepancies"])


def test_certify_records_computed_chairman_attestation_in_snapshot():
    _open_with_votes("voters", image=False)
    token = start_admin(step_up=True)
    _close()
    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT payload, payload_hash FROM reconciliation_snapshot;")
            payload, payload_hash = cur.fetchone()
            cur.execute("SELECT payload FROM tally_snapshot;")
            tally_payload = cur.fetchone()[0]
        conn.rollback()
    attestation = payload["review_attestation"]
    assert set(attestation) == {"attested_by", "outcome", "discrepancy_count", "discrepancies"}
    assert attestation["attested_by"] == "chairman"
    assert attestation["discrepancy_count"] == payload["discrepancy_count"] == len(payload["discrepancies"])
    assert attestation["discrepancies"] == payload["discrepancies"]
    expected = "no_discrepancy" if payload["discrepancy_count"] == 0 else "discrepancies_noted"
    assert attestation["outcome"] == expected
    # force-closed fixtures close before T plus the session window: attested honestly, not 'verified'.
    assert "closed_at_or_after_t_plus_session" in payload["discrepancies"]
    assert attestation["outcome"] == "discrepancies_noted"
    assert not (RETIRED_RECON_KEYS - {"review_attestation"}) & set(payload)
    assert "is_abstain" not in json.dumps(tally_payload)
    assert "matric" not in json.dumps(payload).lower()
