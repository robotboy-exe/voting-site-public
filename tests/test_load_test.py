import importlib.util
import sys
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import parse_qs


SCRIPT = Path(__file__).parents[1] / "scripts" / "load_test.py"
SPEC = importlib.util.spec_from_file_location("load_test", SCRIPT)
load_test = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = load_test
SPEC.loader.exec_module(load_test)


class _Response:
    def __init__(self, status, payload=b"", location=None, cookies=()):
        self.status = status
        self._payload = payload
        self._location = location
        self._cookies = cookies

    def read(self):
        return self._payload

    def getheader(self, name):
        return self._location if name == "Location" else None

    def getheaders(self):
        return [("Set-Cookie", value) for value in self._cookies]


class _Connection:
    responses = []
    requests = []

    def __init__(self, *args, **kwargs):
        self.response_index = 0

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, headers or {}))

    def getresponse(self):
        response = self.responses[self.response_index]
        self.response_index += 1
        return response

    def close(self):
        pass


def _form(*inputs):
    return ("<form>" + "".join(inputs) + "</form>").encode()


def _input(field_type, name, value):
    return f'<input type="{field_type}" name="{name}" value="{value}">'


def test_voter_flow_is_matric_only_and_reviews_before_vote(monkeypatch):
    login = _form(_input("hidden", "csrf_token", "login-csrf"))
    ballot = _form(
        _input("hidden", "csrf_token", "ballot-csrf"),
        _input("radio", "choice_position-a", "choice-a1"),
        _input("radio", "choice_position-a", "choice-a2"),
        _input("radio", "choice_position-b", "choice-b1"),
        _input("radio", "choice_position-b", "choice-b2"),
    )
    review = _form(
        _input("hidden", "csrf_token", "review-csrf"),
        _input("hidden", "choice_position-a", "choice-a2"),
        _input("hidden", "choice_position-b", "choice-b2"),
    )
    _Connection.requests = []
    _Connection.responses = [
        _Response(200, login, cookies=("login_csrf=one; Secure",)),
        _Response(303, location="/ballot", cookies=("v_session=two; Secure",)),
        _Response(200, ballot),
        _Response(200, review),
        _Response(303, location="/done"),
        _Response(200, load_test.DONE_MARKER),
    ]
    monkeypatch.setattr(load_test.http.client, "HTTPConnection", _Connection)

    result = load_test.voter_flow(
        "localhost", 8000, 1.0, "LOAD/2026/0001", choice_index=1,
        expected_positions=2,
    )

    assert result.outcome == "voted"
    assert [request[1] for request in _Connection.requests] == [
        "/", "/login", "/ballot", "/review", "/vote", "/done",
    ]
    login_body = parse_qs(_Connection.requests[1][2].decode())
    assert login_body == {"csrf_token": ["login-csrf"], "matric_number": ["LOAD/2026/0001"]}
    assert "code" not in login_body
    review_body = parse_qs(_Connection.requests[3][2].decode())
    vote_body = parse_qs(_Connection.requests[4][2].decode())
    assert set(review_body) == {"csrf_token", "choice_position-a", "choice_position-b"}
    assert vote_body == {
        "csrf_token": ["review-csrf"],
        "choice_position-a": ["choice-a2"],
        "choice_position-b": ["choice-b2"],
    }


class _Cursor:
    def __init__(self):
        self.calls = []
        self.position = 0
        self.last = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, sql, params=None):
        self.last = " ".join(sql.split())
        self.calls.append((self.last, params))

    def fetchone(self):
        if "INSERT INTO election" in self.last:
            return ("election-id",)
        if "INSERT INTO position" in self.last:
            self.position += 1
            return (f"position-{self.position}",)
        raise AssertionError(f"unexpected fetchone after {self.last}")


class _OwnerConnection:
    def __init__(self):
        self.cur = _Cursor()

    def transaction(self):
        return nullcontext()

    def cursor(self):
        return self.cur


