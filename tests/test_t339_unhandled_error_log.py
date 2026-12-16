"""T339: an unhandled exception leaves a trace in the log, and only the exception type and endpoint.

Constitution IV: no message, form, query string, cookie, path parameter or ballot data may reach a log.
"""
import logging

from test_voter_routes import ADMIN_URL, VOTER_URL
from app import create_app
from app.config import Config

SECRET = "FAKE-SECRET-0123456789-matric-and-choice"


def _app():
    app = create_app(Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=VOTER_URL, database_url_admin=ADMIN_URL,
        election_timezone="Africa/Lagos", max_pool_conn=2, min_pool_conn=1,
    ))

    def boom(item):
        from flask import request
        # Everything a handler could be tempted to log is in the exception message or the request.
        raise ValueError(f"failed for {request.form.get('choice')} {request.args.get('q')} {item}")

    app.add_url_rule("/boom/<item>", "boom_endpoint", boom, methods=["POST"])
    return app


def test_unhandled_exception_logs_type_and_endpoint_but_no_secret(caplog):
    client = _app().test_client()
    client.set_cookie("v_session", SECRET)
    with caplog.at_level(logging.DEBUG):
        res = client.post(f"/boom/{SECRET}?q={SECRET}", data={"choice": SECRET, "matric_number": SECRET})

    assert res.status_code == 500
    assert SECRET.encode() not in res.data
    assert "ValueError" in caplog.text
    assert "boom_endpoint" in caplog.text
    assert SECRET not in caplog.text
    assert "Traceback" not in caplog.text            # no exc_info: a traceback would carry the message
    assert any(r.levelno >= logging.ERROR for r in caplog.records)
