"""T159: Probes 1 and 27 deny only by InsufficientPrivilege, key functions by identity signature, derive the
relations from the catalog and fail on seeded privilege defects.

Runs against the throwaway voting_dev database through the real roles. Seeded defects are committed and always
reverted in a finally block; synthetic objects only.
"""
import inspect
import re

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


def owner_exec(*statements):
    with psycopg.connect(url("schema_owner"), autocommit=True) as conn:
        for statement in statements:
            conn.execute(statement)


def test_probe_1_accepts_only_insufficient_privilege_and_uses_the_catalog():
    source = inspect.getsource(rp.probe_1_table_access_denied)
    assert "NotNullViolation" not in source
    assert "InsufficientPrivilege" in source
    assert "except psycopg.Error" in source  # any other error is a failure, never a denial
    assert "_t159_public_relations(cur)" in source
    assert "VOTING_TABLES:" not in source and "for table in VOTING_TABLES" not in source
    catalog = inspect.getsource(rp._t159_public_relations)
    assert "pg_class" in catalog and "'S'" in catalog and "relkind" in catalog
    assert "close_role" in source and "PUBLIC" in source


def test_probe_1_runs_and_covers_every_public_relation(runner):
    result = rp.probe_1_table_access_denied(runner)
    with psycopg.connect(url("schema_owner"), autocommit=True) as conn:
        relations, sequences = rp._t159_public_relations(conn.cursor())
    assert set(rp.VOTING_TABLES) <= set(relations)
    assert f"all {len(relations)} public relations and {len(sequences)} sequences" in result


def test_allowlists_are_keyed_by_full_identity_signature():
    pattern = re.compile(r"^[a-z_0-9]+\(([a-z ]+(,[a-z ]+)*)?\)$")
    for allowed in (rp.VOTER_APP_ALLOWED, rp.ADMIN_APP_ALLOWED, rp.CLOSE_ROLE_ALLOWED):
        assert allowed and all(pattern.match(sig) for sig in allowed), sorted(allowed)
    assert rp.REPORTING_ALLOWED == set()
    assert "cast_vote(bytea,jsonb)" in rp.VOTER_APP_ALLOWED and "cast_vote" not in rp.VOTER_APP_ALLOWED
    assert "close_election(text)" in rp.CLOSE_ROLE_ALLOWED
    assert not rp.VOTER_APP_ALLOWED & {s for s in rp.ADMIN_APP_ALLOWED if s.startswith(("admin_", "certify", "get_"))}


def test_status_helpers():
    assert rp._t159_result_status({"status": "invalid_session"}) == "invalid_session"
    assert rp._t159_result_status({"rows": []}) == "ok"
    assert rp._t159_result_status("polls_closed") == "polls_closed"
    assert rp._t159_result_status("") is None and rp._t159_result_status(None) is None
    assert rp._t159_expected_statuses("admin_status(bytea)") == {"invalid_session"}
    assert rp._t159_expected_statuses("voter_logout(bytea)") is None
    with pytest.raises(AssertionError):
        rp._t159_expected_statuses("mystery_function(bytea)")
    assert len(rp._t159_argument("bytea")) == 32 and rp._t159_argument("uuid") is None


def test_probe_27_invokes_allowed_and_denied_signatures_under_rollback():
    source = inspect.getsource(rp.probe_27_role_allowlist)
    assert "_t159_invoke(" in source and "InsufficientPrivilege" in source
    assert "prokind" in source and "trigger" in source
    assert "has_schema_privilege" in source and "'public'" in source
    invoke = inspect.getsource(rp._t159_invoke)
    assert "conn.rollback()" in invoke and "finally" in invoke


def test_probe_27_runs_and_counts_real_calls(runner):
    result = rp.probe_27_role_allowlist(runner)
    assert "allowed calls returned domain statuses" in result
    assert "denied calls raised InsufficientPrivilege" in result


def test_probe_1_detects_a_seeded_table_grant(runner):
    owner_exec("GRANT INSERT ON tally_snapshot TO voter_app")
    try:
        with pytest.raises(AssertionError, match="tally_snapshot"):
            rp.probe_1_table_access_denied(runner)
    finally:
        owner_exec("REVOKE INSERT ON tally_snapshot FROM voter_app")
    rp.probe_1_table_access_denied(runner)


def test_probe_1_detects_a_seeded_public_grant(runner):
    owner_exec("GRANT SELECT ON selection TO PUBLIC")
    try:
        with pytest.raises(AssertionError, match="selection"):
            rp.probe_1_table_access_denied(runner)
    finally:
        owner_exec("REVOKE SELECT ON selection FROM PUBLIC")


def test_probe_27_detects_an_ungranted_overload_and_a_wrongly_granted_overload(runner):
    owner_exec("CREATE FUNCTION cast_vote(bytea) RETURNS text LANGUAGE sql AS $$ SELECT 'ok' $$")
    try:
        # Same name, different identity: the name-keyed allowlist would have accepted a grant here.
        owner_exec("GRANT EXECUTE ON FUNCTION cast_vote(bytea) TO voter_app")
        with pytest.raises(AssertionError, match=r"cast_vote\(bytea\)"):
            rp.probe_27_role_allowlist(runner)
    finally:
        owner_exec("DROP FUNCTION cast_vote(bytea)")
    rp.probe_27_role_allowlist(runner)


def test_probe_27_detects_a_public_function_grant(runner):
    owner_exec("CREATE FUNCTION zz_t159_probe(int) RETURNS int LANGUAGE sql AS $$ SELECT 1 $$",
               "GRANT EXECUTE ON FUNCTION zz_t159_probe(int) TO PUBLIC")
    try:
        with pytest.raises(AssertionError, match="zz_t159_probe"):
            rp.probe_27_role_allowlist(runner)
    finally:
        owner_exec("DROP FUNCTION zz_t159_probe(int)")
