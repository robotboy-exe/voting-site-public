"""T340: admin login checks the cheap authenticator code first and runs the scrypt password hash only when it matches.

Every failure still returns the same page (same status, same message), so the page reveals nothing about
which factor failed.
"""
import re
from unittest.mock import patch

import pyotp

from app.admin import routes as admin_routes
from test_admin_routes import TEST_PASSWORD, TEST_TOTP_SECRET, app, client  # noqa: F401


def _post(client, app, password, totp):
    csrf = app.csrf_manager.generate_token("admin_login_form")
    return client.post("/admin/login", data={"csrf_token": csrf, "password": password, "totp": totp})


def _normalised(res):
    return re.sub(rb'name="csrf_token" value="[^"]*"', b'name="csrf_token" value="X"', res.data)


def test_a_wrong_code_never_runs_the_password_hash(client, app):  # noqa: F811
    with patch.object(admin_routes, "check_password_hash", wraps=admin_routes.check_password_hash) as hashed:
        res = _post(client, app, TEST_PASSWORD, "000000")      # right password, wrong code
        assert res.status_code == 200 and b"The password or code is wrong." in res.data
        res = _post(client, app, "WrongPassword!", "000000")   # both wrong
        assert res.status_code == 200
        assert hashed.call_count == 0, "the scrypt hash ran although the authenticator code was wrong"


def test_a_right_code_runs_the_hash_once_and_still_checks_the_password(client, app):  # noqa: F811
    code = pyotp.TOTP(TEST_TOTP_SECRET).now()
    with patch.object(admin_routes, "check_password_hash", wraps=admin_routes.check_password_hash) as hashed:
        res = _post(client, app, "WrongPassword!", code)
        assert res.status_code == 200 and "a_session" not in res.headers.get("Set-Cookie", "")
        assert hashed.call_count == 1
        res = _post(client, app, TEST_PASSWORD, code)
        assert res.status_code == 303 and res.headers["Location"] == "/admin/"
        assert hashed.call_count == 2


def test_every_failure_returns_the_same_page(client, app):  # noqa: F811
    code = pyotp.TOTP(TEST_TOTP_SECRET).now()
    wrong_code = "000000" if code != "000000" else "111111"
    pages = [
        _post(client, app, TEST_PASSWORD, wrong_code),      # code wrong
        _post(client, app, "WrongPassword!", code),         # password wrong
        _post(client, app, "WrongPassword!", wrong_code),   # both wrong
        _post(client, app, "", ""),                         # both empty
    ]
    assert {p.status_code for p in pages} == {200}
    assert len({_normalised(p) for p in pages}) == 1
    assert all(b"The password or code is wrong." in p.data for p in pages)
    assert all("Set-Cookie" not in p.headers or "a_session" not in p.headers["Set-Cookie"] for p in pages)
