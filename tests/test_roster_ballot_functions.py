import hashlib
import json
import os

import psycopg
import pytest

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


def reset_seed():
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


def reset_empty_roster():
    reset_seed()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM voter;")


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


def expected_roster_hash(rows):
    # T238: the hash binds the canonical matric number and the normalized name.
    payload = b""
    for matric, name in sorted(rows, key=lambda row: row[0].encode("utf-8")):
        for field in (matric, name):
            encoded = field.encode("utf-8")
            payload += str(len(encoded)).encode("ascii") + b":" + encoded
    return hashlib.sha256(payload).hexdigest()


def expected_ballot_hash():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, title, display_order FROM position ORDER BY display_order, id;")
            positions = cur.fetchall()
            ballot = []
            for pos_id, title, pos_order in positions:
                cur.execute("""
                    SELECT id, label, is_abstain, display_order, image_path, image_sha256
                    FROM choice WHERE position_id = %s ORDER BY display_order, id;
                """, (pos_id,))
                # T214: explicit null image fields when absent; the digest enters the hash.
                choices = [
                    {
                        "display_order": choice_order,
                        "id": str(choice_id),
                        "image_path": image_path,
                        "image_sha256": image_sha256,
                        "is_abstain": is_abstain,
                        "label": label,
                    }
                    for (choice_id, label, is_abstain, choice_order,
                         image_path, image_sha256) in cur.fetchall()
                ]
                ballot.append({
                    "choices": choices,
                    "display_order": pos_order,
                    "id": str(pos_id),
                    "title": title,
                })
    canonical = json.dumps(ballot, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_roster_import_conflicts_are_atomic_and_normalized_import_succeeds():
    reset_seed()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            rows = [
                {"matric_number": " run/2026/0001 ", "name": "Synthetic Voter 0001"},
                {"matric_number": "RUN/2026/9999", "name": "Synthetic New"},
                {"matric_number": "run/2026/9999", "name": "Synthetic New Two"},
            ]
            cur.execute("SELECT admin_import_roster(%s, %s::jsonb);", (token, json.dumps(rows)))
            result = cur.fetchone()[0]
            assert result["status"] == "conflicts"
            assert result["imported"] == 0
            assert "RUN/2026/0001" in result["conflicts"]
            assert "RUN/2026/9999" in result["conflicts"]

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter;")
            assert cur.fetchone()[0] == 50
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'import_roster';")
            assert cur.fetchone()[0] == 0

    reset_empty_roster()
    token = start_admin()
    rows = [
        {"matric_number": " run/2026/0100 ", "name": "\u2003Ada\u0301 Obi-Eze \u3000"},
        {"matric_number": "RUN/2026/0099", "name": "Synthetic Other"},
    ]
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_import_roster(%s, %s::jsonb);", (token, json.dumps(rows)))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert result["imported"] == 2
            assert result["voter_count"] == 2
            assert result["conflicts"] == []

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number, name, email FROM voter ORDER BY matric_number;")
            # T238: NFC after Unicode-whitespace trim, case preserved, no email stored.
            assert cur.fetchall() == [
                ("RUN/2026/0099", "Synthetic Other", None),
                ("RUN/2026/0100", "Ad\u00e1 Obi-Eze", None),
            ]
            cur.execute("SELECT details FROM admin_action WHERE action = 'import_roster';")
            assert cur.fetchone()[0] == {"imported": 2, "voter_count": 2}


def test_roster_freeze_hash_counts_and_lockout():
    reset_seed()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert result["initial_voter_count"] == 50
            assert result["voter_count"] == 50

            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_frozen"

            cur.execute("SELECT admin_import_roster(%s, %s::jsonb);", (token, json.dumps([
                {"matric_number": "RUN/2026/8888", "name": "Synthetic Late"}
            ])))
            assert cur.fetchone()[0]["status"] == "roster_frozen"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number, name FROM voter;")
            rows = cur.fetchall()
            expected = expected_roster_hash(rows)
            cur.execute("SELECT roster_hash, initial_voter_count, voter_count, roster_frozen FROM election;")
            roster_hash, initial_count, current_count, frozen = cur.fetchone()
            assert roster_hash == expected
            assert len(roster_hash) == 64
            assert initial_count == 50
            assert current_count == 50
            assert frozen is True
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'freeze_roster';")
            assert cur.fetchone()[0] == 1

    # Roster freeze leaves the ballot editable.
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, json.dumps([
                {"title": "Chair", "display_order": 1, "choices": [
                    {"label": "Candidate A", "is_abstain": False, "display_order": 1},
                    {"label": "Candidate B", "is_abstain": False, "display_order": 2},
                ]}
            ])))
            assert cur.fetchone()[0]["status"] == "ok"


