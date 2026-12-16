import inspect

import probes.run_probes as run_probes
from probes.run_probes import (
    probe_1_table_access_denied,
    probe_2_invalid_ballot,
    probe_3_concurrent_double_submit,
    probe_8_temp_table_shadowing,
    probe_11_matric_only_login,
    probe_30_cast_vote_login_race,
    probe_voter_login_invalid_credentials,
)


RACE_PROBES = (probe_3_concurrent_double_submit, probe_30_cast_vote_login_race)


def race_helper_names():
    return sorted(n for n in dir(run_probes) if n.startswith("_race_"))


def probe_source_with_helpers(probe):
    """Source of a probe, plus the shared T242 race helpers when the probe is a race probe."""
    src = inspect.getsource(probe)
    if probe in RACE_PROBES:
        src += "".join(inspect.getsource(getattr(run_probes, n)) for n in race_helper_names())
    return src


def test_probe_1_tests_update_specifically():
    src = inspect.getsource(probe_1_table_access_denied)
    assert "UPDATE" in src, "probe_1 does not test UPDATE statements!"
    assert "UPDATE {table}" in src or "UPDATE " in src


def test_probe_1_denies_insert_only_by_privilege():
    src = inspect.getsource(probe_1_table_access_denied)
    assert "NotNullViolation" not in src, "a NOT NULL error would mean the INSERT privilege check passed"
    assert "InsufficientPrivilege" in src


def test_probe_2_checks_malformed_full_ballot():
    src = inspect.getsource(probe_2_invalid_ballot)
    assert "malformed" in src


def test_probe_8_checks_all_security_definer_functions():
    src = inspect.getsource(probe_8_temp_table_shadowing)
    assert "prosecdef" in src, "probe 8 does not inspect prosecdef functions!"


def test_matric_probes_do_not_use_codes_or_sender():
    for probe in (
        probe_2_invalid_ballot,
        probe_3_concurrent_double_submit,
        probe_11_matric_only_login,
        probe_voter_login_invalid_credentials,
        probe_30_cast_vote_login_race,
    ):
        src = probe_source_with_helpers(probe)
        assert "compute_code_hmac" not in src, probe.__name__
        assert "sender_" not in src, probe.__name__
        if probe not in (probe_11_matric_only_login, probe_voter_login_invalid_credentials):
            assert "voting_code" not in src, probe.__name__
        assert "voter_login(%s, NULL" in src or "voter_login(%s, %s" in src, probe.__name__


def test_probe_11_proves_code_argument_ignored_and_first_session_voided():
    src = inspect.getsource(probe_11_matric_only_login)
    assert "voter_login(%s, NULL" in src
    assert "voter_login(%s, %s" in src
    assert "invalid_session" in src
    assert "voting_code" in src


def test_probe_11_proves_canonically_equivalent_matric_logs_in():
    """T237: Probe 11 logs in with canonically equivalent spellings and rejects non-equivalent ones."""
    src = inspect.getsource(probe_11_matric_only_login)
    assert "internal_normalize_matric" in src
    assert "u00a0" in src and "u3000" in src
    assert "0xFEE0" in src
    assert "canonically equivalent" in src
    assert "invalid_credentials" in src


def test_race_probes_use_independent_real_voter_app_connections_and_token_hashes():
    helpers = "".join(inspect.getsource(getattr(run_probes, n)) for n in race_helper_names())
    assert "runner.voter_url" in helpers
    assert "generate_session_token" in helpers
    for probe in RACE_PROBES:
        src = probe_source_with_helpers(probe)
        assert "voter_login(%s, NULL" in src, probe.__name__
        assert "cast_vote(%s, %s::jsonb)" in src, probe.__name__
        # The second token must be a different hash from the first one.
        assert "second_hash" in src and "first_hash" in src, probe.__name__


def test_probe_3_accepts_only_correlated_outcomes_and_checks_every_position():
    src = probe_source_with_helpers(probe_3_concurrent_double_submit)
    assert '("ok", "already_voted")' in src
    assert '("invalid_session", "ok")' in src
    assert "Surviving second token could not vote" in src
    assert "Uncorrelated login/vote outcome" in src
    # has_voted plus exactly one selection per position; no missing, duplicate, partial or extra row.
    assert "has_voted" in src
    assert "A position has" in src
    assert "Expected {expected_voted * positions} selection rows" in src
    assert "does not match a choice of its own position" in src
    # Same-token duplicate submit remains as a supplemental case.
    assert 'sorted(results) == ["already_voted", "ok"]' in src
    assert "Supplemental" in src


def test_probe_30_has_natural_and_lock_controlled_races_without_sleep_or_session_dml():
    src = probe_source_with_helpers(probe_30_cast_vote_login_race)
    assert "natural_rounds = 20" in src
    assert "_race_controlled(" in src
    assert "login_first=True" in src and "login_first=False" in src
    assert "FOR NO KEY UPDATE" in src
    # Observed blocking is the ordering proof: pg_locks waits, not elapsed time.
    assert "pg_locks" in src and "NOT granted" in src and "pg_blocking_pids" in src
    assert "sleep" not in src
    # No direct owner DML on voter_session; the real second login performs the void.
    lowered = " ".join(src.lower().split())
    for forbidden in ("update voter_session", "insert into voter_session", "delete from voter_session", "truncate voter_session"):
        assert forbidden not in lowered, forbidden
