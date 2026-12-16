import json
import os
import pytest
import psycopg
from helpers import force_open_election, force_close_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def reset_dev_db():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session, choice, position, voter;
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


def test_permanent_results_archive_immutability_and_post_purge_reporting():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            force_close_election(cur)
            cur.execute("SELECT id FROM election LIMIT 1;")
            election_id = cur.fetchone()[0]

    admin_token = start_admin(step_up=True)

    # 1. Certify results inside an uncommitted transaction so snapshots are isolated
    valid_hash_t = "a" * 64
    valid_hash_r = "b" * 64
    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Insert snapshots directly to test immutability and post-purge fallback
            cur.execute("""
                INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{"status": "ok", "registered": 50, "positions": []}'::jsonb, %s, 'chairman');
            """, (election_id, valid_hash_t))
            cur.execute("""
                INSERT INTO reconciliation_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{"status": "ok", "registered": 50}'::jsonb, %s, 'chairman');
            """, (election_id, valid_hash_r))

            # 2. Verify immutable even for owner (cannot UPDATE, DELETE, TRUNCATE)
            for table in ("tally_snapshot", "reconciliation_snapshot"):
                cur.execute("SAVEPOINT snap_guard;")
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    cur.execute(f"UPDATE {table} SET certified_by = 'rogue';")
                cur.execute("ROLLBACK TO SAVEPOINT snap_guard;")

                cur.execute("SAVEPOINT snap_guard;")
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    cur.execute(f"DELETE FROM {table};")
                cur.execute("ROLLBACK TO SAVEPOINT snap_guard;")

                cur.execute("SAVEPOINT snap_guard;")
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    cur.execute(f"TRUNCATE {table};")
                cur.execute("ROLLBACK TO SAVEPOINT snap_guard;")

            # 3. Simulate identifying data purge within this transaction
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("DELETE FROM voter;")
            cur.execute("DELETE FROM selection;")

            # 4. Verify post-purge reporting functions refuse inside writing transaction
            tally = cur.execute("SELECT get_tally();").fetchone()[0]
            assert tally["status"] == "refused_writing_transaction"

            recon = cur.execute("SELECT get_reconciliation();").fetchone()[0]
            assert recon["status"] == "refused_writing_transaction"

            results = cur.execute("SELECT reporting_results();").fetchone()[0]
            assert results["status"] == "refused_writing_transaction"

            # 5. Verify internal_get_permanent_archive returns complete archive
            archive = cur.execute("SELECT internal_get_permanent_archive(%s);", (election_id,)).fetchone()[0]
            assert archive["status"] == "complete"
            assert archive["tally"]["registered"] == 50
            assert archive["reconciliation"]["registered"] == 50

            # Rollback to avoid leaving committed snapshots that block election DELETE in other tests
            conn.rollback()

    # 6. Verify when there is no archive, internal_get_permanent_archive returns incomplete
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            archive = cur.execute("SELECT internal_get_permanent_archive(%s);", (election_id,)).fetchone()[0]
            assert archive["status"] == "incomplete"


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


def test_certified_snapshot_keeps_image_metadata_in_permanent_archive():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            image_choice_id = set_first_candidate_image(cur)
            force_open_election(cur)
            force_close_election(cur)
    token = start_admin(step_up=True)

    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT election_id FROM tally_snapshot;")
            election_id = cur.fetchone()[0]
            archive = cur.execute(
                "SELECT internal_get_permanent_archive(%s);", (election_id,)).fetchone()[0]
            assert archive["status"] == "complete"
            assert_choice_image_metadata(
                archive["tally"]["positions"], image_choice_id, "choice_id")
            payload = cur.execute("SELECT payload FROM tally_snapshot;").fetchone()[0]
            assert archive["tally"] == payload
        conn.rollback()