def test_empty_roster_freeze_is_refused():
    reset_empty_roster()
    token = start_admin()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "empty_roster"


def test_ballot_upsert_validation_and_freeze_hash():
    reset_seed()
    token = start_admin()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            bad_ballots = [
                [{"title": "Only", "display_order": 1, "choices": [
                ]}],
                [{"title": "Only", "display_order": 1, "choices": [
                    {"label": "Legacy Abstain", "is_abstain": True, "display_order": 1}
                ]}],
                [{"title": "Only", "display_order": 1, "choices": [
                    {"label": "A", "is_abstain": False, "display_order": 1},
                    {"label": "B", "is_abstain": False, "display_order": 1},
                ]}],
            ]
            for ballot in bad_ballots:
                cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, json.dumps(ballot)))
                assert cur.fetchone()[0]["status"] == "invalid_ballot"

            with open("db/seed/test_ballot.json", "r") as f:
                ballot = json.load(f)
            cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, json.dumps(ballot)))
            result = cur.fetchone()[0]
            assert result == {"status": "ok", "position_count": 3, "choice_count": 6}

            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            frozen = cur.fetchone()[0]
            assert frozen["status"] == "ok"
            assert frozen["position_count"] == 3

            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_frozen"

            cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, json.dumps(ballot)))
            assert cur.fetchone()[0]["status"] == "ballot_frozen"

    expected = expected_ballot_hash()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_hash, ballot_frozen, roster_frozen FROM election;")
            ballot_hash, ballot_frozen, roster_frozen = cur.fetchone()
            assert ballot_hash == expected
            assert len(ballot_hash) == 64
            assert ballot_frozen is True
            assert roster_frozen is False
            cur.execute("SELECT count(*) FROM admin_action WHERE action IN ('update_ballot', 'freeze_ballot');")
            assert cur.fetchone()[0] == 2


def test_choice_rejects_true_is_abstain():
    reset_seed()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("""
                    INSERT INTO choice (position_id, label, is_abstain, display_order)
                    VALUES (
                        (SELECT id FROM position ORDER BY display_order LIMIT 1),
                        'Legacy Abstain',
                        true,
                        99
                    );
                """)


