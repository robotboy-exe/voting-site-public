import os
import zoneinfo
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Config:
    secret_key: bytes
    database_url_voter: str
    database_url_admin: str
    election_timezone: str
    admin_password_hash: Optional[str] = None
    admin_totp_secret: Optional[str] = None
    voting_url: Optional[str] = None
    demo_banner: Optional[str] = None
    max_pool_conn: int = 5
    min_pool_conn: int = 1


def load_config() -> Config:
    """
    Load configuration from environment variables and validate all required values.
    Raises ValueError with a clear explanation if any required setting is missing or invalid.
    """
    # SECRET_KEY (Flask session & CSRF signing)
    raw_secret_key = os.environ.get("SECRET_KEY", "").strip()
    if not raw_secret_key:
        raise ValueError("SECRET_KEY environment variable is required")
    # Allow hex, base64 or raw utf-8 string (minimum 32 bytes effective length)
    secret_key = raw_secret_key.encode("utf-8")
    if len(secret_key) < 32:
        raise ValueError("SECRET_KEY must be at least 32 bytes long")

    # Database URLs
    database_url_voter = os.environ.get("DATABASE_URL_VOTER", "").strip()
    database_url_admin = os.environ.get("DATABASE_URL_ADMIN", "").strip()

    if not database_url_voter:
        raise ValueError("DATABASE_URL_VOTER is required")
    if not database_url_admin:
        raise ValueError("DATABASE_URL_ADMIN is required")

    # ELECTION_TIMEZONE
    election_timezone = os.environ.get("ELECTION_TIMEZONE", "Africa/Lagos").strip()
    try:
        zoneinfo.ZoneInfo(election_timezone)
    except Exception as e:
        raise ValueError(f"Invalid ELECTION_TIMEZONE: {election_timezone}") from e

    # Optional / phase-dependent secrets
    admin_password_hash = os.environ.get("ADMIN_PASSWORD_HASH", "").strip() or None
    admin_totp_secret = os.environ.get("ADMIN_TOTP_SECRET", "").strip() or None
    voting_url = os.environ.get("VOTING_URL", "").strip() or None
    demo_banner = os.environ.get("DEMO_BANNER", "").strip() or None

    max_pool_conn = int(os.environ.get("DB_POOL_MAX_CONN", "2"))
    min_pool_conn = int(os.environ.get("DB_POOL_MIN_CONN", "1"))

    # Connection pool budget validation:
    # PostgreSQL max_connections = 20. Non-app headroom (close timer, probes, migrations, superuser) is at least 4 connections.
    # The application runs up to 2 Gunicorn workers, each maintaining 2 role pools (voter, admin). The dormant reporting
    # role has no pool, URL or password.
    # Total potential application connections = 2 workers * 2 pools * max_pool_conn.
    # This aggregate must not exceed 16, leaving at least 4 connections of non-app headroom.
    max_app_workers = int(os.environ.get("APP_WORKERS", "2"))
    total_app_conn_budget = max_app_workers * 2 * max_pool_conn
    pg_max_connections = int(os.environ.get("PG_MAX_CONNECTIONS", "20"))
    min_headroom = 4
    if total_app_conn_budget > (pg_max_connections - min_headroom):
        raise ValueError(
            f"Connection pool budget exceeded: {total_app_conn_budget} aggregate connections requested "
            f"({max_app_workers} workers * 2 pools * {max_pool_conn} max_pool_conn), which leaves fewer than "
            f"{min_headroom} headroom connections below PostgreSQL max_connections ({pg_max_connections})."
        )

    return Config(
        secret_key=secret_key,
        database_url_voter=database_url_voter,
        database_url_admin=database_url_admin,
        election_timezone=election_timezone,
        admin_password_hash=admin_password_hash,
        admin_totp_secret=admin_totp_secret,
        voting_url=voting_url,
        demo_banner=demo_banner,
        max_pool_conn=max_pool_conn,
        min_pool_conn=min_pool_conn,
    )
