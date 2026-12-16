import inspect

import pytest

import probes.run_probes as rp


def test_matric_probes_are_registered_and_dormant_sender_probes_are_not():
    source = inspect.getsource(rp.main)

    assert "probe_11_matric_only_login(runner)" in source
    assert "probe_voter_login_invalid_credentials(runner)" in source
    assert "probe_30_cast_vote_login_race(runner)" in source

    assert "probe_sender_daily_cap(runner)" not in source
    assert "probe_31_sender_close_race(runner)" not in source

    assert hasattr(rp, "probe_11_matric_only_login")
    assert hasattr(rp, "probe_voter_login_invalid_credentials")


def test_candidate_only_and_selection_catalog_probes_are_registered():
    source = inspect.getsource(rp.main)

    assert "probe_33_candidate_only_ballot(runner)" in source
    assert "probe_43_selection_catalog(runner)" in source
    assert hasattr(rp, "probe_33_candidate_only_ballot")
    assert hasattr(rp, "probe_43_selection_catalog")

    candidate_source = inspect.getsource(rp.probe_33_candidate_only_ballot)
    assert "choice_is_abstain_false" in candidate_source
    assert "Direct true is_abstain insertion succeeded" in candidate_source
    assert '== "invalid_ballot"' in candidate_source

    catalog_source = inspect.getsource(rp.probe_43_selection_catalog)
    assert '"id", "election_id", "position_id", "choice_id"' in catalog_source
    assert "parsed.version == 4" in catalog_source
    assert '("choice_id",) not in foreign_keys' in catalog_source


def test_two_admin_session_probe_is_registered():
    source = inspect.getsource(rp.main)

    assert "probe_32_two_admin_sessions(runner)" in source
    assert hasattr(rp, "probe_32_two_admin_sessions")

    probe_source = inspect.getsource(rp.probe_32_two_admin_sessions)
    assert "ORDER BY created_at, id" in probe_source
    assert "threading.Barrier(2)" in probe_source


def test_admin_live_tally_probe_is_registered():
    source = inspect.getsource(rp.main)

    assert "probe_5_tally_gating(runner)" in source
    assert hasattr(rp, "probe_5_tally_gating")

    probe_source = inspect.getsource(rp.probe_5_tally_gating)
    assert "admin_live_tally" in probe_source
    assert "refused_writing_transaction" in probe_source


def test_rewritten_probes_have_no_sender_setup():
    for name in (
        "probe_2_invalid_ballot",
        "probe_3_concurrent_double_submit",
        "probe_11_matric_only_login",
        "probe_voter_login_invalid_credentials",
        "probe_30_cast_vote_login_race",
    ):
        source = inspect.getsource(getattr(rp, name))
        assert "sender_" not in source, name
        assert "compute_code_hmac" not in source, name


def test_count_free_pages_and_vote_hardening_probes_are_registered():
    source = inspect.getsource(rp.main)

    assert "probe_19_voter_public_pages_count_free(runner)" in source
    assert "probe_38_vote_post_only_csrf_and_secrecy(runner)" in source

    page_source = inspect.getsource(rp.probe_19_voter_public_pages_count_free)
    assert "Voter routes never inspected" in page_source
    assert "VERIFY_ROSTER_COUNT_LABELS" in page_source
    assert "Scanner missed seeded leak" in page_source

    vote_source = inspect.getsource(rp.probe_38_vote_post_only_csrf_and_secrecy)
    assert 'for method in ("get", "put", "patch", "delete")' in vote_source
    assert "find_choice_leaks(html, choice_labels, choice_ids)" in vote_source
    assert "already-voted resubmit" in vote_source