def test_combined_freeze_and_step_up_requirement():
    reset_seed()
    token = start_admin(step_up=False)

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "step_up_required"
            cur.execute("SELECT admin_step_up(%s);", (token,))
            assert cur.fetchone()[0] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE admin_session
                SET step_up_at = clock_timestamp() - interval '1 hour'
                WHERE token_hash = %s;
            """, (token,))

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "step_up_required"
            cur.execute("SELECT admin_step_up(%s);", (token,))
            assert cur.fetchone()[0] == "ok"
            cur.execute("SELECT admin_freeze(%s);", (token,))
            result = cur.fetchone()[0]
            assert result["status"] == "ok"
            assert result["initial_voter_count"] == 50
            assert result["voter_count"] == 50
            assert len(result["roster_hash"]) == 64
            assert len(result["ballot_hash"]) == 64

            cur.execute("SELECT admin_freeze(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_frozen"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT roster_frozen, ballot_frozen FROM election;")
            assert cur.fetchone() == (True, True)
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'freeze';")
            assert cur.fetchone()[0] == 1


# ---------------------------------------------------------------------------
# T214: optional candidate-image metadata
# ---------------------------------------------------------------------------

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64


def image_ballot(extra_choice=None):
    choices = [
        {"label": "Candidate A", "display_order": 1,
         "image_path": f"candidates/{DIGEST_A}.webp", "image_sha256": DIGEST_A},
        {"label": "Candidate B", "display_order": 2},
    ]
    if extra_choice:
        choices.append(extra_choice)
    return [{"title": "Chair", "display_order": 1, "choices": choices}]


def upsert(token, ballot):
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, json.dumps(ballot)))
            return cur.fetchone()[0]


def test_image_metadata_stored_returned_and_bound_into_ballot_hash():
    reset_seed()
    token = start_admin()
    assert upsert(token, image_ballot()) == {
        "status": "ok", "position_count": 1, "choice_count": 2}

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT label, image_path, image_sha256 FROM choice ORDER BY display_order;")
            assert cur.fetchall() == [
                ("Candidate A", f"candidates/{DIGEST_A}.webp", DIGEST_A),
                ("Candidate B", None, None),
            ]
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            with_a = cur.fetchone()[0]
    assert with_a == expected_ballot_hash()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token,))
            choices = cur.fetchone()[0]["positions"][0]["choices"]
    assert choices[0]["image_path"] == f"candidates/{DIGEST_A}.webp"
    assert choices[0]["image_sha256"] == DIGEST_A
    # Absent metadata is explicit null, not a missing key.
    assert "image_path" in choices[1] and choices[1]["image_path"] is None
    assert "image_sha256" in choices[1] and choices[1]["image_sha256"] is None

    # With position and choice ids held fixed (re-saving a ballot regenerates them), a different
    # digest, or removing the image, changes the hash.
    def hash_after(image_path, image_sha):
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE choice SET image_path = %s, image_sha256 = %s WHERE label = 'Candidate A';",
                    (image_path, image_sha))
                cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
                return cur.fetchone()[0]

    with_b = hash_after(f"candidates/{DIGEST_B}.webp", DIGEST_B)
    assert with_b == expected_ballot_hash()
    assert with_b != with_a

    without = hash_after(None, None)
    assert without == expected_ballot_hash()
    assert without not in (with_a, with_b)

    assert hash_after(f"candidates/{DIGEST_A}.webp", DIGEST_A) == with_a


def test_image_metadata_known_answer_canonical_json():
    """The canonical choice object has sorted keys with explicit null image fields."""
    reset_seed()
    token = start_admin()
    ballot = image_ballot()
    assert upsert(token, ballot)["status"] == "ok"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT p.id, p.title, p.display_order FROM position p;")
            pos_id, title, pos_order = cur.fetchone()
            cur.execute("SELECT id, label, display_order FROM choice ORDER BY display_order;")
            (a_id, a_label, _), (b_id, b_label, _) = cur.fetchall()
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            actual = cur.fetchone()[0]
    canonical = (
        '[{"choices":['
        f'{{"display_order":1,"id":"{a_id}","image_path":"candidates/{DIGEST_A}.webp",'
        f'"image_sha256":"{DIGEST_A}","is_abstain":false,"label":"{a_label}"}},'
        f'{{"display_order":2,"id":"{b_id}","image_path":null,"image_sha256":null,'
        f'"is_abstain":false,"label":"{b_label}"}}'
        f'],"display_order":{pos_order},"id":"{pos_id}","title":"{title}"}}]'
    )
    assert actual == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("bad", [
    {"image_path": f"candidates/{DIGEST_A}.webp"},                      # path without digest
    {"image_sha256": DIGEST_A},                                         # digest without path
    {"image_path": f"candidates/{DIGEST_A}.webp", "image_sha256": None},
    {"image_path": f"candidates/{DIGEST_A}.webp", "image_sha256": DIGEST_B},   # name != digest
    {"image_path": f"candidates/{DIGEST_A}.webp", "image_sha256": DIGEST_A.upper()},
    {"image_path": f"candidates/{DIGEST_A.upper()}.webp", "image_sha256": DIGEST_A.upper()},
    {"image_path": f"candidates/{DIGEST_A}.png", "image_sha256": DIGEST_A},
    {"image_path": f"candidates/{DIGEST_A}.webp.png", "image_sha256": DIGEST_A},
    {"image_path": f"https://example.com/{DIGEST_A}.webp", "image_sha256": DIGEST_A},
    {"image_path": f"//example.com/{DIGEST_A}.webp", "image_sha256": DIGEST_A},
    {"image_path": f"/{DIGEST_A}.webp", "image_sha256": DIGEST_A},
    {"image_path": f"../{DIGEST_A}.webp", "image_sha256": DIGEST_A},
    {"image_path": f"candidates/../{DIGEST_A}.webp", "image_sha256": DIGEST_A},
    {"image_path": f"candidates\\{DIGEST_A}.webp", "image_sha256": DIGEST_A},
    {"image_path": f"candidates/{DIGEST_A}.webp?x=1", "image_sha256": DIGEST_A},
    {"image_path": f"candidates/{DIGEST_A}.webp\n", "image_sha256": DIGEST_A},
    {"image_path": "candidates/short.webp", "image_sha256": "short"},
    {"image_path": 7, "image_sha256": DIGEST_A},
    {"image_path": f"candidates/{DIGEST_A}.webp", "image_sha256": 7},
])
def test_image_metadata_invalid_inputs_are_rejected_and_leave_ballot_unchanged(bad):
    reset_seed()
    token = start_admin()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM choice;")
            before = cur.fetchone()[0]
    ballot = [{"title": "Chair", "display_order": 1, "choices": [
        {"label": "Candidate A", "display_order": 1, **bad}]}]
    assert upsert(token, ballot)["status"] == "invalid_ballot"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM choice;")
            assert cur.fetchone()[0] == before
            cur.execute("SELECT count(*) FROM choice WHERE image_path IS NOT NULL;")
            assert cur.fetchone()[0] == 0


def test_image_metadata_table_constraints_hold_for_direct_owner_writes():
    reset_seed()
    cases = [
        ("choice_image_pair", f"'candidates/{DIGEST_A}.webp'", "NULL"),
        ("choice_image_pair", "NULL", f"'{DIGEST_A}'"),
        # Uppercase digest violates both format checks; PostgreSQL reports one of them.
        ("choice_image_", f"'candidates/{DIGEST_A.upper()}.webp'", f"'{DIGEST_A.upper()}'"),
        ("choice_image_path_format", f"'candidates/{DIGEST_B}.webp'", f"'{DIGEST_A}'"),
        ("choice_image_path_format", f"'http://x/{DIGEST_A}.webp'", f"'{DIGEST_A}'"),
        ("choice_image_path_format", f"'/{DIGEST_A}.webp'", f"'{DIGEST_A}'"),
        ("choice_image_path_format", f"'a/../{DIGEST_A}.webp'", f"'{DIGEST_A}'"),
        ("choice_image_path_format", f"'candidates/{DIGEST_A}.gif'", f"'{DIGEST_A}'"),
    ]
    for name, path_sql, sha_sql in cases:
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(psycopg.errors.CheckViolation) as exc:
                    cur.execute(f"""
                        UPDATE choice SET image_path = {path_sql}, image_sha256 = {sha_sql}
                        WHERE id = (SELECT id FROM choice ORDER BY label LIMIT 1);
                    """)
                assert name in str(exc.value), (name, path_sql, sha_sql)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Abstain rows can never exist, so they can never carry an image.
            cur.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'choice_image_real_candidate_only';")
            assert cur.fetchone()[0] == 1
            # A nested relative directory with a digest-named basename is accepted.
            cur.execute(f"""
                UPDATE choice SET image_path = 'a/b_c-d/{DIGEST_A}.webp', image_sha256 = '{DIGEST_A}'
                WHERE id = (SELECT id FROM choice ORDER BY label LIMIT 1);
            """)


def test_image_metadata_freezes_with_ballot_and_is_in_the_frozen_hash():
    reset_seed()
    token = start_admin()
    assert upsert(token, image_ballot())["status"] == "ok"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            frozen = cur.fetchone()[0]
            assert frozen["status"] == "ok"
    assert frozen["ballot_hash"] == expected_ballot_hash()

    assert upsert(token, image_ballot())["status"] == "ballot_frozen"
    for stmt in (
        f"UPDATE choice SET image_path = 'candidates/{DIGEST_C}.webp', image_sha256 = '{DIGEST_C}' "
        "WHERE image_path IS NOT NULL",
        "UPDATE choice SET image_path = NULL, image_sha256 = NULL WHERE image_path IS NOT NULL",
        f"UPDATE choice SET image_path = 'candidates/{DIGEST_C}.webp', image_sha256 = '{DIGEST_C}' "
        "WHERE image_path IS NULL",
    ):
        with psycopg.connect(OWNER_URL, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(psycopg.errors.RaiseException, match="choice changes are forbidden"):
                    cur.execute(stmt)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            assert cur.fetchone()[0] == frozen["ballot_hash"]


def test_roster_import_requires_a_valid_name_and_ignores_email():
    """T238: a row needs a canonical matric and a 1-200 character control-free name."""
    reset_empty_roster()
    token = start_admin()
    bad_rows = [
        {"matric_number": "RUN/2026/0001"},
        {"matric_number": "RUN/2026/0001", "name": ""},
        {"matric_number": "RUN/2026/0001", "name": " \u3000\u2003 "},
        {"matric_number": "RUN/2026/0001", "name": None},
        {"matric_number": "RUN/2026/0001", "name": 7},
        {"matric_number": "RUN/2026/0001", "name": "Tab\tName"},
        {"matric_number": "RUN/2026/0001", "name": "Line\nBreak"},
        {"matric_number": "RUN/2026/0001", "name": "Next\u0085Line"},
        {"matric_number": "RUN/2026/0001", "name": "A" * 201},
        {"matric_number": "RUN/2026/0001", "email": "synthetic@example.edu"},
        {"matric_number": "", "name": "Synthetic Voter"},
    ]
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for row in bad_rows:
                cur.execute("SELECT admin_import_roster(%s, %s::jsonb);", (token, json.dumps([row])))
                result = cur.fetchone()[0]
                assert result["status"] == "invalid_rows", row
                assert "Synthetic" not in str(result)

            good = [
                {"matric_number": "RUN/2026/0001", "name": "A" * 200, "email": "ignored@example.edu"},
                {"matric_number": "RUN/2026/0002", "name": "B"},
            ]
            cur.execute("SELECT admin_import_roster(%s, %s::jsonb);", (token, json.dumps(good)))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT matric_number, length(name), email FROM voter ORDER BY matric_number;")
            assert cur.fetchall() == [("RUN/2026/0001", 200, None), ("RUN/2026/0002", 1, None)]


def test_roster_hash_binds_name_and_ignores_email():
    """T238: changing a name changes the hash; changing the dormant email does not."""
    reset_seed()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_roster_hash();")
            before = cur.fetchone()[0]
            cur.execute("UPDATE voter SET email = 'other@example.edu' WHERE matric_number = 'RUN/2026/0001';")
            cur.execute("SELECT internal_roster_hash();")
            assert cur.fetchone()[0] == before
            cur.execute("UPDATE voter SET name = 'Renamed Voter' WHERE matric_number = 'RUN/2026/0001';")
            cur.execute("SELECT internal_roster_hash();")
            assert cur.fetchone()[0] != before


def test_voter_name_column_constraints():
    """T238: the table itself refuses a non-canonical or missing name."""
    reset_empty_roster()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for bad in ("", " Padded", "Padded ", "Tab\tName", "A" * 201, "e\u0301"):
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute("INSERT INTO voter (matric_number, name) VALUES ('X/1', %s);", (bad,))
            with pytest.raises(psycopg.errors.NotNullViolation):
                cur.execute("INSERT INTO voter (matric_number) VALUES ('X/1');")
            cur.execute("INSERT INTO voter (matric_number, name) VALUES ('X/1', 'Synthetic Voter');")


# ---- T240: optional presentation group (position.screen_group) -------------------------------

def _group_ballot(*groups):
    """One position per entry; an entry of the string "absent" omits the key."""
    ballot = []
    for index, group in enumerate(groups, start=1):
        position = {"title": f"Office {index}", "display_order": index, "choices": [
            {"label": f"Candidate {index}A", "display_order": 1},
            {"label": f"Candidate {index}B", "display_order": 2}]}
        if group != "absent":
            position["group"] = group
        ballot.append(position)
    return ballot


def _snapshot_counts():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT (SELECT count(*) FROM position), (SELECT count(*) FROM choice),
                       (SELECT count(*) FROM admin_action),
                       (SELECT coalesce(string_agg(title || ':' || coalesce(screen_group::text, '-'),
                                                   ',' ORDER BY display_order), '') FROM position);
            """)
            return cur.fetchone()


