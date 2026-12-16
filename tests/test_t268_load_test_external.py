"""T268: external mode of scripts/load_test.py and scripts/make_synthetic_roster.py.

Hermetic: the portal is a stub HTTP server on 127.0.0.1 and http.client.HTTPSConnection is replaced by a
connection to that stub, so no TLS, no network beyond loopback and no database are used. Nothing here
talks to a real server.
"""

import csv
import importlib.util
import io
import re
import sys
import threading
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

ROOT = Path(__file__).parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


lt = _load("load_test_t268", "load_test.py")
gen = _load("make_synthetic_roster_t268", "make_synthetic_roster.py")

HOST = "rehearsal.example.org"
BASE = f"https://{HOST}"


# ---------------------------------------------------------------- stub portal


class Portal:
    def __init__(self, positions=2, already_voted=False, fail_vote_status=None):
        self.positions = positions
        self.already_voted = already_voted
        self.fail_vote_status = fail_vote_status
        self.logins = []
        self.votes = 0
        self.paths = []
        self.lock = threading.Lock()


def _handler(portal):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, status, body=b"", location=None):
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _form(self, inner):
            return f"<form>{inner}</form>".encode()

        def do_GET(self):
            with portal.lock:
                portal.paths.append(("GET", self.path))
            if self.path == "/":
                self._send(200, self._form('<input type="hidden" name="csrf_token" value="t">'))
            elif self.path == "/ballot":
                radios = "".join(
                    f'<input type="radio" name="choice_{n}" value="a{n}">'
                    f'<input type="radio" name="choice_{n}" value="b{n}">'
                    for n in range(portal.positions)
                )
                self._send(200, self._form('<input type="hidden" name="csrf_token" value="b">' + radios))
            elif self.path == "/done":
                self._send(200, b"<h2>Vote Recorded</h2>")
            else:
                self._send(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            fields = parse_qs(self.rfile.read(length).decode())
            with portal.lock:
                portal.paths.append(("POST", self.path))
            if self.path == "/login":
                if portal.already_voted:
                    self._send(200, b"<p>Vote Already Recorded</p>")
                    return
                with portal.lock:
                    portal.logins.append(fields.get("matric_number", [""])[0])
                self._send(303, location="/ballot")
            elif self.path == "/review":
                hidden = '<input type="hidden" name="csrf_token" value="r">' + "".join(
                    f'<input type="hidden" name="choice_{n}" value="{fields[f"choice_{n}"][0]}">'
                    for n in range(portal.positions)
                )
                self._send(200, self._form(hidden))
            elif self.path == "/vote":
                if portal.fail_vote_status:
                    self._send(portal.fail_vote_status)
                    return
                with portal.lock:
                    portal.votes += 1
                self._send(303, location="/done")
            else:
                self._send(404)

    return Handler


@pytest.fixture
def portal(monkeypatch):
    state = Portal()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    requested = []

    def fake_https(host, port, timeout=None):
        requested.append((host, port))
        import http.client
        return http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

    monkeypatch.setattr(lt.http.client, "HTTPSConnection", fake_https)
    # No database may be touched in external mode.
    monkeypatch.setattr(lt, "connect_owner", lambda url: pytest.fail("database access in external mode"))
    monkeypatch.setattr(lt, "seed_fixture", lambda *a, **k: pytest.fail("seeding in external mode"))
    monkeypatch.setattr(lt, "database_totals", lambda *a, **k: pytest.fail("database check in external mode"))
    monkeypatch.setattr(lt.psycopg, "connect", lambda *a, **k: pytest.fail("psycopg.connect in external mode"))
    state.requested = requested
    yield state
    server.shutdown()
    server.server_close()


def matric_file(tmp_path, lines):
    path = tmp_path / "matrics.txt"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def good_matrics(n=5):
    return [f"RUN/2026/{i:04d}" for i in range(51, 51 + n)]


FAST = ["--think-login", "0,0", "--think-ballot", "0,0", "--think-done", "0,0",
        "--burst-minutes", "0.001", "--tail-minutes", "0.001"]


def run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["load_test.py", *argv])
    return lt.main()


def external(tmp_path, matrics=None, base=BASE, confirm=HOST, extra=()):
    argv = ["--profile", "realistic", "--external", "--matric-file",
            matric_file(tmp_path, matrics or good_matrics()), "--base-url", base]
    if confirm is not None:
        argv += ["--confirm-rehearsal-host", confirm]
    return [*argv, *FAST, *extra]


# ---------------------------------------------------------------- guards


