import inspect

import pytest

from probes.lib import ProbeRunner
from probes.run_probes import (
    _assert_no_sensitive_values,
    _assert_scanner_detects_seeded_leak,
    probe_10_log_secrecy,
)


def _runner() -> ProbeRunner:
    return ProbeRunner(
        owner_url="postgresql://schema_owner@localhost:5432/voting_probe?host=/tmp",
        voter_url="postgresql://voter_app@localhost:5432/voting_probe?host=/tmp",
        admin_url="postgresql://admin_app@localhost:5432/voting_probe?host=/tmp",
        allowed_db_names={"voting_probe"},
    )


def test_probe_10_fails_when_log_evidence_missing(monkeypatch):
    monkeypatch.setenv("PROBE_PG_LOG", "/tmp/nonexistent_postgres.log")
    with pytest.raises(AssertionError, match="PostgreSQL log evidence is unavailable"):
        probe_10_log_secrecy(_runner())


@pytest.mark.parametrize(
    "source",
    ["PostgreSQL server logfile", "pg_stat_activity", "Caddy journal", "voting.service journal"],
)
def test_every_scanner_fails_on_a_seeded_leak(source):
    sensitive = {"SECRETLOG999", "RUN/2026/0001", "00000000-0000-0000-0000-000000000000"}
    with pytest.raises(AssertionError, match=f"Sensitive value exposed in {source}"):
        _assert_no_sensitive_values("clean line\nSEEDED LEAK: SECRETLOG999\n", sensitive, source)


@pytest.mark.parametrize(
    "source",
    ["PostgreSQL server logfile", "pg_stat_activity", "Caddy journal", "voting.service journal"],
)
def test_scanner_self_check_proves_seeded_leak_detection(source):
    sensitive = {"SECRETLOG999", "RUN/2026/0001"}
    _assert_scanner_detects_seeded_leak(sensitive, source)


def test_scanner_accepts_clean_evidence():
    _assert_no_sensitive_values("connection authorized\ncheckpoint complete\n", {"SECRETLOG999"}, "PostgreSQL server logfile")


def test_probe_10_exercises_deployed_canaries_without_sender_or_reporting_connections():
    source = inspect.getsource(probe_10_log_secrecy)

    assert '"matric_number": matric' in source
    assert 'f"choice_{positions[0][\'id\']}"' in source
    assert 'headers={"Cookie": f"v_session={raw_tok}"}' in source
    assert '"code_canary": secret_code' in source
    assert "runner.reporting_url" not in source
    assert "runner.admin_url" not in source
    assert "sender_" not in source