def test_draft_timing_probe_35_and_companion_probe_41_are_registered():
    source = inspect.getsource(rp.main)

    assert "probe_35_draft_timing_and_close(runner)" in source
    assert "probe_41_draft_admin_window_audit_and_freeze(runner)" in source
    assert "probe_41_configured_official_window" not in source
    assert hasattr(rp, "probe_35_draft_timing_and_close")
    assert hasattr(rp, "probe_41_draft_admin_window_audit_and_freeze")
    assert not hasattr(rp, "probe_41_configured_official_window")

    probe_35 = inspect.getsource(rp.probe_35_draft_timing_and_close)
    # Non-default total/session values, set through the chairman's functions in draft.
    assert "total_window, session_window = 47, 11" in probe_35
    assert "admin_set_schedule" in probe_35 and "admin_set_settings" in probe_35
    # T and T-plus-session boundaries on the database clock, extension-only live changes.
    for needle in ("too_early", "polls_closed", "too_late", "invalid_new_closes_at", "reason_required", "not_draft"):
        assert needle in probe_35, needle
    assert "move_t(-session_seconds + 3)" in probe_35 and "move_t(-session_seconds - 3)" in probe_35
    # Database-clock authority from the catalog, and close waiting proved by observed blocking.
    assert "clock_timestamp()" in probe_35 and "transaction_timestamp" in probe_35
    assert "pg_locks" in probe_35 and "NOT granted" in probe_35
    assert "time.sleep(0.05)" in probe_35 and "wait_until(" in probe_35

    probe_41 = inspect.getsource(rp.probe_41_draft_admin_window_audit_and_freeze)
    assert "is_generated" in probe_41 and "GeneratedAlways" in probe_41
    assert "step_up_required" in probe_41 and "not_draft" in probe_41


def test_probe_56_reconciliation_cutover_is_registered():
    source = inspect.getsource(rp.main)
    assert "probe_56_actual_open_reconciliation_cutover(runner)" in source
    assert hasattr(rp, "probe_56_actual_open_reconciliation_cutover")

    probe_source = inspect.getsource(rp.probe_56_actual_open_reconciliation_cutover)
    for needle in (
        "0057_actual_open_window.sql",
        "interval '30 minutes'",
        "close_election('scheduler')",
        "closes_at = scheduled_opens_at + make_interval(mins => window_minutes)",
        'discrepancy_count\"] == 0',
        'discrepancies\"] == [\"published_window_equals_close\"]',
        "details ? 'timing_rule'",
        "details->>'timing_rule'",
        "reconciliation rewrote",
    ):
        assert needle in probe_source, needle
    assert "psycopg.connect(runner.close_url, autocommit=True)" in probe_source
    assert "runner.close_url or runner.admin_url" not in probe_source

    registry = (rp.REPO_ROOT / "specs/001-online-student-election/contracts/operations.md").read_text()
    assert "| 56 | Actual-open reconciliation migration cutover |" in registry


def test_probe_56_requires_a_close_role_connection():
    class MissingCloseRunner:
        close_url = None

    with pytest.raises(AssertionError, match="requires a close_role connection.*admin_app cannot execute"):
        rp.probe_56_actual_open_reconciliation_cutover(MissingCloseRunner())


def test_probe_57_open_gate_and_concurrency_is_registered():
    source = inspect.getsource(rp.main)
    assert "probe_57_open_gate_and_concurrency(runner)" in source
    assert hasattr(rp, "probe_57_open_gate_and_concurrency")

    probe_source = inspect.getsource(rp.probe_57_open_gate_and_concurrency)
    for needle in (
        'early["status"] == "not_open_yet"',
        "early Open changed election or audit state",
        "threading.Barrier(3)",
        "_race_wait_blocked(watcher, pid)",
        "holder_pid in blocking_pids",
        '["not_draft", "ok"]',
        "SELECT count(*) FROM admin_action WHERE action = 'open'",
        "SELECT count(*) FROM security_event",
        'details["timing_rule"] == "actual_open"',
    ):
        assert needle in probe_source, needle

    registry = (rp.REPO_ROOT / "specs/001-online-student-election/contracts/operations.md").read_text()
    assert "| 57 | Manual Open not-before gate and concurrent-call serialization |" in registry


def test_no_probe_calls_the_retired_owner_official_window_function():
    module_source = inspect.getsource(rp)

    assert "SELECT owner_configure_official_window(" not in module_source
    assert "official_window_mismatch" not in module_source
    assert "voting.official_window_write" not in inspect.getsource(rp.force_open_election)


