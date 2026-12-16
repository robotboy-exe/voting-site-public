import psycopg
import pytest

from helpers import force_open_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
HASH_D = "d" * 64


def reset_election():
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


def freeze_roster():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE election
                SET roster_frozen = true,
                    roster_hash = %s,
                    initial_voter_count = 50,
                    voter_count = 50,
                    frozen_at = clock_timestamp();
            """, (HASH_A,))


def open_election():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)


def test_opened_at_is_removed_and_freezes_are_one_way():
    reset_election()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("UPDATE election SET roster_hash = 'not-a-hash';")

    freeze_roster()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT count(*) FROM information_schema.columns
                WHERE table_name = 'election' AND column_name = 'opened_at';
            """)
            assert cur.fetchone()[0] == 0

            with pytest.raises(psycopg.errors.RaiseException, match="roster_frozen cannot be cleared"):
                cur.execute("UPDATE election SET roster_frozen = false;")

            cur.execute("""
                UPDATE election
                SET ballot_frozen = true,
                    ballot_hash = %s,
                    frozen_ballot_at = clock_timestamp();
            """, (HASH_B,))
            with pytest.raises(psycopg.errors.RaiseException, match="ballot_frozen cannot be cleared"):
                cur.execute("UPDATE election SET ballot_frozen = false;")

            with pytest.raises(psycopg.errors.RaiseException, match="roster_hash is immutable"):
                cur.execute("UPDATE election SET roster_hash = %s;", (HASH_C,))
            with pytest.raises(psycopg.errors.RaiseException, match="ballot_hash is immutable"):
                cur.execute("UPDATE election SET ballot_hash = %s;", (HASH_C,))
            with pytest.raises(psycopg.errors.RaiseException, match="frozen_at is immutable"):
                cur.execute("UPDATE election SET frozen_at = clock_timestamp();")
            with pytest.raises(psycopg.errors.RaiseException, match="frozen_ballot_at is immutable"):
                cur.execute("UPDATE election SET frozen_ballot_at = clock_timestamp();")
            with pytest.raises(psycopg.errors.RaiseException, match="initial_voter_count is immutable"):
                cur.execute("UPDATE election SET initial_voter_count = 49;")


def test_roster_additions_hash_is_close_only_and_immutable():
    reset_election()
    open_election()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException, match="can only be set by close"):
                cur.execute("UPDATE election SET roster_additions_hash = %s;", (HASH_D,))

            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("UPDATE election SET roster_additions_hash = 'ABC';")

            cur.execute("UPDATE election SET roster_additions_hash = %s;", (HASH_D,))

            with pytest.raises(psycopg.errors.RaiseException, match="roster_additions_hash is immutable"):
                cur.execute("UPDATE election SET roster_additions_hash = %s;", (HASH_A,))
            with pytest.raises(psycopg.errors.RaiseException, match="roster_additions_hash is immutable"):
                cur.execute("UPDATE election SET roster_additions_hash = NULL;")


def test_voter_count_increases_only_by_one_through_add_flag():
    reset_election()
    freeze_roster()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.RaiseException, match="exactly one"):
                cur.execute("UPDATE election SET voter_count = 49;")
            with pytest.raises(psycopg.errors.RaiseException, match="exactly one"):
                cur.execute("UPDATE election SET voter_count = 52;")
            with pytest.raises(psycopg.errors.RaiseException, match="admin_add_voter"):
                cur.execute("UPDATE election SET voter_count = 51;")

            cur.execute("SET voting.voter_addition = 'active';")
            cur.execute("UPDATE election SET voter_count = 51;")
            cur.execute("SELECT voter_count FROM election;")
            assert cur.fetchone()[0] == 51

            with pytest.raises(psycopg.errors.RaiseException, match="exactly one"):
                cur.execute("UPDATE election SET voter_count = 53;")


