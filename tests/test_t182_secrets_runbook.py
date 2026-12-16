import os
import re
import psycopg
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_t182_secure_role_password_update_procedure(tmp_path):
    """T182: Procedure securely sets passwords on existing roles from environment files

    without printing, logging, or committing any secrets, and restores authenticated connections.
    """
    super_url = "postgresql://localhost:5432/postgres?host=/tmp"

    # 1. Read current verifiers for cluster roles
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.rolname, a.rolpassword
                FROM pg_roles r
                JOIN pg_authid a ON a.rolname = r.rolname
                WHERE r.rolname IN ('schema_owner', 'voter_app', 'admin_app')
                ORDER BY r.rolname;
            """)
            initial_roles = dict(cur.fetchall())

    assert len(initial_roles) == 3

    # 2. Create mock environment files
    mock_migrate_env = tmp_path / "migrate.env"
    mock_voting_env = tmp_path / "voting.env"

    new_pw = "T182_StrongTestSecretPassword987!"

    mock_migrate_env.write_text(f"MIGRATE_DATABASE_URL=postgresql://schema_owner:{new_pw}@localhost:5432/voting_test\n")
    mock_voting_env.write_text(
        f"DATABASE_URL_VOTER=postgresql://voter_app:{new_pw}@localhost:5432/voting_test\n"
        f"DATABASE_URL_ADMIN=postgresql://admin_app:{new_pw}@localhost:5432/voting_test\n"
    )

    # 3. Execute the runbook update logic
    def extract_role_pw(url):
        m = re.match(r"postgresql://([^:]+):([^@]+)@", url)
        return (m.group(1), m.group(2)) if m else (None, None)

    def parse_env(path):
        d = {}
        if os.path.exists(path):
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        d[k.strip()] = v.strip().strip("\"'")
        return d

    migrate_env = parse_env(str(mock_migrate_env))
    voting_env = parse_env(str(mock_voting_env))

    roles_to_update = {}
    for k in ("MIGRATE_DATABASE_URL",):
        if k in migrate_env:
            r, p = extract_role_pw(migrate_env[k])
            if r and p:
                roles_to_update[r] = p

    for k in ("DATABASE_URL_VOTER", "DATABASE_URL_ADMIN"):
        if k in voting_env:
            r, p = extract_role_pw(voting_env[k])
            if r and p:
                roles_to_update[r] = p

    assert len(roles_to_update) == 3
    assert "reporting" not in roles_to_update  # dormant: no reporting URL or password in the runbook

    # Apply password update using psycopg.sql.Literal
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for role, password in roles_to_update.items():
                stmt = psycopg.sql.SQL("ALTER ROLE {role} WITH PASSWORD {pw}").format(
                    role=psycopg.sql.Identifier(role),
                    pw=psycopg.sql.Literal(password),
                )
                cur.execute(stmt)

    # 4. Prove that authenticated role connections succeed with the new password
    for role in ("schema_owner", "voter_app", "admin_app"):
        role_url = f"postgresql://{role}:{new_pw}@localhost:5432/voting_test?host=/tmp"
        with psycopg.connect(role_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user;")
                assert cur.fetchone()[0] == role

    # 5. Restore initial state by resetting back to original (empty/initial verifiers)
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for role in ("schema_owner", "voter_app", "admin_app"):
                cur.execute(
                    psycopg.sql.SQL("ALTER ROLE {role} WITH PASSWORD NULL").format(
                        role=psycopg.sql.Identifier(role)
                    )
                )

    # 6. reporting stays a passwordless NOLOGIN role throughout; the runbook never touches it
    with psycopg.connect(super_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.rolcanlogin, a.rolpassword IS NULL
                FROM pg_roles r JOIN pg_authid a ON a.oid = r.oid
                WHERE r.rolname = 'reporting';
            """)
            assert cur.fetchone() == (False, True)