def test_t242_race_probes_keep_their_registration_and_shared_helpers():
    source = inspect.getsource(rp.main)
    assert "probe_3_concurrent_double_submit(runner)" in source
    assert "probe_30_cast_vote_login_race(runner)" in source
    for name in (
        "_race_voters",
        "_race_first_login",
        "_race_vote",
        "_race_second_login",
        "_race_natural",
        "_race_settle",
        "_race_assert_rows",
        "_race_wait_blocked",
        "_race_controlled",
    ):
        assert hasattr(rp, name), name
    # Neither probe may reintroduce the old single-token, owner-DML controlled interleaving.
    for name in ("probe_3_concurrent_double_submit", "probe_30_cast_vote_login_race"):
        assert "voter_session SET" not in inspect.getsource(getattr(rp, name)), name
    assert "voter_session SET" not in inspect.getsource(rp._race_controlled)


def test_probe_38_refusal_assertion_expects_405_not_any_error():
    vote_source = inspect.getsource(rp.probe_38_vote_post_only_csrf_and_secrecy)
    assert "resp.status_code == 405" in vote_source
    assert "resp.status_code >= 400" not in vote_source


def test_candidate_picture_probes_are_registered_and_cover_the_task_matrix():
    source = inspect.getsource(rp.main)
    assert "probe_36_candidate_picture_validation_serving_and_hash(runner)" in source
    assert "probe_20_csp_and_cache_headers(runner)" in source

    p36 = inspect.getsource(rp.probe_36_candidate_picture_validation_serving_and_hash)
    for reason in ("missing_file", "too_large", "not_webp", "bad_path", "outside_static_root", "digest_mismatch"):
        assert reason in p36, reason
    # Serves the same-origin picture, hashes the exact served bytes and matches the database digest.
    assert "hashlib.sha256(served.data).hexdigest()" in p36
    assert "served_digest == db_digest == digest_a" in p36
    # Digest enters the ballot hash, checked against an independent recomputation.
    assert "_canonical_ballot_hash(cur)" in p36
    assert "digest does not change the ballot hash" in p36
    # Dimensions are reported for operator confirmation.
    assert "webp_dimensions" in p36 and "recorded for operator confirmation" in p36

    p20 = inspect.getsource(rp.probe_20_csp_and_cache_headers)
    assert "img-src" in p20 and "no-store" in p20
    assert "served bytes differ" in p20 and "image/webp" in p20


def test_probe_36_is_in_the_authoritative_registry():
    registry = (rp.REPO_ROOT / "specs/001-online-student-election/contracts/operations.md").read_text()
    assert "| 36 | Candidate-picture validation, serving and hash |" in registry
    assert "| 20 | CSP/cache headers and candidate pictures on voter pages |" in registry


def test_t221_harness_never_requires_or_attempts_a_reporting_login():
    import re
    from pathlib import Path

    repo = Path(rp.__file__).resolve().parent.parent
    for rel in ("probes/lib.py", "probes/run_probes.py"):
        text = (repo / rel).read_text()
        assert "reporting_url" not in text, rel
        assert "PROBE_REPORTING_URL" not in text, rel
        assert "DATABASE_URL_REPORTING" not in text, rel
        assert not re.search(r"\(\s*\"reporting\"\s*,\s*runner\.", text), rel
    for rel in ("scripts/run_vm_test_gate.sh", "scripts/cloud_setup.sh", ".env.example"):
        text = (repo / rel).read_text()
        assert "REPORTING_DB_PASSWORD" not in text, rel
        assert "PROBE_REPORTING_URL" not in text, rel

    from probes.lib import ProbeRunner

    assert "reporting_url" not in inspect.signature(ProbeRunner.__init__).parameters


def test_t221_reporting_probes_use_catalog_assertions():
    for fn in (
        rp.probe_1_table_access_denied,
        rp.probe_21_roles_cannot_disable_guards,
        rp.probe_27_role_allowlist,
    ):
        assert "assert_reporting_dormant" in inspect.getsource(fn), fn.__name__
    assert rp.REPORTING_ALLOWED == set()
    helper = inspect.getsource(rp.assert_reporting_dormant)
    assert "rolcanlogin" in helper
    assert "has_table_privilege" in helper
    assert "has_sequence_privilege" in helper
    assert "has_function_privilege" in helper


