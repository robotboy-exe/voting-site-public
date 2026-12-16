import ast
import re
from pathlib import Path

from flask import render_template

from tests.test_voter_routes import app_client  # noqa: F401


UTC_TIME = "2026-11-09T13:00:00+00:00"
READABLE = "Mon 9 Nov 2026, 14:00"
RAW_OUTPUT = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:[A-Za-z0-9_.]+_at|server_time|expires_at|window_resets_at)(?:$|[^A-Za-z0-9_])"
)


def test_every_template_timestamp_output_uses_readable_time():
    failures = []
    for path in sorted(Path("app/templates").rglob("*.html")):
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\{\{(.*?)\}\}", source, re.S):
            expression = match.group(1).strip()
            if not RAW_OUTPUT.search(expression):
                continue
            if "typed.new_closes_at" in expression:
                continue  # machine-format value echoed into the extension input
            before = source[max(0, match.start() - 40):match.start()]
            if expression == "session_expires_at" and before.endswith('data-expires-at="'):
                continue
            if "readable_time" not in expression:
                line = source.count("\n", 0, match.start()) + 1
                failures.append(f"{path}:{line}: {expression}")
    assert failures == []


def test_route_messages_wrap_timestamp_values_in_readable_time():
    failures = []
    for path in (Path("app/admin/routes.py"), Path("app/voter/routes.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for joined in (node for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)):
            for part in joined.values:
                if not isinstance(part, ast.FormattedValue):
                    continue
                expression = ast.unparse(part.value)
                if not RAW_OUTPUT.search(expression):
                    continue
                is_readable = (
                    isinstance(part.value, ast.Call)
                    and isinstance(part.value.func, ast.Name)
                    and part.value.func.id == "readable_time"
                )
                if not is_readable:
                    failures.append(f"{path}:{part.lineno}: {expression}")
    assert failures == []


def test_public_and_dormant_admin_times_convert_to_election_timezone(app_client):
    _, app = app_client
    verify_info = {
        "name": "Synthetic Election",
        "status": "open",
        "scheduled_opens_at": UTC_TIME,
        "opens_at": UTC_TIME,
        "published_closes_at": UTC_TIME,
        "published_window_minutes": 120,
        "grace_minutes": 10,
        "published_at": UTC_TIME,
    }

    with app.test_request_context("/"):
        verify = render_template("voter/verify.html", election=verify_info)
        closed = render_template("voter/closed.html", published_closes_at=UTC_TIME)
        not_open = render_template("voter/not_open.html", scheduled_opens_at=UTC_TIME)
        helpdesk = render_template(
            "admin/helpdesk.html",
            issued_code=True,
            formatted_code="TEST-CODE",
            expires_at=UTC_TIME,
            csrf_token="synthetic",
        )
        codes = render_template(
            "admin/codes.html",
            status={
                "roster_frozen": False,
                "voter_count": 0,
                "codes_issued": 0,
                "codes_sent": 0,
                "codes_pending": 0,
                "codes_failed": 0,
                "last_batch_status": None,
            },
            quota={"sent_last_24h": 0, "cap": 300, "remaining": 300, "window_resets_at": UTC_TIME},
            gate_valid=False,
            gate_reason="synthetic",
            csrf_token="synthetic",
        )

    assert verify.count(READABLE) == 4
    for label, html in (
        ("verify", verify),
        ("closed", closed),
        ("not open", not_open),
        ("help desk", helpdesk),
        ("codes", codes),
    ):
        assert READABLE in html, label
        assert UTC_TIME not in html, label
    assert "Times are in Africa/Lagos." in verify
    assert "(Africa/Lagos)" in closed and "(Africa/Lagos)" in not_open


def test_lifecycle_inputs_keep_machine_timestamp_formats():
    template = Path("app/templates/admin/election.html").read_text(encoding="utf-8")
    routes = Path("app/admin/routes.py").read_text(encoding="utf-8")
    assert 'type="datetime-local"' in template
    assert ".replace(' ', 'T')" in template
    assert 'value="{{ typed.new_closes_at or \'\' }}"' in template
    assert "typed.new_closes_at|readable_time" not in template
    assert "Type it like 2026-11-09 18:00:00." in routes