def test_seed_fixture_is_named_candidate_only_and_creates_no_codes(monkeypatch):
    conn = _OwnerConnection()
    monkeypatch.setattr(load_test, "assert_fresh_database", lambda cur: None)
    monkeypatch.setattr(load_test, "force_open_election", lambda cur, window_minutes: None)

    voters = load_test.seed_fixture(conn, 2)
    sql = "\n".join(statement for statement, _ in conn.cur.calls)

    assert voters == ["LOAD/2026/0001", "LOAD/2026/0002"]
    assert "voting_code" not in sql.lower()
    assert "generate_voting_code" not in sql.lower()
    assert "'Abstain'" not in sql
    assert all("Abstain" not in tuple(str(value) for value in (params or ()))
               for _, params in conn.cur.calls)
    assert "INSERT INTO voter (matric_number, name, email)" in sql
    voter_params = [params for statement, params in conn.cur.calls if "INSERT INTO voter" in statement]
    assert voter_params == [
        ("LOAD/2026/0001", "Synthetic Load Voter 0001"),
        ("LOAD/2026/0002", "Synthetic Load Voter 0002"),
    ]


def test_script_has_no_dormant_login_dependency_and_reports_connections():
    source = SCRIPT.read_text()
    assert "VOTING_CODE_HMAC_KEY" not in source
    assert "compute_code_hmac" not in source
    assert "normalize_voting_code" not in source
    assert '"code"' not in source
    assert "ConnectionSampler" in source
    assert "peak client connections" in source


# ---------------------------------------------------------------------------
# T246: 1,500-voter / 50-position fixture, admin reads under load, p95 gates
# ---------------------------------------------------------------------------

import pytest


def test_default_fixture_is_1500_voters_50_positions_and_200_concurrent():
    assert load_test.DEFAULT_ROSTER == 1500
    assert load_test.DEFAULT_POSITIONS == 50 == load_test.MAX_POSITIONS
    assert load_test.DEFAULT_VOTERS == 200
    assert load_test.ADMIN_CONSOLES == 2


def test_build_positions_keeps_the_named_three_and_builds_up_to_fifty_candidate_only_positions():
    assert load_test.build_positions(None) == load_test.POSITIONS
    fifty = load_test.build_positions(50)
    assert len(fifty) == 50
    assert len({title for title, _ in fifty}) == 50
    for _, candidates in fifty:
        assert len(candidates) == 2 and len(set(candidates)) == 2
        assert all("abstain" not in label.lower() for label in candidates)


def test_seed_fixture_seeds_the_full_roster_and_fifty_positions(monkeypatch):
    conn = _OwnerConnection()
    monkeypatch.setattr(load_test, "assert_fresh_database", lambda cur: None)
    monkeypatch.setattr(load_test, "force_open_election", lambda cur, window_minutes: None)

    roster = load_test.seed_fixture(conn, 1500, positions=50)

    statements = [statement for statement, _ in conn.cur.calls]
    assert len(roster) == 1500 and roster[0] == "LOAD/2026/0001" and roster[-1] == "LOAD/2026/1500"
    assert sum("INSERT INTO position" in s for s in statements) == 50
    assert sum("INSERT INTO choice" in s for s in statements) == 100
    assert sum("INSERT INTO voter" in s for s in statements) == 1500
    assert not any("voting_code" in s.lower() for s in statements)


def test_main_refuses_a_roster_smaller_than_the_voters_and_positions_outside_1_to_50(monkeypatch, capsys):
    def refused(*argv):
        monkeypatch.setattr(sys, "argv", ["load_test.py", *argv])
        monkeypatch.setattr(load_test, "connect_owner", lambda url: pytest.fail("must refuse before connecting"))
        return load_test.main()

    assert refused("--voters", "200", "--roster", "199") == 1
    assert refused("--positions", "51") == 1
    assert refused("--positions", "0") == 1
    err = capsys.readouterr().err
    assert "--roster must be at least --voters" in err and "--positions must be from 1 to 50" in err


def _ok_stages(seconds):
    return {stage: [seconds] * 30 for stage in load_test.VOTER_STAGES}


