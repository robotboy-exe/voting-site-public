import inspect

import pytest

import app.db as app_db
from app import create_app
from app.config import Config, load_config
from app.db import init_db_pools, close_db_pools, get_voter_connection


def _base_env(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "0" * 32)
    monkeypatch.setenv("VOTING_CODE_HMAC_KEY", "0" * 32)
    monkeypatch.setenv("DATABASE_URL_VOTER", "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp")
    monkeypatch.setenv("DATABASE_URL_ADMIN", "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp")
    monkeypatch.delenv("DATABASE_URL_REPORTING", raising=False)
    monkeypatch.delenv("REPORTING_PASSWORD", raising=False)
    monkeypatch.delenv("APP_WORKERS", raising=False)
    monkeypatch.delenv("PG_MAX_CONNECTIONS", raising=False)


def test_config_validates_connection_pool_budget_and_headroom(monkeypatch):
    # max_connections is 20. Two app workers each hold two role pools (voter, admin), so
    # max_pool_conn=5 requests 2 * 2 * 5 = 20 > 16 and must fail validation.
    _base_env(monkeypatch)
    monkeypatch.setenv("DB_POOL_MAX_CONN", "5")

    with pytest.raises(ValueError, match="Connection pool budget") as excinfo:
        load_config()
    assert "2 workers * 2 pools * 5 max_pool_conn" in str(excinfo.value)


def test_pool_budget_counts_only_voter_and_admin_pools(monkeypatch):
    # 2 workers * 2 pools * 4 = 16 is exactly the allowed budget. With a third (reporting)
    # pool it would be 24 and be refused, so this proves no reporting pool is budgeted.
    _base_env(monkeypatch)
    monkeypatch.setenv("DB_POOL_MAX_CONN", "4")
    cfg = load_config()
    assert cfg.max_pool_conn == 4

    monkeypatch.setenv("DB_POOL_MAX_CONN", "5")
    with pytest.raises(ValueError, match="Connection pool budget"):
        load_config()


def test_no_reporting_credential_or_url_is_required_or_accepted(monkeypatch):
    _base_env(monkeypatch)
    cfg = load_config()
    assert not any("reporting" in field for field in Config.__dataclass_fields__)
    assert not any("reporting" in name for name in vars(cfg))

    # A leftover reporting URL or password in the environment is ignored, never loaded.
    monkeypatch.setenv("DATABASE_URL_REPORTING", "postgresql://reporting@localhost:5432/voting_dev?host=/tmp")
    monkeypatch.setenv("REPORTING_PASSWORD", "ignored")
    cfg2 = load_config()
    assert not any("reporting" in name for name in vars(cfg2))
    assert "reporting" not in repr(cfg2).lower()


def test_no_reporting_pool_connection_helper_route_or_blueprint():
    assert not hasattr(app_db, "_reporting_pool")
    assert not hasattr(app_db, "get_reporting_connection")
    assert "reporting" not in inspect.getsource(app_db.init_db_pools).lower()

    cfg = Config(
        secret_key=b"0" * 32,
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin="postgresql://admin_app@localhost:5432/voting_dev?host=/tmp",
        election_timezone="Africa/Lagos",
    )
    application = create_app(cfg)
    try:
        assert not any("report" in name.lower() for name in application.blueprints)
        assert not any(
            "report" in rule.rule.lower() or "report" in rule.endpoint.lower()
            for rule in application.url_map.iter_rules()
        )
    finally:
        close_db_pools()


def test_db_pool_fixes_read_committed_isolation():
    cfg = Config(
        secret_key=b"0" * 32,
        database_url_voter="postgresql://voter_app@localhost:5432/voting_probe?host=/tmp",
        database_url_admin="postgresql://admin_app@localhost:5432/voting_probe?host=/tmp",
        election_timezone="Africa/Lagos",
        max_pool_conn=2,
        min_pool_conn=1,
    )
    init_db_pools(cfg)
    try:
        with get_voter_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SHOW transaction_isolation;")
                iso = cur.fetchone()[0]
                assert iso.lower() == "read committed"
    finally:
        close_db_pools()