@pytest.mark.parametrize("bad", [
    "RUN/2026/0051 ", " RUN/2026/0051", "run/2026/0051", "RUN/2025/0051", "RUN/2026/051",
    "RUN/2026/00510", "RUN/2026/00a1", "RUN/2026/0051/", "ART/2026/0051", "123456", "RUN/2026/0051\tx",
])
def test_any_matric_outside_the_synthetic_pattern_is_refused_before_a_request(portal, monkeypatch, tmp_path, capsys, bad):
    assert run(monkeypatch, *external(tmp_path, ["RUN/2026/0051", bad])) == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "line 2" in err and "RUN/2026/NNNN" in err
    assert bad.strip() not in err or bad.strip() == "RUN/2026/0051"  # the offending value is not echoed
    assert portal.paths == [] and portal.requested == []


def test_one_bad_matric_among_many_good_ones_sends_nothing(portal, monkeypatch, tmp_path):
    lines = good_matrics(40) + ["S1234567"] + good_matrics(5)
    assert run(monkeypatch, *external(tmp_path, lines)) == 1
    assert portal.paths == []


def test_duplicate_empty_and_missing_matric_files_are_refused(portal, monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, *external(tmp_path, ["RUN/2026/0051", "RUN/2026/0051"])) == 1
    assert "repeats" in capsys.readouterr().err
    assert run(monkeypatch, *external(tmp_path, [""])) == 1
    assert "no matric" in capsys.readouterr().err
    argv = external(tmp_path)
    argv[argv.index("--matric-file") + 1] = str(tmp_path / "missing.txt")
    assert run(monkeypatch, *argv) == 1
    assert "cannot read" in capsys.readouterr().err
    assert portal.paths == []


def test_matric_file_needs_the_flag(portal, monkeypatch, capsys):
    argv = ["--profile", "realistic", "--external", "--base-url", BASE, "--confirm-rehearsal-host", HOST]
    assert run(monkeypatch, *argv) == 1
    assert "--matric-file" in capsys.readouterr().err


def test_confirmation_flag_is_required(portal, monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, *external(tmp_path, confirm=None)) == 1
    assert "--confirm-rehearsal-host" in capsys.readouterr().err
    assert portal.paths == [] and portal.requested == []


@pytest.mark.parametrize("confirm", ["other.example.org", "example.org", f"{HOST}:443", f"{HOST}.", "https://" + HOST, ""])
def test_confirmation_must_equal_the_base_url_host(portal, monkeypatch, tmp_path, capsys, confirm):
    assert run(monkeypatch, *external(tmp_path, confirm=confirm)) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert portal.paths == []


def test_confirmation_may_not_differ_by_a_lookalike_port_or_path(portal, monkeypatch, tmp_path, capsys):
    for base in (f"{BASE}/admin", f"{BASE}?x=1", f"https://user:pw@{HOST}"):
        assert run(monkeypatch, *external(tmp_path, base=base)) == 1
    assert portal.paths == []


@pytest.mark.parametrize("base", [f"http://{HOST}", "http://127.0.0.1:8000", HOST, f"ftp://{HOST}"])
def test_https_is_required_in_external_mode(portal, monkeypatch, tmp_path, capsys, base):
    confirm = urlparse_host(base)
    assert run(monkeypatch, *external(tmp_path, base=base, confirm=confirm)) == 1
    assert "https" in capsys.readouterr().err
    assert portal.paths == []


def urlparse_host(base):
    from urllib.parse import urlsplit
    return urlsplit(base).hostname or "x"


def test_external_needs_the_realistic_profile(portal, monkeypatch, tmp_path, capsys):
    argv = [a for a in external(tmp_path) if a not in ("--profile", "realistic")]
    assert run(monkeypatch, *argv) == 1
    assert "--profile realistic" in capsys.readouterr().err


def test_external_flags_are_refused_without_external(portal, monkeypatch, tmp_path, capsys):
    for flags in (["--matric-file", matric_file(tmp_path, good_matrics())],
                  ["--confirm-rehearsal-host", HOST]):
        assert run(monkeypatch, "--profile", "realistic", *flags) == 1
        assert "need --external" in capsys.readouterr().err


def test_database_flags_do_not_apply_in_external_mode(portal, monkeypatch, tmp_path, capsys):
    for extra in (["--roster", "1500"], ["--positions=3"]):
        assert run(monkeypatch, *external(tmp_path, extra=extra)) == 1
        assert "do not apply to --external" in capsys.readouterr().err
    assert portal.paths == []


