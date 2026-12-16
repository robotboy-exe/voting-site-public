"""T064: GET /healthz checks the voter pool with SELECT 1 and leaks no metadata."""
import pytest
import psycopg

from app import create_app, db as app_db
from app.config import Config

VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"
ADMIN_URL = "postgresql://admin_app@localhost:5432/voting_dev?host=/tmp"


@pytest.fixture
def app():
    cfg = Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL,
        database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos",
        max_pool_conn=2,
        min_pool_conn=1,
    )
    application = create_app(cfg)
    yield application
    app_db.close_db_pools()


def test_healthz_ok_runs_only_select_1_on_the_voter_pool(app, monkeypatch):
    import app.voter.routes as routes

    executed = []
    real = routes.get_voter_connection

    class Recorder:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self):
            outer = self
            cur = outer.conn.cursor()

            class Cur:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *exc):
                    cur.close()
                    return False

                def execute(self_inner, sql, params=None):
                    executed.append((str(sql).strip(), params))
                    return cur.execute(sql, params)

                def fetchone(self_inner):
                    return cur.fetchone()

            return Cur()

    def wrapped():
        ctx = real()
        conn = ctx.__enter__()
        try:
            yield_conn = Recorder(conn)
        except Exception:
            ctx.__exit__(None, None, None)
            raise

        class Ctx:
            def __enter__(self):
                return yield_conn

            def __exit__(self, *exc):
                return ctx.__exit__(*exc)

        return Ctx()

    monkeypatch.setattr(routes, "get_voter_connection", wrapped)
    resp = app.test_client().get("/healthz")
    assert resp.status_code == 200
    assert resp.get_data(as_text=True) == "ok"
    assert resp.mimetype == "text/plain"
    assert executed == [("SELECT 1;", None)], executed


def test_healthz_is_unauthenticated_and_not_cached(app):
    resp = app.test_client().get("/healthz")  # no cookie, no CSRF, no election state needed
    assert resp.status_code == 200
    assert "no-store" in resp.headers["Cache-Control"]
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


def test_healthz_503_with_fixed_body_when_the_database_fails(app, monkeypatch):
    import app.voter.routes as routes

    secret = "password=hunter2 host=10.9.8.7 PostgreSQL 18.6 SELECT secret"

    def boom():
        raise psycopg.OperationalError(secret)

    monkeypatch.setattr(routes, "get_voter_connection", boom)
    resp = app.test_client().get("/healthz")
    assert resp.status_code == 503
    body = resp.get_data(as_text=True)
    assert body == "unavailable"
    for fragment in ("hunter2", "10.9.8.7", "PostgreSQL", "password", "SELECT", "Traceback"):
        assert fragment not in body
        assert fragment not in str(resp.headers)


def test_healthz_503_when_the_voter_pool_is_not_initialized(app):
    app_db.close_db_pools()  # get_voter_connection now raises RuntimeError
    resp = app.test_client().get("/healthz")
    assert resp.status_code == 503
    assert resp.get_data(as_text=True) == "unavailable"


def test_healthz_is_get_only_and_names_no_version(app):
    client = app.test_client()
    assert client.post("/healthz").status_code == 405
    resp = client.get("/healthz")
    lowered = (resp.get_data(as_text=True) + str(resp.headers)).lower()
    for fragment in ("postgres", "psycopg", "flask", "werkzeug", "python", "version"):
        assert fragment not in lowered, fragment


def test_healthz_source_touches_no_election_table_or_function():
    import ast
    import inspect
    import textwrap
    import app.voter.routes as routes

    func = ast.parse(textwrap.dedent(inspect.getsource(routes.healthz))).body[0]
    strings = [n.value for stmt in func.body[1:] for n in ast.walk(stmt)
               if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    sql = [x for x in strings if x.strip().upper().startswith("SELECT")]
    assert sql == ["SELECT 1;"], sql
    called = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
              for stmt in func.body[1:] for n in ast.walk(stmt) if isinstance(n, ast.Call)}
    assert "execute" in called and not ({"render_template", "redirect"} & called)
