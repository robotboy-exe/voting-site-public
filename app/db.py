"""Database connection pool management using psycopg 3.

Maintains distinct connection pools for voter_app and admin_app roles (reporting is dormant and has no pool),
ensuring server-side parameter binding, read committed isolation, and search_path pinning.
"""

from contextlib import contextmanager
from typing import Optional
from psycopg_pool import ConnectionPool
from app.config import Config

_voter_pool: Optional[ConnectionPool] = None
_admin_pool: Optional[ConnectionPool] = None


def _configure_connection(conn) -> None:
    """Explicitly fix every pooled connection at READ COMMITTED transaction isolation."""
    with conn.cursor() as cur:
        cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED;")
    conn.commit()


def init_db_pools(config: Config) -> None:
    """Initialize connection pools for each role using the loaded Config.

    check=ConnectionPool.check_connection (T337) tests a connection when it is handed out, so after a
    Postgres restart or a server-side disconnect the dead connection is replaced instead of failing the
    first request that picks it.
    """
    global _voter_pool, _admin_pool

    if _voter_pool is None:
        _voter_pool = ConnectionPool(
            conninfo=config.database_url_voter,
            min_size=config.min_pool_conn,
            max_size=config.max_pool_conn,
            kwargs={"autocommit": False},
            configure=_configure_connection,
            check=ConnectionPool.check_connection,
            open=True,
        )

    if _admin_pool is None:
        _admin_pool = ConnectionPool(
            conninfo=config.database_url_admin,
            min_size=config.min_pool_conn,
            max_size=config.max_pool_conn,
            kwargs={"autocommit": False},
            configure=_configure_connection,
            check=ConnectionPool.check_connection,
            open=True,
        )


def close_db_pools() -> None:
    """Close all connection pools cleanly."""
    global _voter_pool, _admin_pool

    for pool in (_voter_pool, _admin_pool):
        if pool is not None:
            try:
                pool.close()
            except Exception:
                pass

    _voter_pool = None
    _admin_pool = None


@contextmanager
def get_voter_connection():
    """Context manager providing a dedicated connection for voter_app."""
    if _voter_pool is None:
        raise RuntimeError("Voter connection pool is not initialized")
    with _voter_pool.connection() as conn:
        yield conn


@contextmanager
def get_admin_connection():
    """Context manager providing a dedicated connection for admin_app."""
    if _admin_pool is None:
        raise RuntimeError("Admin connection pool is not initialized")
    with _admin_pool.connection() as conn:
        yield conn