def test_voters_may_not_exceed_the_matric_file(portal, monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, *external(tmp_path, extra=["--voters", "6"])) == 1
    assert "more than the 5 matrics" in capsys.readouterr().err
    assert portal.paths == []


# ---------------------------------------------------------------- the mode


def test_external_run_votes_every_matric_with_no_database_and_prints_the_target(portal, monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, *external(tmp_path)) == 0
    out = capsys.readouterr().out
    assert f"EXTERNAL MODE: target host {HOST} port 443" in out
    assert out.index("EXTERNAL MODE") < out.index("Voters started")
    assert sorted(portal.logins) == good_matrics()
    assert portal.votes == 5
    assert set(portal.requested) == {(HOST, 443)}  # every connection went to the confirmed host
    assert "EXTERNAL PASS (client side only" in out
    assert "REALISTIC PASS" not in out and "Database totals" not in out


def test_report_says_plainly_that_integrity_must_be_checked_on_the_server(portal, monkeypatch, tmp_path, capsys):
    run(monkeypatch, *external(tmp_path))
    out = capsys.readouterr().out
    assert "VOTE INTEGRITY NOT VERIFIED BY THIS CLIENT" in out
    assert "admin console tally" in out and "voted must equal 5" in out
    assert "not a server-side or VM figure" in out


def test_voters_option_takes_the_first_n_matrics(portal, monkeypatch, tmp_path):
    assert run(monkeypatch, *external(tmp_path, extra=["--voters", "2"])) == 0
    assert sorted(portal.logins) == good_matrics()[:2]


def test_the_ballot_size_is_taken_from_the_page_not_assumed(portal, monkeypatch, tmp_path):
    portal.positions = 7
    assert run(monkeypatch, *external(tmp_path)) == 0
    assert portal.votes == 5


def test_a_custom_port_is_used(portal, monkeypatch, tmp_path, capsys):
    base = f"https://{HOST}:8443"
    assert run(monkeypatch, *external(tmp_path, base=base)) == 0
    assert set(portal.requested) == {(HOST, 8443)}
    assert f"port 8443" in capsys.readouterr().out