def _ok_admin(seconds):
    return {name: [seconds] * 30 for name in load_test.ADMIN_READS}


def _failed(checks):
    return [label for label, ok in checks if not ok]


def test_limits_pass_just_below_2_seconds_and_100_ms():
    checks = load_test.limit_checks(_ok_stages(1.999), _ok_admin(0.0999))
    assert len(checks) == len(load_test.VOTER_STAGES) + len(load_test.ADMIN_READS)
    assert _failed(checks) == []


def test_voter_stage_p95_of_exactly_2_seconds_fails_and_names_the_stage():
    for stage in load_test.VOTER_STAGES:
        stages = _ok_stages(0.1)
        stages[stage] = [0.1] * 20 + [2.0] * 10  # p95 is 2.0 s
        failed = _failed(load_test.limit_checks(stages, _ok_admin(0.01)))
        assert len(failed) == 1 and stage in failed[0]


def test_admin_read_p95_of_exactly_100_ms_fails_and_names_the_read():
    for name in load_test.ADMIN_READS:
        admin = _ok_admin(0.01)
        admin[name] = [0.01] * 20 + [0.100] * 10
        failed = _failed(load_test.limit_checks(_ok_stages(0.1), admin))
        assert len(failed) == 1 and name in failed[0]


def test_a_missing_stage_or_too_few_admin_samples_fails_rather_than_passes():
    stages = _ok_stages(0.1)
    stages["review"] = []
    assert any("review" in label for label in _failed(load_test.limit_checks(stages, _ok_admin(0.01))))
    admin = _ok_admin(0.01)
    admin["admin_turnout"] = [0.001] * (load_test.MIN_ADMIN_SAMPLES - 1)
    failed = _failed(load_test.limit_checks(_ok_stages(0.1), admin))
    assert len(failed) == 1 and "fewer than" in failed[0]


class _FakeAdminCursor:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return (self.result,)


class _FakeAdminConnection:
    def __init__(self, result):
        self.cur = _FakeAdminCursor(result)

    def cursor(self):
        return self.cur


def _probe(read):
    return load_test.AdminProbe("127.0.0.1", 8000, False, "unused", ("raw-token", b"\x01" * 32), read)


def test_admin_probe_times_ok_database_reads_and_counts_other_statuses_as_failures():
    probe = _probe("admin_live_tally")
    ok = _FakeAdminConnection({"status": "ok", "positions": []})
    probe._database_read(ok, "admin_live_tally")
    assert len(probe.timings["admin_live_tally"]) == 1 and probe.errors == 0
    assert ok.cur.calls == [("SELECT admin_live_tally(%s);", (b"\x01" * 32,))]

    bad = _FakeAdminConnection({"status": "invalid_session"})
    probe._database_read(bad, "admin_live_tally")
    assert probe.errors == 1 and probe.error_reasons == {"admin_live_tally:invalid_session": 1}
    assert len(probe.timings["admin_live_tally"]) == 1  # a failure adds no timing


def test_admin_probe_dashboard_needs_http_200_and_sends_only_the_admin_cookie(monkeypatch):
    seen = []

    def fake_request(conn, method, path, jar, body=None):
        seen.append((method, path, jar.header()))
        return (200 if len(seen) == 1 else 303), None, b""

    monkeypatch.setattr(load_test, "request", fake_request)
    probe = _probe("dashboard")
    jar = load_test.CookieJar({load_test.ADMIN_COOKIE_NAME: "raw-token"})
    probe._dashboard(object(), jar)
    probe._dashboard(object(), jar)
    assert seen == [("GET", "/admin/", "a_session=raw-token")] * 2
    assert len(probe.timings["dashboard"]) == 1
    assert probe.error_reasons == {"dashboard:http_303": 1}


def test_admin_probe_rejects_an_unknown_read():
    with pytest.raises(ValueError):
        _probe("voter_results")


