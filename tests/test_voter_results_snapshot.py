"""T225: the certified-snapshot branch of voter_results, exercised with committed snapshots.

Permanent snapshots are append-only even for the owner, so a committed snapshot cannot be
removed from voting_dev. These tests therefore certify inside a throwaway database copied
from voting_dev (CREATE DATABASE ... TEMPLATE) and drop it afterwards. voting_dev itself is
never written by this file.
"""
import hashlib
import json
import os

import psycopg
import pytest

from helpers import force_close_election, force_open_election

SUPERUSER = os.environ.get("TEST_SUPERUSER", "postgres")
SCRATCH = "voting_scratch_snapshot"


def _url(role, database):
    return f"postgresql://{role}@localhost:5432/{database}?host=/tmp"


@pytest.fixture
def scratch():
    assert SCRATCH not in ("voting", "voting_dev", "voting_probe")
    # CREATE DATABASE ... TEMPLATE needs the template to have no other sessions. Earlier route
    # tests in this process leave the application connection pools open, so close them; the
    # next create_app() reopens them (init_db_pools opens a pool only while it is None).
    from app.db import close_db_pools
    close_db_pools()
    with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {SCRATCH} TEMPLATE voting_dev")
    try:
        with psycopg.connect(_url("schema_owner", SCRATCH), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session,
                             choice, position, voter;
                    DELETE FROM election;
                """)
                with open("db/seed/test_election.sql") as f:
                    cur.execute(f.read())
        yield SCRATCH
    finally:
        with psycopg.connect(_url(SUPERUSER, "postgres"), autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")


def _hash(raw):
    return hashlib.sha256(raw).digest()


def _login(db, matric):
    raw = os.urandom(32)
    with psycopg.connect(_url("voter_app", db), autocommit=True) as conn:
        login = conn.execute("SELECT voter_login(%s, NULL, %s);", (matric, _hash(raw))).fetchone()[0]
    return login, _hash(raw)


def _voter_results(db, token_hash):
    with psycopg.connect(_url("voter_app", db), autocommit=True) as conn:
        return conn.execute("SELECT voter_results(%s);", (token_hash,)).fetchone()[0]


def _admin_token(db):
    token = os.urandom(32)
    with psycopg.connect(_url("admin_app", db), autocommit=True) as conn:
        assert conn.execute("SELECT admin_start_session(%s);", (token,)).fetchone()[0]["status"] == "ok"
        assert conn.execute("SELECT admin_step_up(%s);", (token,)).fetchone()[0] == "ok"
    return token


def _flatten(positions):
    """(position title, candidate label) -> votes."""
    return {(p["title"], c["label"]): c["votes"] for p in positions for c in p["choices"]}


def _open_with_two_ballots(db, matric_a="RUN/2026/0002", matric_b="RUN/2026/0005"):
    """Open with two voted voters: A chose each position's first candidate, B its second."""
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET results_audience = 'voters';")
            force_open_election(cur)
            for offset in (0, 1):
                cur.execute("""
                    INSERT INTO selection (election_id, position_id, choice_id)
                    SELECT p.election_id, p.id,
                           (SELECT c.id FROM choice c WHERE c.position_id = p.id
                            ORDER BY c.display_order OFFSET %s LIMIT 1)
                    FROM position p;
                """, (offset,))
            cur.execute("UPDATE voter SET has_voted = true WHERE matric_number IN (%s, %s);",
                        (matric_a, matric_b))


def _close(db, closed_at=None):
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur, closed_at)


def _certify(db, token):
    with psycopg.connect(_url("admin_app", db), autocommit=True) as conn:
        assert conn.execute("SELECT certify_results(%s);", (token,)).fetchone()[0]["status"] == "ok"


