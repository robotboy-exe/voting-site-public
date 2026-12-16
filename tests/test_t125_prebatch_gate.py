from pathlib import Path

from app.config import Config


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_active_routes_do_not_import_prebatch_gate():
    for relative in ("app/admin/routes.py", "app/voter/routes.py"):
        source = (REPO_ROOT / relative).read_text(encoding="utf-8")
        assert "validate_prebatch_gate" not in source
        assert "app.prebatch" not in source


def test_active_config_requires_no_code_hmac_or_gmail_credentials():
    fields = set(Config.__dataclass_fields__)
    assert "voting_code_hmac_key" not in fields
    assert "gmail_address" not in fields
    assert "gmail_app_password" not in fields

    source = (REPO_ROOT / "app" / "config.py").read_text(encoding="utf-8")
    assert "VOTING_CODE_HMAC_KEY" not in source
    assert "GMAIL_ADDRESS" not in source
    assert "GMAIL_APP_PASSWORD" not in source


def test_dormant_prebatch_gate_has_no_active_call_site():
    for relative in ("app/admin/routes.py", "app/voter/routes.py", "app/__init__.py"):
        source = (REPO_ROOT / relative).read_text(encoding="utf-8")
        assert "validate_prebatch_gate(" not in source, relative
