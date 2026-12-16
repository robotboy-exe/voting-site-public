from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
HARNESS = REPO_ROOT / "scripts" / "run_vm_test_gate.sh"
DEPLOY = REPO_ROOT / "scripts" / "deploy.sh"


def test_vm_gate_parent_is_traversable_before_initdb():
    text = HARNESS.read_text()

    chown_parent = text.index('chown root:postgres "${RUN_ROOT}"')
    chmod_parent = text.index('chmod 0710 "${RUN_ROOT}"')
    traversal_check = text.index('runuser -u postgres -- test -x "${RUN_ROOT}"')
    initdb = text.index('"${PGBIN}/initdb"')

    assert chown_parent < initdb
    assert chmod_parent < initdb
    assert traversal_check < initdb
    assert 'install -d -m 0700 -o postgres -g postgres "${PGDATA}"' in text


def test_vm_gate_isolation_cleanup_and_deploy_integration():
    harness = HARNESS.read_text()
    deploy = DEPLOY.read_text()

    assert 'mount --bind "${EMPTY_ETC}" /etc/voting' in harness
    assert 'mount --bind "${EMPTY_MAIN_SOCKET}" /var/run/postgresql' in harness
    assert 'unshare --mount --net --pid --fork --mount-proc' in harness
    assert '[[ "${RUN_ROOT}" == /var/tmp/voting-t179.*' in harness
    assert 'rm -rf --one-file-system -- "${RUN_ROOT}"' in harness
    assert 'PYTHONPATH="/opt/voting" .venv/bin/pytest -q' in harness
    assert 'PROBE_DATABASE_URL=' in harness
    assert 'PROBE_PG_LOG=${PGLOG}' in harness
    assert harness.index("scripts/check_migration_fingerprints.sh") < harness.index("verify_isolation PYTEST")

    reexec = deploy.index("VOTING_DEPLOY_REEXECED=1")
    normalize = deploy.index("# Step 4: Enforce root:voting")
    gate = deploy.index('"${REPO_ROOT}/scripts/run_vm_test_gate.sh"')
    assert reexec < normalize < gate