def test_snapshot_branch_serves_exact_tallies_after_ballots_and_voters_are_gone(scratch):
    db = scratch
    _open_with_two_ballots(db)
    _close(db)
    token = _admin_token(db)

    # A non-voting eligible matric opens a results session on the live closed state.
    login, results_hash = _login(db, "RUN/2026/0003")
    assert login["status"] == "ok" and login["mode"] == "results"
    live = _voter_results(db, results_hash)
    assert live["status"] == "ok"
    live_tally = _flatten(live["positions"])
    assert len(live["positions"]) == 3
    assert sorted(set(live_tally.values())) == [1], live_tally  # one vote each for two candidates

    _certify(db, token)

    # Remove what the identifying purge removes for the two voted voters, but leave the
    # non-voting voter's results session in place: the snapshot branch is then the only source.
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM voter_session WHERE voter_id IN (SELECT id FROM voter WHERE has_voted);
                DELETE FROM selection;
                DELETE FROM voter WHERE has_voted;
            """)
            assert cur.execute("SELECT count(*) FROM selection;").fetchone()[0] == 0
            assert cur.execute("SELECT count(*) FROM voter WHERE has_voted;").fetchone()[0] == 0
            snapshot = cur.execute("SELECT payload FROM tally_snapshot;").fetchone()[0]

    after = _voter_results(db, results_hash)
    assert after["status"] == "ok"
    # Same tallies as before the purge, and not the all-zero live recomputation.
    assert _flatten(after["positions"]) == live_tally
    assert after == live
    assert sum(_flatten(after["positions"]).values()) == 6
    assert _flatten(snapshot["positions"]) == live_tally
    # Count-only payload: nothing from the snapshot's registered / voted values passes through.
    assert set(after) == {"status", "positions"}
    text = json.dumps(after).lower()
    for word in ("registered", "voted", "turnout", "percent", "abstain", "reconcil"):
        assert word not in text

    # Admin and voter read the same committed snapshot.
    with psycopg.connect(_url("admin_app", db), autocommit=True) as conn:
        admin = conn.execute("SELECT get_tally();").fetchone()[0]
    assert _flatten(admin["positions"]) == live_tally


def test_full_purge_removes_voter_access_and_snapshot_still_serves_admin(scratch):
    db = scratch
    _open_with_two_ballots(db)
    # closed_at past the 14-day dispute window so the owner-only purge is allowed.
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        closed_at = conn.execute("SELECT clock_timestamp() - interval '15 days';").fetchone()[0]
    _close(db, closed_at)
    token = _admin_token(db)
    login, results_hash = _login(db, "RUN/2026/0003")
    assert login["mode"] == "results"
    before = _voter_results(db, results_hash)
    assert before["status"] == "ok"
    _certify(db, token)

    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        election_id = conn.execute("SELECT id FROM election;").fetchone()[0]
        purged = conn.execute("SELECT purge_identifying_data(%s);", (election_id,)).fetchone()[0]
        assert purged["status"] == "ok", purged
        assert conn.execute("SELECT count(*) FROM voter;").fetchone()[0] == 0

    # The real purge deletes voter_session and voter, so no voter can read results afterwards:
    # the old session is invalid and a fresh matric login is the generic failure.
    assert _voter_results(db, results_hash) == {"status": "invalid_session"}
    login, _ = _login(db, "RUN/2026/0003")
    assert login["status"] != "ok" and "positions" not in login

    # The certified snapshot still carries the right tallies for the admin console.
    with psycopg.connect(_url("admin_app", db), autocommit=True) as conn:
        admin = conn.execute("SELECT get_tally();").fetchone()[0]
    assert admin["status"] == "ok"
    assert _flatten(admin["positions"]) == _flatten(before["positions"])


def test_voter_results_shows_nothing_before_close_even_with_a_snapshot_absent_or_planted(scratch):
    db = scratch
    _open_with_two_ballots(db)
    # Open: a voting session is refused, and a planted results-mode session is not_closed.
    login, voting_hash = _login(db, "RUN/2026/0003")
    assert login["mode"] == "voting"
    assert _voter_results(db, voting_hash) == {"status": "invalid_session"}

    planted = os.urandom(32)
    with psycopg.connect(_url("schema_owner", db), autocommit=True) as conn:
        conn.execute("""
            INSERT INTO voter_session (voter_id, token_hash, state, mode, expires_at)
            SELECT id, %s, 'active', 'results', clock_timestamp() + interval '5 minutes'
            FROM voter WHERE matric_number = 'RUN/2026/0004';
        """, (_hash(planted),))
    res = _voter_results(db, _hash(planted))
    assert res == {"status": "not_closed"}
    assert "positions" not in res
    assert _voter_results(db, _hash(os.urandom(32))) == {"status": "invalid_session"}