@pytest.mark.parametrize("groups", [
    ["absent", "absent"],
    [None, None],
    [1, 1, "absent"],
    [2, "absent", 2, 7],
    [1, 2, 3],
])
def test_t240_group_accepts_partial_none_and_repeated_assignment_and_round_trips(groups):
    reset_seed()
    token = start_admin()
    assert upsert(token, _group_ballot(*groups))["status"] == "ok"
    expected = [None if g in ("absent", None) else g for g in groups]
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT screen_group FROM position ORDER BY display_order;")
            assert [row[0] for row in cur.fetchall()] == expected
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_get_ballot(%s);", (token,))
            positions = cur.fetchone()[0]["positions"]
    for position, want in zip(positions, expected):
        if want is None:
            assert "group" not in position
        else:
            assert position["group"] == want and isinstance(position["group"], int)


@pytest.mark.parametrize("bad", [0, -1, 1.5, 1.0, "1", "", True, False, [], {}, 1000000000, 10 ** 20])
def test_t240_invalid_group_is_rejected_before_any_write_or_audit_action(bad):
    reset_seed()
    token = start_admin()
    before = _snapshot_counts()
    ballot = _group_ballot("absent", bad)
    assert upsert(token, ballot)["status"] == "invalid_ballot"
    assert _snapshot_counts() == before


