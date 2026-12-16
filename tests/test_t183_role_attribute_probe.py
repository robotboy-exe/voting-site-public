"""T183: Probe 53 asserts application-role pg_roles attributes against the least-privilege matrix.

Runs against the throwaway voting_dev database. Seeded defects alter roles on the throwaway cluster through its
superuser and are always reverted in a finally block; the dormant reporting role and a synthetic role are used where
possible. No migration is involved.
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


def superuser(*statements):
    with psycopg.connect("postgresql://postgres@localhost:5432/voting_dev?host=/tmp", autocommit=True) as conn:
        for statement in statements:
            conn.execute(statement)


def test_probe_53_is_registered_once_with_the_registry_number():
    source = inspect.getsource(rp.main)
    assert source.count("probe_53_role_attribute_matrix(runner)") == 1
    assert "\n        53,\n" in source
    assert hasattr(rp, "probe_53_role_attribute_matrix")


def test_matrix_names_every_attribute_and_every_role():
    assert rp._ROLE_ATTRIBUTES == ("rolcanlogin", "rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls", "rolreplication")
    assert set(rp.APPLICATION_ROLE_MATRIX) == {"voter_app", "admin_app", "close_role", "reporting"}
    for role in ("voter_app", "admin_app", "close_role"):
        assert rp.APPLICATION_ROLE_MATRIX[role] == (True, False, False, False, False, False)
    assert rp.APPLICATION_ROLE_MATRIX["reporting"] == (False,) * 6
    for expected in rp.APPLICATION_ROLE_MATRIX.values():
        assert expected[1:] == (False,) * 5  # no elevated attribute for any application role
    assert rp.OWNER_ROLE_MATRIX["schema_owner"][1] is False and rp.OWNER_ROLE_MATRIX["schema_owner"][4:] == (False, False)


def test_probe_is_read_only_and_needs_no_migration():
    source = inspect.getsource(rp.probe_53_role_attribute_matrix)
    assert "conn.read_only = True" in source
    assert "pg_roles" in source and "aclexplode" in source and "pg_auth_members" in source
    lowered = source.lower()
    for forbidden in ("alter role", "create role", "insert into", "update ", "delete from", "grant ", "revoke "):
        assert forbidden not in lowered, forbidden


def test_probe_53_passes_on_the_real_server(runner):
    result = rp.probe_53_role_attribute_matrix(runner)
    assert "4 application roles" in result and "3 live sessions" in result


@pytest.mark.parametrize("attribute,keyword", [
    ("close_role", "CREATEDB"), ("voter_app", "CREATEROLE"), ("admin_app", "BYPASSRLS"), ("voter_app", "REPLICATION"),
])
def test_probe_53_detects_each_forbidden_attribute(runner, attribute, keyword):
    superuser(f"ALTER ROLE {attribute} {keyword}")
    try:
        with pytest.raises(AssertionError, match=attribute):
            rp.probe_53_role_attribute_matrix(runner)
    finally:
        superuser(f"ALTER ROLE {attribute} NO{keyword}")
    rp.probe_53_role_attribute_matrix(runner)


def test_probe_53_detects_reporting_login_and_lost_login(runner):
    superuser("ALTER ROLE reporting LOGIN")
    try:
        with pytest.raises(AssertionError, match="reporting: rolcanlogin"):
            rp.probe_53_role_attribute_matrix(runner)
    finally:
        superuser("ALTER ROLE reporting NOLOGIN")
    superuser("ALTER ROLE close_role NOLOGIN")
    try:
        with pytest.raises(AssertionError, match="close_role: rolcanlogin"):
            rp.probe_53_role_attribute_matrix(runner)
    finally:
        superuser("ALTER ROLE close_role LOGIN")


def test_probe_53_detects_an_unlisted_role_holding_an_application_grant(runner):
    superuser("CREATE ROLE zz_t183_extra NOLOGIN", "GRANT EXECUTE ON FUNCTION public_election_info() TO zz_t183_extra")
    try:
        with pytest.raises(AssertionError, match="zz_t183_extra"):
            rp.probe_53_role_attribute_matrix(runner)
    finally:
        superuser("REVOKE EXECUTE ON FUNCTION public_election_info() FROM zz_t183_extra", "DROP ROLE zz_t183_extra")
    rp.probe_53_role_attribute_matrix(runner)


def test_probe_53_detects_a_role_membership(runner):
    superuser("CREATE ROLE zz_t183_group NOLOGIN CREATEDB", "GRANT zz_t183_group TO voter_app")
    try:
        with pytest.raises(AssertionError, match="member of another role"):
            rp.probe_53_role_attribute_matrix(runner)
    finally:
        superuser("DROP ROLE zz_t183_group")
    rp.probe_53_role_attribute_matrix(runner)
