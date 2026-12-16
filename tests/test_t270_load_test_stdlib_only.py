"""T270: external mode and --help of scripts/load_test.py run on the Python standard library alone.

The subprocess tests block psycopg, psycopg_pool, flask, werkzeug, pyotp, app and probes with an import
hook (any import attempt raises ImportError and is recorded), then run --help and a full external run
against the loopback stub portal of the T268 tests. Hermetic: no network beyond loopback, no database.
"""

import ast
import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPTS = ["load_test.py", "make_synthetic_roster.py"]
BANNED = ("psycopg", "psycopg_pool", "flask", "werkzeug", "pyotp", "app", "probes")

# Runs inside the subprocess. Prints one JSON line: exit codes, attempted blocked imports, loaded modules.
RUNNER = textwrap.dedent(
    """
    import importlib.abc, importlib.util, io, json, os, sys, tempfile, threading
    from contextlib import redirect_stdout, redirect_stderr
    from http.server import ThreadingHTTPServer
    from pathlib import Path

    ROOT = Path(sys.argv[1])
    BANNED = tuple(sys.argv[2].split(","))
    attempts = []

    class Blocker(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in BANNED:
                attempts.append(name)
                raise ImportError("blocked by T270 test: " + name)
            return None

    sys.meta_path.insert(0, Blocker())
    for name in list(sys.modules):
        if name.split(".")[0] in BANNED:
            del sys.modules[name]

    def refuse_exec(*a, **k):
        raise AssertionError("script re-executed itself into another interpreter")
    os.execv = refuse_exec

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    sys.path.insert(0, str(ROOT / "tests"))
    t268 = load("t268_for_t270", ROOT / "tests" / "test_t268_load_test_external.py")
    lt, gen = t268.lt, t268.gen
    out = {}

    def call(argv, module):
        sys.argv = [module.__file__] + argv
        buffer = io.StringIO()
        try:
            with redirect_stdout(buffer), redirect_stderr(buffer):
                code = module.main()
        except SystemExit as exc:
            code = exc.code
        return code, buffer.getvalue()

    out["help_load_test"] = call(["--help"], lt)[0]
    out["help_roster"] = call(["--help"], gen)[0]

    tmp = Path(tempfile.mkdtemp())
    portal = t268.Portal()
    server = ThreadingHTTPServer(("127.0.0.1", 0), t268._handler(portal))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    import http.client
    lt.http.client.HTTPSConnection = lambda host, port, timeout=None: http.client.HTTPConnection(
        "127.0.0.1", server.server_port, timeout=timeout)
    argv = t268.external(tmp)
    code, text = call(argv, lt)
    server.shutdown()
    out["external_code"] = code
    out["external_votes"] = portal.votes
    out["external_text_has_target"] = "EXTERNAL MODE: target host" in text
    out["roster_code"] = call(["--count", "5", "--csv", str(tmp / "r.csv"), "--matric-file", str(tmp / "m.txt")], gen)[0]
    out["attempts"] = attempts
    out["loaded"] = sorted(n for n in sys.modules if n.split(".")[0] in BANNED)
    print("RESULT " + json.dumps(out))
    """
)


def _run_blocked():
    done = subprocess.run(
        [sys.executable, "-I", "-c", RUNNER, str(ROOT), ",".join(BANNED)],
        capture_output=True, text=True, timeout=120, cwd=str(ROOT),
    )
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, f"runner failed: {done.stderr[-1500:]}"
    return json.loads(lines[-1][len("RESULT "):])


@pytest.fixture(scope="module")
def blocked():
    return _run_blocked()


def test_help_of_both_scripts_works_with_only_the_standard_library(blocked):
    assert blocked["help_load_test"] == 0
    assert blocked["help_roster"] == 0


def test_external_run_completes_with_the_app_dependencies_blocked(blocked):
    assert blocked["external_text_has_target"] is True
    assert blocked["external_code"] == 0
    assert blocked["external_votes"] == 5
    assert blocked["roster_code"] == 0


def test_no_blocked_module_was_even_attempted_or_loaded(blocked):
    assert blocked["attempts"] == []
    assert blocked["loaded"] == []


def _top_level_imports(path):
    tree = ast.parse(path.read_text())
    names = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.append(node.module)
    return names


@pytest.mark.parametrize("script", SCRIPTS)
def test_no_top_level_import_of_a_third_party_or_app_module(script):
    found = [n for n in _top_level_imports(ROOT / "scripts" / script) if n.split(".")[0] in BANNED]
    assert found == []


def _fresh(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "load_test.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_default_path_still_imports_what_it_needs_on_first_use():
    module = _fresh("load_test_t270_default")
    for name in ("psycopg", "generate_session_token", "force_open_election"):
        assert name not in vars(module)  # not imported at load time
    import psycopg
    from app.security import generate_session_token
    from probes.lib import force_open_election

    assert module.psycopg is psycopg
    assert module._lazy("generate_session_token") is generate_session_token
    assert module.force_open_election is force_open_election
    raw, token_hash = module._lazy("generate_session_token")()
    assert isinstance(raw, str) and isinstance(token_hash, bytes)


def test_default_path_database_functions_use_the_lazy_imports(monkeypatch):
    module = _fresh("load_test_t270_db")
    calls = {}

    class FakeConn:
        class info:
            user = "someone_else"

        def close(self):
            calls["closed"] = True

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda url, autocommit: FakeConn())
    with pytest.raises(SystemExit):
        module.connect_owner("postgresql://x/voting_load")  # reached psycopg.connect, then refused the role
    assert calls == {"closed": True}


def test_unknown_attribute_still_raises_attribute_error():
    module = _fresh("load_test_t270_attr")
    with pytest.raises(AttributeError):
        module.no_such_name