def test_merge_admin_timings_sums_across_consoles():
    a, b = _probe("dashboard"), _probe("dashboard")
    a.timings["dashboard"] += [0.01, 0.02]
    b.timings["dashboard"] += [0.03]
    b._fail("dashboard:http_500")
    merged, errors, reasons = load_test.merge_admin_timings([a, b])
    assert sorted(merged["dashboard"]) == [0.01, 0.02, 0.03]
    assert errors == 1 and reasons == {"dashboard:http_500": 1}


def test_start_admin_sessions_uses_admin_start_session_and_refuses_a_failed_start():
    conn = _FakeAdminConnection({"status": "ok"})
    sessions = load_test.start_admin_sessions(conn, 2)
    assert len(sessions) == 2 and sessions[0][0] != sessions[1][0]
    assert all(len(token_hash) == 32 for _, token_hash in sessions)
    assert [sql for sql, _ in conn.cur.calls] == ["SELECT admin_start_session(%s);"] * 2
    with pytest.raises(SystemExit):
        load_test.start_admin_sessions(_FakeAdminConnection({"status": "invalid"}), 1)


def _report_inputs():
    memory = load_test.MemoryReading(1000.0, 500.0, 0.0, 0.0)
    sampler = load_test.MemorySampler()
    connections = load_test.ConnectionSampler("unused")
    connections.samples, connections.max_client_connections = 5, 3
    results = [
        load_test.VoterResult("voted", "done", {s: 0.1 for s in load_test.VOTER_STAGES})
        for _ in range(30)
    ]
    totals = {
        "registered": 1500, "voted": 30, "selections": 1500, "positions": 50,
        "positions_with_rows": 50, "code_rows": 0, "abstain_choices": 0, "active_sessions": 0,
    }
    return dict(
        results=results, elapsed=1.0, before=memory, after=memory, sampler=sampler,
        connections=connections, totals=totals, expected_voters=30, expected_positions=50,
        expected_roster=1500,
    )


def test_report_passes_when_every_gate_holds_and_fails_on_a_slow_admin_read_or_voter_stage(capsys):
    assert load_test.report(**_report_inputs(), admin_times=_ok_admin(0.01)) == 0

    slow_admin = _ok_admin(0.01)
    slow_admin["admin_live_tally"] = [0.01] * 20 + [0.2] * 10
    assert load_test.report(**_report_inputs(), admin_times=slow_admin) == 1

    inputs = _report_inputs()
    inputs["results"] = [
        load_test.VoterResult("voted", "done", {s: 2.5 for s in load_test.VOTER_STAGES})
        for _ in range(30)
    ]
    assert load_test.report(**inputs, admin_times=_ok_admin(0.01)) == 1

    assert load_test.report(**_report_inputs(), admin_times=_ok_admin(0.01), admin_errors=1) == 1
    out = capsys.readouterr().out
    assert "admin_turnout" in out and "registered voters is 1500" in out


def test_report_prints_no_token_cookie_or_matric(capsys):
    inputs = _report_inputs()
    load_test.report(**inputs, admin_times=_ok_admin(0.01), admin_error_reasons={"dashboard:http_503": 2})
    out = capsys.readouterr().out
    assert "dashboard:http_503: 2" in out
    assert "LOAD/2026" not in out and "a_session" not in out and "raw-token" not in out


def test_script_reads_no_admin_credential_and_never_prints_the_admin_token():
    source = SCRIPT.read_text()
    for forbidden in ("ADMIN_PASSWORD_HASH", "ADMIN_TOTP_SECRET", "verify_totp", "check_password_hash"):
        assert forbidden not in source, forbidden
    assert "print(" in source and "raw_token" not in "".join(
        line for line in source.splitlines() if "print(" in line
    )


def test_done_marker_matches_the_real_done_page_template():
    """The marker the load test waits for must be text the real done page actually contains."""
    template = Path(__file__).parents[1] / "app" / "templates" / "voter" / "done.html"
    assert load_test.DONE_MARKER in template.read_bytes()
    assert b"Successfully" not in load_test.DONE_MARKER