def test_t221_probes_24_and_31_are_not_actively_registered_and_28_is_active_only():
    main_source = inspect.getsource(rp.main)
    for forbidden in ("probe_sender_daily_cap", "probe_31_sender_close_race"):
        assert forbidden not in main_source
    assert "run_probe(\n        24," not in main_source
    assert "run_probe(\n        31," not in main_source

    probe_28 = inspect.getsource(rp.probe_28_mutation_to_audit_matrix)
    for dormant in ("helpdesk", "help_desk", "cap_reset", "reset_daily_cap", "request_send", "void_code", "sender_"):
        assert dormant not in probe_28, dormant
    # Certification: exactly one action on success, none on rejection.
    assert 'certify_before_close == 0' in probe_28
    assert '"not_closed"' in probe_28
    assert '"already_certified"' in probe_28
    assert "before + 1" in probe_28


def test_t230_probe_15_backup_restore_is_registered_and_covers_the_task_line():
    source = inspect.getsource(rp.main)
    assert "probe_15_backup_restore(runner)" in source
    # Probe 15 copies voting_probe with TEMPLATE, so it must run before the application pool opens.
    assert source.index("probe_15_backup_restore(runner)") < source.index("probe_1_table_access_denied(runner)")

    p15 = inspect.getsource(rp.probe_15_backup_restore)
    assert "scripts/backup.sh" in p15 and "scripts/retention.sh" in p15
    assert "get_tally()" in p15 and "tally_snapshot" in p15 and "reconciliation_snapshot" in p15
    assert "verify_picture_digests" in p15 and "compare_restored_state" in p15
    assert "no new dump is written" in p15 and "NOT VERIFIED" in p15
    assert "PROBE_ALLOW_PG_DUMP_MISMATCH" in p15

    # The comparators fail on a seeded difference.
    base = {"tally": {("Chair", "A"): 1}, "snapshot_tally": {("Chair", "A"): 1},
            "certified": {"tally": "a", "reconciliation": "b"}}
    rp.compare_restored_state(base, dict(base))
    import pytest
    for broken in ({**base, "tally": {("Chair", "A"): 2}}, {**base, "certified": {"tally": "x", "reconciliation": "b"}}):
        with pytest.raises(AssertionError):
            rp.compare_restored_state(base, broken)


def test_t159_probes_1_and_27_are_registered_with_catalog_derived_scope():
    source = inspect.getsource(rp.main)
    assert "probe_1_table_access_denied(runner)" in source
    assert "probe_27_role_allowlist(runner)" in source
    assert "_t159_public_relations(cur)" in inspect.getsource(rp.probe_1_table_access_denied)
    assert "_t159_public_relations(cur)" in inspect.getsource(rp.probe_27_role_allowlist)
    assert all("(" in sig for sig in rp.VOTER_APP_ALLOWED | rp.ADMIN_APP_ALLOWED | rp.CLOSE_ROLE_ALLOWED)


def test_t183_probe_53_is_registered_and_documented_in_the_registry():
    source = inspect.getsource(rp.main)
    assert "probe_53_role_attribute_matrix(runner)" in source
    registry = (rp.REPO_ROOT / "specs/001-online-student-election/contracts/operations.md").read_text()
    assert "| 53 | Application-role `pg_roles` attributes" in registry
    assert "Probe 58 is the next unallocated" in registry
    # Every registered probe number appears once; 53 must not collide with any other registration.
    import re
    numbers = re.findall(r"run_probe\(\s*(\d+),", source)
    assert len(numbers) == len(set(numbers)), numbers
    assert "53" in numbers


def test_t154_probe_39_is_registered_without_colliding_with_probe_40():
    source = inspect.getsource(rp.main)
    assert "probe_39_append_only_guards(runner)" in source
    assert "run_probe(\n        40," not in source  # Probe 40 is T155's target-VM probe, not built here
    probe = inspect.getsource(rp.probe_39_append_only_guards)
    assert "admin_action" in probe and "security_event" in probe and "TRUNCATE" in probe


def test_voter_timeout_probe_58_is_registered():
    source = inspect.getsource(rp.main)

    assert "probe_58_voter_timeout_and_stale_login(runner)" in source
    assert hasattr(rp, "probe_58_voter_timeout_and_stale_login")

    probe_source = inspect.getsource(rp.probe_58_voter_timeout_and_stale_login)
    assert "voter_expires_at" in probe_source
    assert "About 2 minutes left" in probe_source
    assert "Your time ran out. Log in again." in probe_source
    assert "This page was out of date" in probe_source
    assert "warningSeconds = 120" in probe_source
