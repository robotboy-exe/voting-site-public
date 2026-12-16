"""T154: Probe 39 proves the append-only guards on admin_action and security_event.

Runs against the throwaway voting_dev database. Seeded defects (a disabled trigger, a guard that lets UPDATE through
under the retention setting) are applied by the schema owner and always restored in a finally block. Synthetic rows
only, all rolled back.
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


def owner_exec(*statements):
    with psycopg.connect(url("schema_owner"), autocommit=True) as conn:
        for statement in statements:
            conn.execute(statement)


def test_probe_39_is_registered_once_under_the_registry_number():
    source = inspect.getsource(rp.main)
    assert source.count("probe_39_append_only_guards(runner)") == 1
    assert "\n        39,\n" in source
    registry = (rp.REPO_ROOT / "specs/001-online-student-election/contracts/operations.md").read_text()
    assert "Probes 39 and 40 each retain their single existing meaning" in registry


def test_probe_39_source_covers_the_task_matrix():
    source = inspect.getsource(rp.probe_39_append_only_guards)
    for needle in ("admin_action", "security_event", "UPDATE", "DELETE", "TRUNCATE", "SAVEPOINT t154",
                   "voting.purge_identifying_data", "purge_identifying_data(%s)", "InsufficientPrivilege",
                   "session_replication_role", "conn.rollback()"):
        assert needle in source or needle in str(rp._T154_TABLES), needle
    assert "conn.commit()" not in source


def test_probe_39_passes_and_commits_nothing(runner):
    result = rp.probe_39_append_only_guards(runner)
    assert "28 owner UPDATE/DELETE/TRUNCATE attempts refused" in result
    with psycopg.connect(url("schema_owner"), autocommit=True) as conn:
        for table, column in (("admin_action", "action"), ("security_event", "event_type")):
            assert conn.execute(f"SELECT count(*) FROM {table} WHERE {column} = 'probe39_seed';").fetchone()[0] == 0


@pytest.mark.parametrize("table,trigger", [
    ("admin_action", "trg_admin_action_no_truncate"), ("security_event", "trg_security_event_no_truncate"),
    ("admin_action", "trg_admin_action_no_update_delete"), ("security_event", "trg_security_event_no_update_delete"),
])
def test_probe_39_detects_a_disabled_guard_trigger(runner, table, trigger):
    owner_exec(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}")
    try:
        with pytest.raises(AssertionError, match=trigger):
            rp.probe_39_append_only_guards(runner)
    finally:
        owner_exec(f"ALTER TABLE {table} ENABLE TRIGGER {trigger}")
    rp.probe_39_append_only_guards(runner)


@pytest.mark.parametrize("function,table", [
    ("trg_admin_action_append_only_guard", "admin_action"),
    ("trg_security_event_append_only_guard", "security_event"),
])
def test_probe_39_detects_a_guard_that_allows_update_under_the_retention_setting(runner, function, table):
    with psycopg.connect(url("schema_owner"), autocommit=True) as conn:
        original = conn.execute("SELECT pg_get_functiondef(%s::regprocedure);", (f"{function}()",)).fetchone()[0]
    weakened = original.replace("IF TG_OP = 'DELETE' THEN", "IF TG_OP IN ('DELETE', 'UPDATE') THEN", 1)
    assert weakened != original
    owner_exec(weakened)
    try:
        with pytest.raises(AssertionError):
            rp.probe_39_append_only_guards(runner)
    finally:
        owner_exec(original)
    rp.probe_39_append_only_guards(runner)


def test_probe_39_detects_a_guard_that_ignores_the_exact_setting_value(runner):
    with psycopg.connect(url("schema_owner"), autocommit=True) as conn:
        original = conn.execute("SELECT pg_get_functiondef('trg_security_event_append_only_guard()'::regprocedure);").fetchone()[0]
    weakened = original.replace("= 'active'", "IS NOT NULL", 1)
    assert weakened != original
    owner_exec(weakened)
    try:
        with pytest.raises(AssertionError, match="owner statement was not refused"):
            rp.probe_39_append_only_guards(runner)
    finally:
        owner_exec(original)
    rp.probe_39_append_only_guards(runner)


def test_probe_39_detects_an_application_role_grant(runner):
    owner_exec("GRANT DELETE ON security_event TO admin_app")
    try:
        with pytest.raises(AssertionError):
            rp.probe_39_append_only_guards(runner)
    finally:
        owner_exec("REVOKE DELETE ON security_event FROM admin_app")
    rp.probe_39_append_only_guards(runner)