def test_t240_group_constraint_holds_for_direct_owner_writes():
    reset_seed()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for bad in (0, -3):
                with pytest.raises(psycopg.errors.CheckViolation, match="position_screen_group_positive"):
                    cur.execute("UPDATE position SET screen_group = %s WHERE display_order = 1;", (bad,))
            cur.execute("UPDATE position SET screen_group = 4 WHERE display_order = 1;")
            cur.execute("UPDATE position SET screen_group = NULL WHERE display_order = 1;")


def test_t240_group_is_excluded_from_the_ballot_hash_and_freezes_with_the_position():
    reset_seed()
    token = start_admin()
    assert upsert(token, _group_ballot("absent", "absent", "absent"))["status"] == "ok"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            plain = cur.fetchone()[0]
            # Position and choice ids stay fixed across these direct writes, so only the group varies.
            cur.execute("UPDATE position SET screen_group = 1;")
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            all_one = cur.fetchone()[0]
            cur.execute("UPDATE position SET screen_group = display_order * 5 WHERE display_order <> 2;")
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            mixed = cur.fetchone()[0]
    assert plain == all_one == mixed == expected_ballot_hash()

    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            frozen = cur.fetchone()[0]
    assert frozen["status"] == "ok" and frozen["ballot_hash"] == plain

    assert upsert(token, _group_ballot(1, 1, 1))["status"] == "ballot_frozen"
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            for stmt in ("UPDATE position SET screen_group = 99",
                         "UPDATE position SET screen_group = NULL"):
                with pytest.raises(psycopg.errors.RaiseException, match="position changes are forbidden"):
                    cur.execute(stmt)
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            assert cur.fetchone()[0] == frozen["ballot_hash"]
