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


def freeze_roster(token):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"


def set_open_then_closed():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("""
                UPDATE election
                SET status = 'closed', closed_at = clock_timestamp();
            """)


def test_add_voter_normalizes_increments_once_and_audits():
    reset_election()
    token = start_admin()
    freeze_roster(token)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT admin_add_voter(%s, %s, %s, %s);
            """, (token, " new/2026/0001 ", "\u3000 Jose\u0301 Ada-Obi \u00a0", " registry  note "))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert result["matric_number"] == "NEW/2026/0001"
            # T238: the response carries neither the name nor an email.
            assert set(result) == {"status", "voter_id", "matric_number", "voter_count"}
            assert result["voter_count"] == 51

            cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (
                token, "NEW/2026/0001", "Synthetic Other", "second note"
            ))
            duplicate = cur.fetchone()[0]
            assert duplicate["status"] == "duplicate_matric"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number, name, email, has_voted FROM voter WHERE matric_number = 'NEW/2026/0001';")
            # T238: NFC after Unicode-whitespace trim, case preserved, no email stored.
            assert cur.fetchone() == ("NEW/2026/0001", "Jos\u00e9 Ada-Obi", None, False)
            cur.execute("SELECT initial_voter_count, voter_count FROM election;")
            assert cur.fetchone() == (50, 51)
            cur.execute("""
                SELECT subject_id, details FROM admin_action WHERE action = 'add_voter';
            """)
            subject_id, details = cur.fetchone()
            # T169: only the authorization reference; matric and name stay in the voter row.
            assert details == {"authorization_reference": "registry note"}
            assert "Ada" not in str(details)
            cur.execute("SELECT id FROM voter WHERE matric_number = 'NEW/2026/0001';")
            assert cur.fetchone()[0] == subject_id


def test_add_voter_rejects_invalid_input_and_requires_step_up_and_freeze():
    reset_election()
    token = start_admin(step_up=False)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (
                token, "RUN/2026/7777", "Synthetic New", "note"
            ))
            assert cur.fetchone()[0]["status"] == "step_up_required"

            cur.execute("SELECT admin_step_up(%s);", (token,))
            assert cur.fetchone()[0] == "ok"
            cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (
                token, "RUN/2026/7777", "Synthetic New", "note"
            ))
            assert cur.fetchone()[0]["status"] == "roster_not_frozen"

    freeze_roster(token)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # T238: the third argument is the required name (p_name), not an email.
            for matric, name, reference, expected in [
                ("", "Synthetic New", "note", "invalid_matric"),
                ("RUN/2026/7777", "", "note", "invalid_name"),
                ("RUN/2026/7777", " \u3000 ", "note", "invalid_name"),
                ("RUN/2026/7777", None, "note", "invalid_name"),
                ("RUN/2026/7777", "Tab\tName", "note", "invalid_name"),
                ("RUN/2026/7777", "Bell\u0007Name", "note", "invalid_name"),
                ("RUN/2026/7777", "A" * 201, "note", "invalid_name"),
                ("RUN/2026/7777", "Synthetic New", "   ", "invalid_authorization_reference"),
                ("RUN/2026/0001", "Synthetic New", "note", "duplicate_matric"),
            ]:
                cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (token, matric, name, reference))
                assert cur.fetchone()[0]["status"] == expected

            # Exactly 200 characters and exactly 1 character are accepted.
            for matric, name in [("RUN/2026/7778", "B" * 200), ("RUN/2026/7779", "C")]:
                cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (token, matric, name, "note"))
                assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_count FROM election;")
            assert cur.fetchone()[0] == 52
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'add_voter';")
            assert cur.fetchone()[0] == 2
            with pytest.raises(psycopg.errors.RaiseException, match="voter_count"):
                cur.execute("UPDATE election SET voter_count = voter_count + 2;")
            with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
                cur.execute("UPDATE voter SET email = 'changed@example.edu' WHERE matric_number = 'RUN/2026/0001';")
            # T238: name is immutable after freeze, and a NULL email can be neither filled in
            # nor cleared (null-safe comparison).
            with pytest.raises(psycopg.errors.RaiseException, match="voter.name is immutable"):
                cur.execute("UPDATE voter SET name = 'Renamed' WHERE matric_number = 'RUN/2026/0001';")
            with pytest.raises(psycopg.errors.RaiseException, match="voter.email is immutable"):
                cur.execute("UPDATE voter SET email = 'late@example.edu' WHERE matric_number = 'RUN/2026/7779';")
            with pytest.raises(psycopg.errors.RaiseException, match="voter.email is immutable"):
                cur.execute("UPDATE voter SET email = NULL WHERE matric_number = 'RUN/2026/0001';")


def test_add_voter_refused_after_close():
    reset_election()
    token = start_admin()
    freeze_roster(token)
    set_open_then_closed()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (
                token, "RUN/2026/7777", "Synthetic New", "note"
            ))
            assert cur.fetchone()[0]["status"] == "election_closed"


def test_reconciliation_counts_additions_without_identifying_them():
    """T225: the closed reconciliation carries the additions count and hash only."""
    reset_election()
    token = start_admin()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)  # freezes the roster, so the next add is a post-freeze addition
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_add_voter(%s, 'Add/T225/1', 'Synthetic Late', 'Reg/T225/9');", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation();")
            recon = cur.fetchone()[0]
    assert recon["post_freeze_additions_count"] == 1
    assert recon["additions_count_matches_actions"] is True
    assert recon["admin_access"]["actions_by_type"]["add_voter"] == 1
    # the direct status update closes outside close_election, so no additions hash was written:
    # the recomputed-hash assertion reports that as a discrepancy instead of passing silently.
    assert recon["additions_hash_matches_recomputed"] is False
    assert "additions_hash_matches_recomputed" in recon["discrepancies"]
    text = str(recon).lower()
    for secret in ("add/t225/1", "synthetic late", "reg/t225/9"):
        assert secret not in text


def test_t169_add_voter_audit_is_redacted_in_listing_and_legacy_rows_are_stripped():
    """T169: admin_list_actions cannot reconstruct the identifying additions list."""
    reset_election()
    token = start_admin()
    freeze_roster(token)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_add_voter(%s, %s, %s, %s);", (
                token, "NEW/2026/0169", "Synthetic T169", "registry note 169"
            ))
            assert cur.fetchone()[0]["status"] == "ok"

    # A legacy-shaped row (pre-0052) carrying identifying keys must be stripped on read.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM voter WHERE matric_number = 'NEW/2026/0169';")
            voter_id = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO admin_action (actor, action, subject_id, details)
                VALUES ('chairman', 'add_voter', %s,
                        '{"matric_number": "LEG/0001", "email": "legacy@example.edu", "name": "Legacy Name",
                          "authorization_reference": "legacy ref"}'::jsonb);
            """, (voter_id,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_list_actions(%s, 50);", (token,))
            listing = cur.fetchone()[0]
    assert listing["status"] == "ok"
    adds = [a for a in listing["actions"] if a["action"] == "add_voter"]
    assert len(adds) == 2
    for a in adds:
        assert a["subject_id"] is None
        assert set(a["details"]) == {"authorization_reference"}
    refs = sorted(a["details"]["authorization_reference"] for a in adds)
    assert refs == ["legacy ref", "registry note 169"]
    blob = str(listing)
    for secret in ("NEW/2026/0169", "Synthetic T169", "LEG/0001", "legacy@example.edu", "Legacy Name"):
        assert secret not in blob

    # The audit row itself keeps the internal linkage and its own action ID.
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.id IS NOT NULL, a.subject_id = v.id, a.details
                FROM admin_action a JOIN voter v ON v.id = a.subject_id
                WHERE a.action = 'add_voter' AND v.matric_number = 'NEW/2026/0169'
                  AND a.details ? 'authorization_reference'
                  AND NOT (a.details ? 'matric_number')
                ORDER BY a.created_at DESC;
            """)
            row = cur.fetchone()
            assert row[0] is True and row[1] is True
            assert row[2] == {"authorization_reference": "registry note 169"}