def test_server_errors_fail_the_client_side_verdict(portal, monkeypatch, tmp_path, capsys):
    portal.fail_vote_status = 500
    assert run(monkeypatch, *external(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "EXTERNAL FAIL (client side)" in out and "5xx" in out and "completion 0/5" in out
    assert "EXTERNAL PASS" not in out


def test_already_voted_responses_fail_and_name_the_likely_cause(portal, monkeypatch, tmp_path, capsys):
    portal.already_voted = True
    assert run(monkeypatch, *external(tmp_path)) == 1
    out = capsys.readouterr().out
    assert "already_voted responses: 5" in out and "EXTERNAL PASS" not in out


def test_scaled_external_run_gives_no_verdict_and_still_names_the_integrity_check(portal, monkeypatch, tmp_path, capsys):
    assert run(monkeypatch, *external(tmp_path, extra=["--time-scale", "50"])) == 0
    out = capsys.readouterr().out
    assert lt.INVALID_SCALE_LABEL in out
    assert "EXTERNAL PASS" not in out and "VOTE INTEGRITY NOT VERIFIED" in out


def test_output_holds_no_matric_cookie_or_ballot_content(portal, monkeypatch, tmp_path, capsys):
    run(monkeypatch, *external(tmp_path))
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert not re.search(r"RUN/2026/[0-9]", text) and "choice_" not in text and "csrf" not in text.lower()


def test_external_mode_does_not_start_the_database_samplers(portal, monkeypatch, tmp_path):
    monkeypatch.setattr(lt, "ConnectionSampler", lambda *a, **k: pytest.fail("connection sampler"))
    monkeypatch.setattr(lt, "MemorySampler", lambda *a, **k: pytest.fail("memory sampler"))
    assert run(monkeypatch, *external(tmp_path)) == 0


def test_voter_flow_without_a_known_ballot_size_still_rejects_a_review_that_loses_a_choice():
    # expected_positions=None must not weaken the review check: the review page must echo every choice.
    source = (ROOT / "scripts" / "load_test.py").read_text()
    assert "review_expected = len(choice_fields) if expected_positions is None else expected_positions" in source


def test_internal_modes_still_refuse_a_wrong_ballot_shape():
    # The shape check is skipped only when the caller passes None (external mode).
    source = (ROOT / "scripts" / "load_test.py").read_text()
    assert "if expected_positions is not None and len(choice_fields) != expected_positions:" in source


# ---------------------------------------------------------------- generator


def _import_rules(text):
    """The checks admin roster_import and internal_normalize_matric/name apply, in Python."""
    reader = csv.DictReader(io.StringIO(text.encode().decode("utf-8-sig")))
    assert reader.fieldnames == ["matric_number", "name"]
    rows, seen = [], set()
    for row in reader:
        m = (row.get("matric_number") or "").strip()
        n = (row.get("name") or "").strip()
        assert m and n and None not in row
        matric = unicodedata.normalize("NFKC", m).strip().upper()
        name = unicodedata.normalize("NFC", n.strip())
        assert matric == m, "matric is already in normalized form"
        assert 1 <= len(name) <= 200 and not re.search("[\u0001-\u001f\u007f-\u009f]", name)
        assert matric not in seen
        seen.add(matric)
        rows.append((matric, name))
    return rows


def test_generator_writes_a_csv_the_admin_import_accepts_and_a_matching_matric_file(tmp_path, capsys):
    csv_path, matric_path = tmp_path / "r.csv", tmp_path / "m.txt"
    assert gen.main(["--count", "500", "--csv", str(csv_path), "--matric-file", str(matric_path)]) == 0
    rows = _import_rules(csv_path.read_text(encoding="utf-8"))
    assert len(rows) == 500
    assert rows[0][0] == "RUN/2026/0051" and rows[-1][0] == "RUN/2026/0550"
    assert csv_path.read_text().splitlines()[0] == "matric_number,name"
    assert matric_path.read_text().splitlines() == [m for m, _ in rows]
    assert "Wrote 500 synthetic voters RUN/2026/0051 to RUN/2026/0550" in capsys.readouterr().out


def test_generated_matrics_are_accepted_by_the_load_test_guard(tmp_path):
    csv_path, matric_path = tmp_path / "r.csv", tmp_path / "m.txt"
    assert gen.main(["--count", "1500", "--csv", str(csv_path), "--matric-file", str(matric_path)]) == 0
    assert len(lt.load_matric_file(str(matric_path))) == 1500


def test_generated_names_are_obviously_fake_and_distinct(tmp_path):
    rows = gen.synthetic_rows(30)
    assert len({n for _, n in rows}) == 30
    assert all(n.startswith("Rehearsal Dummy ") for _, n in rows)


def test_generator_stays_inside_the_four_digit_range_and_above_0050():
    assert gen.synthetic_rows(1)[0][0] == "RUN/2026/0051"
    assert gen.synthetic_rows(9949)[-1][0] == "RUN/2026/9999"
    for count, start in ((9950, 51), (1, 50), (0, 51), (-3, 51), (1, 10000)):
        with pytest.raises(ValueError):
            gen.synthetic_rows(count, start)


def test_generator_refuses_to_overwrite_without_force(tmp_path, capsys):
    csv_path, matric_path = tmp_path / "r.csv", tmp_path / "m.txt"
    args = ["--count", "3", "--csv", str(csv_path), "--matric-file", str(matric_path)]
    assert gen.main(args) == 0
    before = csv_path.read_text()
    assert gen.main(["--count", "4", *args[2:]]) == 1
    assert "--force" in capsys.readouterr().err and csv_path.read_text() == before
    assert gen.main(["--count", "4", *args[2:], "--force"]) == 0
    assert len(csv_path.read_text().splitlines()) == 5


def test_generator_refuses_the_same_path_for_both_outputs(tmp_path, capsys):
    same = str(tmp_path / "x")
    assert gen.main(["--count", "3", "--csv", same, "--matric-file", same]) == 1


def test_generator_reports_a_bad_count(tmp_path, capsys):
    assert gen.main(["--count", "0", "--csv", str(tmp_path / "a"), "--matric-file", str(tmp_path / "b")]) == 1
    assert not (tmp_path / "a").exists()


# ---------------------------------------------------------------- unchanged behaviour and docs


def test_t246_and_realistic_flags_without_external_are_unchanged():
    args = lt.build_parser().parse_args([])
    assert (args.roster, args.positions, args.profile, args.external) == (1500, 50, "default", None)
    assert args.matric_file is None and args.confirm_rehearsal_host is None


def test_documentation_has_the_pc_commands_and_the_guards():
    text = (ROOT / "docs" / "load-test-realistic.md").read_text()
    for needle in ("make_synthetic_roster.py", "--external", "--matric-file", "--confirm-rehearsal-host",
                   "RUN/2026/", "admin console", "NOT VERIFIED"):
        assert needle in text, needle