def test_voter_identity_name_email_and_retention_guards():
    reset_election()
    freeze_roster()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM voter ORDER BY matric_number LIMIT 1;")
            voter_id = cur.fetchone()[0]

            with pytest.raises(psycopg.errors.RaiseException, match="email is immutable"):
                cur.execute("UPDATE voter SET email = 'changed@example.edu' WHERE id = %s;", (voter_id,))

            with pytest.raises(psycopg.errors.RaiseException, match="owner retention path"):
                cur.execute("DELETE FROM voter WHERE id = %s;", (voter_id,))

            with pytest.raises(psycopg.errors.RaiseException, match="individually after roster freeze"):
                cur.execute("""
                    INSERT INTO voter (matric_number, name)
                    VALUES ('RUN/2026/9999', 'Synthetic Late');
                """)

            cur.execute("SET voting.voter_addition = 'active';")
            cur.execute("""
                INSERT INTO voter (matric_number, name)
                VALUES ('RUN/2026/9999', 'Synthetic Late');
            """)

            # T238: name is immutable after freeze; a NULL email is neither fillable nor
            # clearable (null-safe).
            with pytest.raises(psycopg.errors.RaiseException, match="name is immutable"):
                cur.execute("UPDATE voter SET name = 'Renamed' WHERE id = %s;", (voter_id,))
            with pytest.raises(psycopg.errors.RaiseException, match="email is immutable"):
                cur.execute("UPDATE voter SET email = 'late@example.edu' WHERE matric_number = 'RUN/2026/9999';")

            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("DELETE FROM voter WHERE id = %s;", (voter_id,))
            cur.execute("SELECT count(*) FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] == 0


def test_position_and_choice_guards_follow_ballot_freeze():
    reset_election()
    freeze_roster()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM position ORDER BY display_order LIMIT 1;")
            position_id = cur.fetchone()[0]

            cur.execute("UPDATE position SET title = 'President (edited)' WHERE id = %s;", (position_id,))

            cur.execute("""
                UPDATE election
                SET ballot_frozen = true,
                    ballot_hash = %s,
                    frozen_ballot_at = clock_timestamp();
            """, (HASH_B,))

            with pytest.raises(psycopg.errors.RaiseException, match="ballot freeze"):
                cur.execute("UPDATE position SET title = 'Late edit' WHERE id = %s;", (position_id,))
            with pytest.raises(psycopg.errors.RaiseException, match="ballot freeze"):
                cur.execute("""
                    INSERT INTO choice (position_id, label, display_order)
                    VALUES (%s, 'Late choice', 99);
                """, (position_id,))


def test_addendum_and_snapshot_guards():
    reset_election()

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM election;")
            election_id = cur.fetchone()[0]

            cur.execute("""
                INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
                VALUES (%s, '{}'::jsonb, %s);
            """, (election_id, HASH_D))

            with pytest.raises(psycopg.errors.UniqueViolation):
                cur.execute("""
                    INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
                    VALUES (%s, '{}'::jsonb, %s);
                """, (election_id, HASH_D))

            with pytest.raises(psycopg.errors.RaiseException, match="UPDATE is forbidden"):
                cur.execute("UPDATE reconciliation_addendum SET payload = '{}'::jsonb;")
            with pytest.raises(psycopg.errors.RaiseException, match="TRUNCATE is forbidden"):
                cur.execute("TRUNCATE reconciliation_addendum;")
            with pytest.raises(psycopg.errors.RaiseException, match="owner retention path"):
                cur.execute("DELETE FROM reconciliation_addendum;")

            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("DELETE FROM reconciliation_addendum;")
            cur.execute("SELECT count(*) FROM reconciliation_addendum;")
            assert cur.fetchone()[0] == 0

    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM election;")
            election_id = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{}'::jsonb, %s, 'chairman');
            """, (election_id, HASH_D))
            cur.execute("""
                INSERT INTO reconciliation_snapshot (election_id, payload, payload_hash, certified_by)
                VALUES (%s, '{}'::jsonb, %s, 'chairman');
            """, (election_id, HASH_D))

            cur.execute("SAVEPOINT snapshot_tests")
            with pytest.raises(psycopg.errors.UniqueViolation):
                cur.execute("""
                    INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
                    VALUES (%s, '{}'::jsonb, %s, 'chairman');
                """, (election_id, HASH_D))
            cur.execute("ROLLBACK TO SAVEPOINT snapshot_tests")

            cur.execute("SET voting.purge_identifying_data = 'active';")
            for table in ("tally_snapshot", "reconciliation_snapshot"):
                cur.execute("SAVEPOINT snapshot_guard")
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    cur.execute(f"UPDATE {table} SET certified_by = 'owner';")
                cur.execute("ROLLBACK TO SAVEPOINT snapshot_guard")

                cur.execute("SAVEPOINT snapshot_guard")
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    cur.execute(f"DELETE FROM {table};")
                cur.execute("ROLLBACK TO SAVEPOINT snapshot_guard")

                cur.execute("SAVEPOINT snapshot_guard")
                with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                    cur.execute(f"TRUNCATE {table};")
                cur.execute("ROLLBACK TO SAVEPOINT snapshot_guard")

            conn.rollback()


def test_t240_screen_group_follows_the_position_freeze_guard():
    reset_election()
    freeze_roster()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM position ORDER BY display_order LIMIT 1;")
            position_id = cur.fetchone()[0]
            cur.execute("UPDATE position SET screen_group = 5 WHERE id = %s;", (position_id,))
            cur.execute("""
                UPDATE election
                SET ballot_frozen = true, ballot_hash = %s, frozen_ballot_at = clock_timestamp();
            """, (HASH_B,))
            for value in (6, None):
                with pytest.raises(psycopg.errors.RaiseException, match="ballot freeze"):
                    cur.execute("UPDATE position SET screen_group = %s WHERE id = %s;", (value, position_id))
            cur.execute("SELECT screen_group FROM position WHERE id = %s;", (position_id,))
            assert cur.fetchone()[0] == 5
