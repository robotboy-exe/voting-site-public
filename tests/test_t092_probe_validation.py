import os
import pytest
import psycopg
from probes.lib import ProbeRunner

def test_probe_runner_validates_role_and_target_db():
    # If a runner is initialized with a role or db that does not match expectations, validate_connections must fail
    runner = ProbeRunner(
        owner_url="postgresql://voter_app@localhost:5432/voting_probe?host=/tmp",  # wrong role!
        voter_url="postgresql://voter_app@localhost:5432/voting_probe?host=/tmp",
        admin_url="postgresql://admin_app@localhost:5432/voting_probe?host=/tmp",
        allowed_db_names={"voting_probe"}
    )
    with pytest.raises(AssertionError, match="expected schema_owner"):
        runner.validate_connections()

def test_probe_runner_rejects_unapproved_database():
    runner = ProbeRunner(
        owner_url="postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp",  # voting_dev not allowed
        voter_url="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        admin_url="postgresql://admin_app@localhost:5432/voting_dev?host=/tmp",
        allowed_db_names={"voting_probe"}
    )
    with pytest.raises(AssertionError, match="not an approved test database"):
        runner.validate_connections()


def test_probe_runner_needs_no_reporting_connection():
    import inspect

    assert "reporting_url" not in inspect.signature(ProbeRunner.__init__).parameters
    runner = ProbeRunner(
        owner_url="postgresql://schema_owner@localhost:5432/voting_probe?host=/tmp",
        voter_url="postgresql://voter_app@localhost:5432/voting_probe?host=/tmp",
        admin_url="postgresql://admin_app@localhost:5432/voting_probe?host=/tmp",
        allowed_db_names={"voting_probe"},
    )
    # The reporting role is NOLOGIN, so validation succeeding proves no reporting login is attempted.
    assert runner.validate_connections() == "voting_probe"
