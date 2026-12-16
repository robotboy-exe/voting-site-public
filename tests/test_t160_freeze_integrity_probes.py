"""T160: completes T121 for canonical Probes 18, 25 and 26.

The probes run here against the throwaway voting_dev database through the real roles, so a regression in a
freeze guard, a lock order or a role grant fails this file as well as the standing probe run. Synthetic data only.
"""
import inspect

import psycopg
import pytest

import probes.run_probes as rp
from probes.lib import ProbeRunner


def url(role):
    return f"postgresql://{role}@localhost:5432/voting_dev?host=/tmp"


@pytest.fixture
def runner():
    return ProbeRunner(url("schema_owner"), url("voter_app"), url("admin_app"), close_url=url("close_role"),
                       allowed_db_names={"voting_dev"})


def test_probe_18_runs_combined_freeze_ordering(runner):
    assert "_t160_combined_freeze_ordering(runner)" in inspect.getsource(rp.probe_18_independent_freezes)
    assert "combined admin_freeze" in rp.probe_18_independent_freezes(runner)


def test_probe_25_runs_import_freeze_and_ballot_open_races(runner):
    assert "_t160_freeze_open_races(runner)" in inspect.getsource(rp.probe_25_lifecycle_concurrency_races)
    source = inspect.getsource(rp._t160_freeze_open_races)
    for needed in ("admin_import_roster", "admin_freeze_roster", "admin_freeze", "admin_upsert_ballot",
                   "admin_freeze_ballot", "admin_open_election", "internal_roster_hash()", "internal_ballot_hash(id)"):
        assert needed in source, needed
    rp.probe_25_lifecycle_concurrency_races(runner)


def test_probe_26_runs_frozen_state_attempts_for_owner_and_every_application_role(runner):
    assert "_t160_frozen_state_attempts(runner, token)" in inspect.getsource(
        rp.probe_26_additions_hash_and_frozen_state_integrity)
    source = inspect.getsource(rp._t160_frozen_state_attempts)
    for field in ("roster_frozen", "ballot_frozen", "roster_hash", "ballot_hash", "frozen_at", "frozen_ballot_at",
                  "initial_voter_count", "voter_count", "roster_additions_hash", "matric_number", "voter.name",
                  "tally_snapshot", "reconciliation_snapshot", "reconciliation_addendum", "TRUNCATE"):
        assert field in source, field
    assert "InsufficientPrivilege" in source and "runner.close_url" in source
    rp.probe_26_additions_hash_and_frozen_state_integrity(runner)


def test_probes_commit_no_permanent_snapshot_row(runner):
    rp.probe_26_additions_hash_and_frozen_state_integrity(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for table in ("tally_snapshot", "reconciliation_snapshot", "reconciliation_addendum"):
                cur.execute(f"SELECT count(*) FROM {table};")
                assert cur.fetchone()[0] == 0, table


def test_refusal_helper_fails_on_a_permitted_statement_and_on_a_wrong_message(runner):
    with pytest.raises(AssertionError, match="was not refused"):
        rp._t160_refused(runner.owner_url, ["UPDATE election SET name = name;"], error=psycopg.errors.RaiseException)
    rp.reset_probe_election(runner)
    with pytest.raises(AssertionError, match="expected 'nonsense'"):
        rp._t160_refused(runner.owner_url, ["UPDATE election SET status = 'closed';"],
                         error=psycopg.errors.RaiseException, fragment="nonsense")
    with pytest.raises(AssertionError, match="was not refused"):
        rp._t160_refused(runner.voter_url, ["SELECT 1;"], error=psycopg.errors.InsufficientPrivilege)


def test_race_helper_reports_a_thread_failure():
    def boom():
        raise RuntimeError("thread failure")
    with pytest.raises(RuntimeError, match="thread failure"):
        rp._t160_race(lambda: 1, boom)
