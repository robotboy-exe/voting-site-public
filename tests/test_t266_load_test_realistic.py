"""T266: the realistic-arrival profile of scripts/load_test.py. Hermetic: no server, no database.

The T246 gate (default profile) must stay exactly as it was; the last section proves that.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "load_test.py"
SPEC = importlib.util.spec_from_file_location("load_test_t266", SCRIPT)
lt = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = lt
SPEC.loader.exec_module(lt)

DEFAULTS = lt.REALISTIC_DEFAULTS


# ---------------------------------------------------------------- schedule


def _schedule(**overrides):
    args = dict(voters=500, burst_voters=400, burst_minutes=15.0, tail_minutes=15.0, seed=7)
    args.update(overrides)
    return lt.build_schedule(**args)


def test_defaults_are_500_voters_400_in_15_minutes_then_15_more():
    assert DEFAULTS["voters"] == 500 and DEFAULTS["burst_voters"] == 400
    assert DEFAULTS["burst_minutes"] == 15 and DEFAULTS["tail_minutes"] == 15
    assert DEFAULTS["think_login"] == (5, 15) and DEFAULTS["think_ballot"] == (45, 150)
    assert DEFAULTS["think_done"] == (2, 5) and DEFAULTS["time_scale"] == 1


def test_schedule_has_the_right_totals_burst_tail_and_bounds():
    offsets = _schedule()
    assert len(offsets) == 500 and offsets == sorted(offsets)
    burst = [t for t in offsets if t < 15 * 60]
    tail = [t for t in offsets if t >= 15 * 60]
    assert len(burst) == 400 and len(tail) == 100
    assert min(offsets) >= 0 and max(offsets) < 30 * 60


def test_same_seed_gives_the_same_schedule_and_another_seed_a_different_one():
    assert _schedule(seed=3) == _schedule(seed=3)
    assert _schedule(seed=3) != _schedule(seed=4)


def test_burst_larger_than_voters_is_clamped_and_zero_burst_is_all_tail():
    small = _schedule(voters=10, burst_voters=400)
    assert len(small) == 10 and all(t < 15 * 60 for t in small)
    tail_only = _schedule(voters=10, burst_voters=0)
    assert all(15 * 60 <= t < 30 * 60 for t in tail_only)


def test_schedule_uses_the_given_window_lengths():
    offsets = _schedule(voters=50, burst_voters=30, burst_minutes=2, tail_minutes=3)
    assert sum(t < 120 for t in offsets) == 30
    assert max(offsets) < 300 and min(t for t in offsets if t >= 120) >= 120


# ---------------------------------------------------------------- pauses


def test_pauses_stay_inside_their_ranges_for_many_voters():
    for index in range(2000):
        pause = lt.draw_pauses(1, index, (5, 15), (45, 150), (2, 5))
        assert 5 <= pause["login"] <= 15
        assert 45 <= pause["ballot"] <= 150
        assert 2 <= pause["done"] <= 5
        assert 52 <= sum(pause.values()) <= 170  # a session of about 1 to 3 minutes


def test_pauses_are_reproducible_and_differ_between_voters():
    first = lt.draw_pauses(1, 5, (5, 15), (45, 150), (2, 5))
    assert first == lt.draw_pauses(1, 5, (5, 15), (45, 150), (2, 5))
    assert first != lt.draw_pauses(1, 6, (5, 15), (45, 150), (2, 5))
    assert first != lt.draw_pauses(2, 5, (5, 15), (45, 150), (2, 5))


def test_time_scale_divides_every_pause():
    plain = lt.draw_pauses(1, 9, (5, 15), (45, 150), (2, 5), 1)
    fast = lt.draw_pauses(1, 9, (5, 15), (45, 150), (2, 5), 20)
    for key in plain:
        assert fast[key] == pytest.approx(plain[key] / 20)


def test_parse_range_accepts_low_high_and_rejects_the_rest():
    assert lt.parse_range("5,15") == (5.0, 15.0)
    assert lt.parse_range("0,0") == (0.0, 0.0)
    for bad in ("15,5", "5", "a,b", "5,15,20", "-1,3", "1,inf", ""):
        with pytest.raises(lt.argparse.ArgumentTypeError):
            lt.parse_range(bad)


# ---------------------------------------------------------------- summary arithmetic


def test_percentiles_and_byte_totals_in_the_request_summary():
    millis = [n / 1000 for n in range(1, 101)]  # 1 ms ... 100 ms
    summary = lt.request_summary(
        {"login": millis, "ballot": [0.5], "vote": []}, {"login": 1000, "ballot": 250}, completed=4
    )
    login = summary["login"]
    assert login["n"] == 100
    assert login["p50"] == pytest.approx(0.050) and login["p95"] == pytest.approx(0.095)
    assert login["p99"] == pytest.approx(0.099) and login["max"] == pytest.approx(0.100)
    assert login["bytes"] == 1000 and login["bytes_per_voter"] == 250
    assert summary["ballot"]["bytes_per_voter"] == 62.5
    assert summary["vote"]["n"] == 0 and summary["vote"]["p99"] == 0.0
    assert set(summary) == set(lt.REQUEST_TYPES)


def test_bytes_per_voter_is_zero_when_nobody_completed():
    assert lt.request_summary({}, {"login": 10}, completed=0)["login"]["bytes_per_voter"] == 0.0


def test_arrivals_per_minute_buckets_measured_offsets():
    assert lt.arrivals_per_minute([]) == []
    assert lt.arrivals_per_minute([0.1, 59.9, 60.0, 61, 185]) == [2, 2, 0, 1]


class _FakeResponse:
    status = 200
    version = 11
    reason = "OK"

    def getheaders(self):
        return [("Content-Type", "text/html"), ("Set-Cookie", "a=b")]


def test_response_bytes_counts_status_line_headers_blank_line_and_body():
    status_line = len("HTTP/1.1 200 OK\r\n")
    headers = len("Content-Type: text/html\r\n") + len("Set-Cookie: a=b\r\n")
    assert lt.response_bytes(_FakeResponse(), b"x" * 100) == status_line + headers + 2 + 100


# ---------------------------------------------------------------- recorder and hooks


def test_recorder_tracks_peaks_5xx_and_failed_requests():
    rec = lt.RealisticRecorder()
    rec.begin("login"); rec.begin("ballot")
    assert rec.peak_in_flight == 2
    rec.end("login", 0.1, 500, 200)
    rec.end("ballot", 0.2, 700, 503)
    rec.begin("vote"); rec.end("vote", None, None, None)
    assert (rec.in_flight, rec.peak_in_flight, rec.server_errors, rec.failed_requests) == (0, 2, 1, 1)
    assert rec.bytes["login"] == 500 and rec.latencies["ballot"] == [0.2] and rec.latencies["vote"] == []
    rec.session_start(); rec.session_start(); rec.session_end(); rec.session_start()
    assert (rec.sessions, rec.peak_sessions) == (2, 2)


class _Resp:
    def __init__(self, status, payload=b"", location=None, cookies=()):
        self.status, self._payload, self._location, self._cookies = status, payload, location, cookies

    def read(self):
        return self._payload

    def getheader(self, name):
        return self._location if name == "Location" else None

    def getheaders(self):
        return [("Set-Cookie", c) for c in self._cookies]


def _form(*inputs):
    return ("<form>" + "".join(inputs) + "</form>").encode()


def _in(kind, name, value):
    return f'<input type="{kind}" name="{name}" value="{value}">'


def _install_fake_http(monkeypatch, events):
    class Conn:
        responses = [
            _Resp(200, _form(_in("hidden", "csrf_token", "c1"))),
            _Resp(303, location="/ballot", cookies=("v_session=s",)),
            _Resp(200, _form(_in("hidden", "csrf_token", "c2"), _in("radio", "choice_p", "a"), _in("radio", "choice_p", "b"))),
            _Resp(200, _form(_in("hidden", "csrf_token", "c3"), _in("hidden", "choice_p", "b"))),
            _Resp(303, location="/done"),
            _Resp(200, lt.DONE_MARKER),
        ]

        def __init__(self, *a, **k):
            self.i = 0

        def request(self, method, path, body=None, headers=None):
            events.append(("request", path))

        def getresponse(self):
            self.i += 1
            return self.responses[self.i - 1]

        def close(self):
            events.append(("close", None))

    monkeypatch.setattr(lt.http.client, "HTTPConnection", Conn)


class _Hooks:
    def __init__(self, events):
        self.events = events
        self.ended = []

    def begin(self, name):
        pass

    def end(self, name, seconds, nbytes, status):
        self.ended.append((name, seconds is not None, nbytes, status))

    def pause(self, name):
        self.events.append(("pause", name))


def test_voter_flow_pauses_login_ballot_and_done_in_place_and_reconnects_after_each(monkeypatch):
    events = []
    _install_fake_http(monkeypatch, events)
    hooks = _Hooks(events)
    result = lt.voter_flow("h", 1, 1.0, "m", 0, 1, hooks=hooks)
    assert result.outcome == "voted"
    # Drop the connection close() calls that http.client flow itself makes; keep order of the rest.
    order = [e for e in events if e[0] in ("request", "pause")]
    assert order == [
        ("request", "/"), ("pause", "login"), ("request", "/login"), ("request", "/ballot"),
        ("pause", "ballot"), ("request", "/review"), ("request", "/vote"), ("request", "/done"),
        ("pause", "done"),
    ]
    # Each pause is followed at once by a connection close so the next request opens a fresh one.
    for position, event in enumerate(events):
        if event[0] == "pause":
            assert events[position + 1] == ("close", None)
    assert [n for n, *_ in hooks.ended] == ["login_form", "login", "ballot", "review", "vote", "done"]
    assert all(timed for _, timed, _, _ in hooks.ended)
    assert [s for *_, s in hooks.ended] == [200, 303, 200, 200, 303, 200]


def test_voter_flow_without_hooks_never_pauses_or_reconnects(monkeypatch):
    events = []
    _install_fake_http(monkeypatch, events)
    assert lt.voter_flow("h", 1, 1.0, "m", 0, 1).outcome == "voted"
    assert [e[0] for e in events].count("pause") == 0
    assert [e for e in events if e[0] == "close"] == [("close", None)]  # only the final close


def test_run_realistic_starts_voters_on_schedule_and_counts_sessions(monkeypatch):
    sleeps = []
    calls = []

    def fake_flow(host, port, timeout, matric, choice_index, expected_positions, use_https=False, hooks=None):
        calls.append((matric, dict(hooks.pauses)))
        hooks.begin("login")
        hooks.end("login", 0.01, 100, 200)
        return lt.VoterResult("voted", "done", {})

    monkeypatch.setattr(lt, "voter_flow", fake_flow)
    monkeypatch.setattr(lt.time, "sleep", lambda s: sleeps.append(s))
    settings = dict(DEFAULTS, burst_voters=3, burst_minutes=0.01, tail_minutes=0.01, time_scale=1000.0)
    settings.pop("voters")
    results, elapsed, recorder, offsets = lt.run_realistic(["a", "b", "c", "d", "e"], "h", 1, 2, settings)
    assert len(results) == 5 and all(r.outcome == "voted" for r in results)
    assert sorted(m for m, _ in calls) == ["a", "b", "c", "d", "e"]
    assert len(recorder.latencies["login"]) == 5 and recorder.sessions == 0 and len(offsets) == 5
    for _, pauses in calls:  # scaled by 1000: far below the unscaled 5 to 15 seconds
        assert pauses["login"] <= 15 / 1000


# ---------------------------------------------------------------- verdict and labelling


def _summary(login=0.1, ballot=0.1, vote=0.1, n=500):
    rows = {name: dict(n=n, p50=0.05, p95=0.1, p99=0.1, max=0.2, bytes=10, bytes_per_voter=1.0)
            for name in lt.REQUEST_TYPES}
    rows["login"]["p95"], rows["ballot"]["p95"], rows["vote"]["p95"] = login, ballot, vote
    return rows


def _totals(voted=500, selections=1500, **extra):
    return dict(registered=1500, voted=voted, selections=selections, active_sessions=0, **extra)


def _fails(completed=500, voters=500, extra_outcomes=None, summary=None, totals=None, errors=0):
    outcomes = {"voted": completed, **(extra_outcomes or {})}
    return lt.realistic_failures(voters, outcomes, summary or _summary(), totals or _totals(completed, completed * 3), 3, errors)


def test_verdict_passes_on_the_proposed_thresholds_including_the_exact_limits():
    assert _fails() == []
    assert _fails(completed=495) == []  # exactly 99 percent
    assert _fails(summary=_summary(login=2.0, ballot=3.0, vote=3.0)) == []


def test_verdict_names_each_failing_item():
    assert any("completion" in f for f in _fails(completed=494, totals=_totals(494, 494 * 3)))
    assert any("5xx" in f for f in _fails(errors=1))
    assert any("5xx" in f for f in _fails(extra_outcomes={"server_error": 2}))
    assert any("login p95" in f for f in _fails(summary=_summary(login=2.001)))
    assert any("ballot p95" in f for f in _fails(summary=_summary(ballot=3.001)))
    assert any("vote p95" in f for f in _fails(summary=_summary(vote=3.001)))
    assert any("no samples" in f for f in _fails(summary=_summary(n=0)))
    assert "duplicate votes" in _fails(extra_outcomes={"already_voted": 1})
    assert "duplicate votes" in _fails(totals=_totals(500, 1503))
    assert "lost votes" in _fails(totals=_totals(499, 1497))
    assert "lost votes" in _fails(totals=_totals(500, 1497))


def _report(capsys, scale=1.0, results=None, steal=None, steal_requested=False, rec=None, positions=3):
    rec = rec or lt.RealisticRecorder()
    results = results if results is not None else [lt.VoterResult("voted", "done", {}) for _ in range(10)]
    for name in lt.REQUEST_TYPES:
        for _ in range(len(results)):
            rec.latencies[name].append(0.1)
            rec.bytes[name] += 100
    code = lt.realistic_report(
        results, 12.5, rec, [0.5, 1.0, 61.0], dict(registered=1500, voted=len(results), selections=len(results) * positions, active_sessions=0),
        expected_voters=len(results), expected_positions=positions, time_scale=scale,
        steal=steal, steal_requested=steal_requested,
    )
    return code, capsys.readouterr().out


def test_scale_other_than_one_is_labelled_and_never_prints_pass_or_a_verdict(capsys):
    for scale in (20.0, 0.5, 1.5):
        code, out = _report(capsys, scale=scale)
        assert code == 0
        assert lt.INVALID_SCALE_LABEL == "NOT A VALID CAPACITY RESULT"
        assert out.count("NOT A VALID CAPACITY RESULT") >= 2
        assert "PASS" not in out and "FAIL" not in out and "REALISTIC" not in out.replace("Realistic-arrival", "")


def test_scale_one_prints_the_verdict_and_no_invalid_label(capsys):
    code, out = _report(capsys, scale=1.0)
    assert code == 0 and "REALISTIC PASS" in out and "NOT A VALID" not in out


def test_scale_one_failure_prints_realistic_fail_with_items(capsys):
    results = [lt.VoterResult("voted", "done", {}) for _ in range(9)] + [lt.VoterResult("timeout", "request", {})]
    code, out = _report(capsys, scale=1.0, results=results)
    assert code == 1 and "REALISTIC FAIL:" in out and "completion 9/10" in out and "timeout: 1" in out


def test_a_scaled_run_with_failures_exits_nonzero_but_still_prints_no_pass(capsys):
    results = [lt.VoterResult("voted", "done", {}) for _ in range(9)] + [lt.VoterResult("http_error", "login", {})]
    code, out = _report(capsys, scale=20.0, results=results)
    assert code == 1 and "PASS" not in out and "http_error: 1" in out


def test_report_prints_counts_only_no_matric_name_or_ballot_content(capsys):
    _, out = _report(capsys)
    for forbidden in ("LOAD/2026", "Synthetic Load Voter", "Candidate", "csrf", "v_session", "choice_"):
        assert forbidden not in out
    for wanted in ("Voters started: 10 of 10; completed: 10", "Peak concurrent voters", "Peak in-flight requests",
                   "p99=", "max=", "minute   0: 2", "minute   1: 1", "per completed voter", "total      "):
        assert wanted in out


# ---------------------------------------------------------------- CPU steal


PROC_STAT = (
    "cpu  100 20 30 700 40 5 5 60 10 0\n"
    "cpu0 50 10 15 350 20 2 3 30 5 0\n"
    "intr 12345\n"
)


def test_parse_cpu_stat_reads_steal_and_total_from_the_aggregate_line():
    assert lt.parse_cpu_stat(PROC_STAT) == (60, 100 + 20 + 30 + 700 + 40 + 5 + 5 + 60)


def test_parse_cpu_stat_rejects_short_garbled_or_missing_lines():
    assert lt.parse_cpu_stat("cpu  1 2 3\n") is None
    assert lt.parse_cpu_stat("cpu  a b c d e f g h\n") is None
    assert lt.parse_cpu_stat("intr 1 2 3\n") is None
    assert lt.parse_cpu_stat("") is None


def test_steal_summary_mean_over_the_span_and_max_interval():
    samples = [(0, 1000), (10, 1100), (40, 1200), (50, 1400)]
    result = lt.steal_summary(samples)
    assert result["mean"] == pytest.approx(100 * 50 / 400)
    assert result["max"] == pytest.approx(30.0)  # 30 steal in 100 total
    assert result["samples"] == 4
    assert lt.steal_summary([(0, 1)]) is None and lt.steal_summary([(0, 5), (0, 5)]) is None


def test_read_cpu_stat_is_none_off_linux_and_for_unreadable_files(monkeypatch, tmp_path):
    good = tmp_path / "stat"
    good.write_text(PROC_STAT)
    monkeypatch.setattr(lt.sys, "platform", "linux")
    assert lt.read_cpu_stat(str(good)) == (60, 960)
    assert lt.read_cpu_stat(str(tmp_path / "missing")) is None
    monkeypatch.setattr(lt.sys, "platform", "darwin")
    assert lt.read_cpu_stat(str(good)) is None


def test_report_says_not_measured_when_steal_was_requested_but_unavailable(capsys):
    _, out = _report(capsys, steal=None, steal_requested=True)
    assert "CPU steal: NOT MEASURED" in out
    _, out = _report(capsys, steal={"mean": 1.234, "max": 5.0, "samples": 7.0}, steal_requested=True)
    assert "mean 1.23 percent, max 5.00 percent (7 samples)" in out
    _, out = _report(capsys)
    assert "steal" not in out.lower()


def test_steal_sampler_collects_samples_and_summarises(monkeypatch):
    readings = iter([(0, 100), (5, 200), (5, 300)])
    monkeypatch.setattr(lt, "read_cpu_stat", lambda: next(readings, (5, 300)))
    sampler = lt.StealSampler(interval=0.01)
    sampler.start()
    lt.time.sleep(0.05)
    sampler.stop()
    sampler.join(timeout=2)
    assert sampler.summary()["max"] == pytest.approx(5.0)


# ---------------------------------------------------------------- T246 gate unchanged


def test_t246_constants_and_default_flags_are_unchanged():
    assert lt.VOTER_PAGE_P95_LIMIT_SECONDS == 2.0 and lt.ADMIN_READ_P95_LIMIT_SECONDS == 0.100
    assert lt.VOTER_STAGES == ("login_form", "login", "ballot", "review", "submit", "confirm")
    assert lt.ADMIN_READS == ("dashboard", "admin_turnout", "admin_live_tally")
    assert (lt.DEFAULT_VOTERS, lt.DEFAULT_ROSTER, lt.DEFAULT_POSITIONS) == (200, 1500, 50)
    assert lt.MIN_ADMIN_SAMPLES == 20 and lt.ADMIN_CONSOLES == 2 and lt.APPROVED_DATABASES == {"voting_load"}
    args = lt.build_parser().parse_args([])
    assert (args.roster, args.positions, args.base_url, args.profile) == (1500, 50, "http://127.0.0.1:8000", "default")
    assert args.voters is None  # resolved to DEFAULT_VOTERS (200) in main for the default profile
    for key in lt.REALISTIC_ONLY_FLAGS:
        assert getattr(args, key) is None, key
    existing = {"--voters", "--roster", "--positions", "--base-url"}
    parser_flags = {opt for action in lt.build_parser()._actions for opt in action.option_strings}
    assert existing <= parser_flags


def test_default_invocation_runs_the_t246_path_and_not_the_realistic_one(monkeypatch):
    seen = {}

    class Info:
        user, dbname = "schema_owner", "voting_load"

    class Conn:
        info = Info()

        def close(self):
            pass

    class Stub:
        def __init__(self, *a, **k):
            self.available, self.samples, self.max_client_connections = True, 1, 1
            self.min_available_mb = self.max_swap_used_mb = 0.0

        def start(self): pass
        def stop(self): pass
        def join(self, timeout=None): pass

    totals = dict(registered=1500, voted=0, selections=0, positions=3, positions_with_rows=0,
                  code_rows=0, abstain_choices=0, active_sessions=0)
    monkeypatch.setattr(lt, "connect_owner", lambda url: Conn())
    monkeypatch.setattr(lt, "seed_fixture", lambda conn, voters, positions=None: [f"M{i}" for i in range(voters)])
    monkeypatch.setattr(lt, "start_admin_sessions", lambda conn, count: [])
    monkeypatch.setattr(lt, "database_totals", lambda conn: totals)
    monkeypatch.setattr(lt, "voter_flow", lambda *a, **k: lt.VoterResult("logged_in", "ballot", {}))
    monkeypatch.setattr(lt, "MemorySampler", Stub)
    monkeypatch.setattr(lt, "ConnectionSampler", Stub)
    monkeypatch.setattr(lt, "run_realistic_profile", lambda *a, **k: pytest.fail("realistic path used"))

    def fake_run_scale(voters, host, port, expected_positions, use_https=False):
        seen["voters"] = len(voters)
        return [], 0.0

    monkeypatch.setattr(lt, "run_scale", fake_run_scale)
    monkeypatch.setattr(lt, "report", lambda *a, **k: seen.setdefault("report", k) and 0)
    monkeypatch.setattr(sys, "argv", ["load_test.py"])
    assert lt.main() == 0
    assert seen["voters"] == 200  # DEFAULT_VOTERS, not the realistic 500
    assert seen["report"]["expected_voters"] == 200 and seen["report"]["expected_roster"] == 1500


def test_realistic_only_flags_are_refused_without_the_profile(monkeypatch, capsys):
    monkeypatch.setattr(lt, "connect_owner", lambda url: pytest.fail("must refuse before connecting"))
    for argv in (["--time-scale", "20"], ["--sample-steal"], ["--seed", "3"], ["--think-login", "1,2"], ["--burst-voters", "5"]):
        monkeypatch.setattr(sys, "argv", ["load_test.py", *argv])
        assert lt.main() == 1
    assert "need --profile realistic" in capsys.readouterr().err


def test_realistic_profile_refuses_bad_settings_before_connecting(monkeypatch, capsys):
    monkeypatch.setattr(lt, "connect_owner", lambda url: pytest.fail("must refuse before connecting"))
    for argv in (["--time-scale", "0"], ["--time-scale", "-2"], ["--burst-minutes", "0"], ["--tail-minutes", "-1"], ["--burst-voters", "-1"]):
        monkeypatch.setattr(sys, "argv", ["load_test.py", "--profile", "realistic", *argv])
        assert lt.main() == 1
    monkeypatch.setattr(sys, "argv", ["load_test.py", "--profile", "realistic", "--voters", "500", "--roster", "100"])
    assert lt.main() == 1  # the existing roster check still applies
    assert "--roster must be at least --voters" in capsys.readouterr().err


def test_realistic_profile_uses_500_voters_by_default_and_the_same_database_guard(monkeypatch):
    seen = {}

    class Info:
        user, dbname = "schema_owner", "voting_load"

    class Conn:
        info = Info()

        def close(self):
            pass

    monkeypatch.setattr(lt, "connect_owner", lambda url: Conn())
    monkeypatch.setattr(lt, "seed_fixture", lambda conn, voters, positions=None: [f"M{i}" for i in range(voters)])
    monkeypatch.setattr(lt, "start_admin_sessions", lambda conn, count: [])
    monkeypatch.setattr(lt, "database_totals", lambda conn: dict(positions=3))
    monkeypatch.setattr(lt, "voter_flow", lambda *a, **k: lt.VoterResult("logged_in", "ballot", {}))
    monkeypatch.setattr(lt, "run_scale", lambda *a, **k: pytest.fail("T246 path used"))

    def fake_profile(conn, owner_url, host, port, use_https, seeded, expected_positions, args, settings):
        seen.update(voters=len(seeded), settings=settings)
        return 0

    monkeypatch.setattr(lt, "run_realistic_profile", fake_profile)
    monkeypatch.setattr(sys, "argv", ["load_test.py", "--profile", "realistic"])
    assert lt.main() == 0
    assert seen["voters"] == 500
    assert seen["settings"]["burst_voters"] == 400 and seen["settings"]["time_scale"] == 1.0

    # The guard in connect_owner is the original one: only voting_load, only schema_owner.
    source = SCRIPT.read_text()
    assert 'APPROVED_DATABASES = {"voting_load"}' in source


def test_documentation_states_the_thresholds_as_proposed_and_not_the_t246_gate():
    text = (Path(__file__).parents[1] / "docs" / "load-test-realistic.md").read_text()
    assert "does not replace or change T246" in text
    assert "proposed" in text.lower()
    assert "--profile realistic" in text and "voting_load" in text
    for phrase in ("99 percent", "2 s", "3 s", "NOT A VALID CAPACITY RESULT"):
        assert phrase in text
