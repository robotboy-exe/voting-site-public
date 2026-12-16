#!/usr/bin/env python3
"""Concurrent matric-only candidate-ballot load test (T065, T231, T246; realistic profile T266).

Seeds a fresh scratch database with a synthetic named roster (default 1,500 voters)
and a candidate-only ballot (default 50 positions), then drives the real HTTP voter
portal from N standard-library threads (default 200) that are released together.
While they run, two admin consoles refresh the dashboard and read admin_turnout and
admin_live_tally on a short interval. It reports outcomes, p50/p95 latency per voter
page stage and per admin read, database connections and system memory before, during
and after the run, and fails if any voter stage p95 is 2 s or more or any admin read
or dashboard p95 is 100 ms or more.

The voters are driven through the same pages a browser uses:

    GET /          login form, its CSRF token and the login_csrf cookie
    POST /login    matric number alone, sets the v_session cookie
    GET /ballot    ballot page, its CSRF token and the rendered choice radios
    POST /review   mandatory server-rendered review path
    POST /vote     one choice field per position, submitted once
    GET /done      confirmation page

No route, function or CSRF check is bypassed, and ballot choices are taken from
the rendered page, so the script never invents a choice id.

Scratch database only. The script refuses any database name other than
APPROVED_DATABASES and any role other than schema_owner, and it refuses a
database that is not freshly migrated and empty (voting rows are append-only by
schema design, so there is no reset to undo). It never touches production.

Environment (variable names only; values are never printed):
    LOAD_TEST_DATABASE_URL  schema_owner connection to the scratch database.
                            Defaults to postgresql://schema_owner@localhost:5432/voting_load?host=/tmp
The application must already be running against that same scratch database.
One login-only smoke voter proves it before the measured run; its measured login
replaces that first session and the voter still votes during the run.

Nothing here prints a session token, cookie, ballot content or matric number:
only counts, durations, connection peaks and memory totals.

The admin consoles use real admin sessions started with the owner connection
(admin_start_session, the same call the admin login makes after its password and
authenticator check), so no admin password, TOTP secret or cookie is ever read or
printed. The dashboard is fetched over HTTP with that session cookie; admin_turnout and
admin_live_tally are also timed directly, so the database cost is visible apart from page
rendering. Direct calls run as the owner connection, not admin_app.

Usage:
    python scripts/load_test.py --voters 200 --roster 1500 --positions 50 \
        --base-url http://127.0.0.1:8000

Realistic-arrival profile (T266), separate from the gate above and selected only by
--profile realistic: front-loaded arrivals with think-time pauses between steps, its own
output and its own proposed verdict. See docs/load-test-realistic.md.

External mode (T268), realistic profile only: --external drives a public HTTPS rehearsal server from
another machine with no database access, no seeding and no database check. See the same document.
"""

from __future__ import annotations

import argparse
import http.client
import math
import os
import random
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
if VENV_PYTHON.exists() and sys.prefix != str(REPO_ROOT / ".venv"):
    os.execv(str(VENV_PYTHON), [str(VENV_PYTHON)] + sys.argv)
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# psycopg, app.security and probes.lib are imported lazily (T270), only by the code paths that need them
# (database seeding, verification, admin sessions, connection sampling). --help and --external run on the
# Python standard library alone. _lazy() imports on first use and caches the result as a module global, so
# tests can still monkeypatch these names; the module __getattr__ below keeps `module.psycopg` working.
_LAZY_IMPORTS = {
    "psycopg": ("psycopg", None),
    "generate_session_token": ("app.security", "generate_session_token"),
    "force_open_election": ("probes.lib", "force_open_election"),
}


def _lazy(name: str):
    namespace = globals()
    if name not in namespace:
        import importlib

        module_name, attribute = _LAZY_IMPORTS[name]
        module = importlib.import_module(module_name)
        namespace[name] = getattr(module, attribute) if attribute else module
    return namespace[name]


def __getattr__(name: str):
    if name in _LAZY_IMPORTS:
        return _lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


APPROVED_DATABASES = {"voting_load"}
OWNER_ROLE = "schema_owner"
DEFAULT_OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_load?host=/tmp"
DEFAULT_VOTERS = 200
DEFAULT_ROSTER = 1500
DEFAULT_POSITIONS = 50
MAX_POSITIONS = 50
ADMIN_CONSOLES = 2
ADMIN_PROBE_INTERVAL_SECONDS = 0.05
ADMIN_COOKIE_NAME = "a_session"
# T246 gates: strictly below these (plan: performance goals, SC-002).
VOTER_PAGE_P95_LIMIT_SECONDS = 2.0
ADMIN_READ_P95_LIMIT_SECONDS = 0.100
VOTER_STAGES = ("login_form", "login", "ballot", "review", "submit", "confirm")
ADMIN_READS = ("dashboard", "admin_turnout", "admin_live_tally")
MIN_ADMIN_SAMPLES = 20
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
REQUEST_TIMEOUT_SECONDS = 60.0
MEMORY_SAMPLE_SECONDS = 0.1
CONNECTION_SAMPLE_SECONDS = 0.01
WINDOW_MINUTES = 480

# Same three positions the test seed (db/seed/test_election.sql) creates, so the
# load fixture matches the ballot shape the rest of the test tooling expects.
POSITIONS: Tuple[Tuple[str, Tuple[str, str]], ...] = (
    ("President", ("Alice Johnson", "Bob Smith")),
    ("Vice President", ("Carol Danvers", "David Miller")),
    ("General Secretary", ("Eva Green", "Frank Castle")),
)



def build_positions(count: Optional[int]) -> Tuple[Tuple[str, Tuple[str, str]], ...]:
    """The three named positions by default, otherwise `count` synthetic two-candidate positions."""
    if count is None:
        return POSITIONS
    return tuple(
        (f"Load Position {number:02d}", (f"Candidate {number:02d}A", f"Candidate {number:02d}B"))
        for number in range(1, count + 1)
    )


ALREADY_VOTED_MARKER = b"Vote Already Recorded"
# Exact heading of app/templates/voter/done.html (asserted in tests/test_voter_routes.py).
DONE_MARKER = b"<h2>Vote Recorded</h2>"


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MemoryReading:
    total_mb: float
    available_mb: float
    swap_total_mb: float
    swap_used_mb: float


def read_memory() -> Optional[MemoryReading]:
    """Read /proc/meminfo the way free -m reports it. None when unavailable."""
    values: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    values[key] = int(parts[0])
    except OSError:
        return None
    if "MemTotal" not in values:
        return None
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    return MemoryReading(
        total_mb=values["MemTotal"] / 1024.0,
        available_mb=values.get("MemAvailable", 0) / 1024.0,
        swap_total_mb=swap_total / 1024.0,
        swap_used_mb=(swap_total - swap_free) / 1024.0,
    )


class MemorySampler(threading.Thread):
    """Samples memory during the run so peak pressure is visible, not just endpoints."""

    def __init__(self, interval: float = MEMORY_SAMPLE_SECONDS) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.min_available_mb: Optional[float] = None
        self.max_swap_used_mb: Optional[float] = None
        self.samples = 0
        self._stop_event = threading.Event()

    def _record(self, reading: MemoryReading) -> None:
        self.samples += 1
        if self.min_available_mb is None or reading.available_mb < self.min_available_mb:
            self.min_available_mb = reading.available_mb
        if self.max_swap_used_mb is None or reading.swap_used_mb > self.max_swap_used_mb:
            self.max_swap_used_mb = reading.swap_used_mb

    def run(self) -> None:
        # Sample once immediately, then on the interval, so a short run is still covered.
        first = read_memory()
        if first is not None:
            self._record(first)
        while not self._stop_event.wait(self.interval):
            reading = read_memory()
            if reading is not None:
                self._record(reading)

    def stop(self) -> None:
        self._stop_event.set()
        final = read_memory()
        if final is not None:
            self._record(final)


class ConnectionSampler(threading.Thread):
    """Record peak client connections without printing connection data."""

    def __init__(self, owner_url: str, interval: float = CONNECTION_SAMPLE_SECONDS) -> None:
        super().__init__(daemon=True)
        self.owner_url = owner_url
        self.interval = interval
        self.max_client_connections = 0
        self.samples = 0
        self.available = True
        self._stop_event = threading.Event()

    def _record(self, conn: psycopg.Connection) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*) FILTER (
                           WHERE backend_type = 'client backend'
                             AND pid <> pg_backend_pid()
                       )
                FROM pg_stat_activity
                WHERE datname = current_database();
                """
            )
            clients = cur.fetchone()[0]
        self.samples += 1
        self.max_client_connections = max(self.max_client_connections, clients)

    def run(self) -> None:
        psycopg = _lazy("psycopg")
        try:
            with psycopg.connect(self.owner_url, autocommit=True) as conn:
                self._record(conn)
                while not self._stop_event.wait(self.interval):
                    self._record(conn)
        except psycopg.Error:
            self.available = False

    def stop(self) -> None:
        self._stop_event.set()


# --------------------------------------------------------------------------
# HTTP client helpers
# --------------------------------------------------------------------------


class CookieJar(dict):
    """Per-voter cookies. Values stay in memory and are never printed."""

    def header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.items())


class FormFieldParser(HTMLParser):
    """Collects the hidden CSRF token and the rendered ballot choice radios."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden: Dict[str, str] = {}
        self.radios: Dict[str, List[str]] = {}

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag != "input":
            return
        attributes = {name: (value or "") for name, value in attrs}
        name = attributes.get("name", "")
        value = attributes.get("value", "")
        field_type = attributes.get("type", "text").lower()
        if field_type == "hidden":
            self.hidden[name] = value
        elif field_type == "radio" and name.startswith("choice_"):
            self.radios.setdefault(name, []).append(value)


def parse_fields(payload: bytes) -> FormFieldParser:
    parser = FormFieldParser()
    parser.feed(payload.decode("utf-8", "replace"))
    parser.close()
    return parser


def store_cookies(headers, jar: CookieJar) -> None:
    for name, value in headers:
        if name.lower() != "set-cookie":
            continue
        first = value.split(";", 1)[0].strip()
        if "=" in first:
            cookie_name, cookie_value = first.split("=", 1)
            jar[cookie_name.strip()] = cookie_value.strip()


def request(
    conn: http.client.HTTPConnection,
    method: str,
    path: str,
    jar: CookieJar,
    body: Optional[bytes] = None,
    byte_count: Optional[List[int]] = None,
) -> Tuple[int, Optional[str], bytes]:
    headers = {}
    if jar:
        headers["Cookie"] = jar.header()
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Content-Length"] = str(len(body))
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    payload = response.read()
    store_cookies(response.getheaders(), jar)
    if byte_count is not None:
        byte_count.append(response_bytes(response, payload))
    return response.status, response.getheader("Location"), payload


def response_bytes(response, payload: bytes) -> int:
    """Bytes of one response as the client counts them: status line, header lines, blank line, body.

    The body is the payload http.client returned (chunk framing already removed), so this is the
    response as read by this client, not a wire capture. Request bytes are not counted.
    """
    version = getattr(response, "version", 11)
    reason = getattr(response, "reason", "") or ""
    total = len(f"HTTP/{version // 10}.{version % 10} {response.status} {reason}\r\n")
    for name, value in response.getheaders():
        total += len(name) + len(value) + 4  # "Name: value\r\n"
    return total + 2 + len(payload)


def percentile(values: List[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


# --------------------------------------------------------------------------
# One voter's journey
# --------------------------------------------------------------------------


@dataclass
class VoterResult:
    outcome: str
    stage: str
    timings: Dict[str, float] = field(default_factory=dict)


def voter_flow(
    host: str,
    port: int,
    timeout: float,
    matric: str,
    choice_index: int,
    expected_positions: Optional[int],
    submit: bool = True,
    use_https: bool = False,
    hooks=None,
) -> VoterResult:
    """Drive one voter through the portal. Returns counts and timings only.

    `hooks` is None for the T246 gate, which then runs exactly as before. The realistic profile
    passes an object with pause(name), begin(name) and end(name, seconds, nbytes, status).
    """
    jar = CookieJar()
    timings: Dict[str, float] = {}
    connection_class = http.client.HTTPSConnection if use_https else http.client.HTTPConnection
    conn = connection_class(host, port, timeout=timeout)

    def send(name: str, method: str, path: str, body: Optional[bytes] = None):
        if hooks is None:
            return request(conn, method, path, jar, body)
        sizes: List[int] = []
        hooks.begin(name)
        began = time.perf_counter()
        try:
            result = request(conn, method, path, jar, body, byte_count=sizes)
        except BaseException:
            hooks.end(name, None, None, None)
            raise
        hooks.end(name, time.perf_counter() - began, sizes[0] if sizes else 0, result[0])
        return result

    def pause(name: str) -> None:
        if hooks is not None:
            hooks.pause(name)
            # A person who stops to read lets the keep-alive connection idle out (gunicorn closes it
            # after 2 s); the browser then opens a new one. close() lets http.client reconnect.
            conn.close()

    try:
        started = time.perf_counter()
        status, _, page = send("login_form", "GET", "/")
        timings["login_form"] = time.perf_counter() - started
        if status >= 500:
            return VoterResult("server_error", "login_form", timings)
        if status != 200:
            return VoterResult("http_error", "login_form", timings)
        login_csrf = parse_fields(page).hidden.get("csrf_token")
        if not login_csrf:
            return VoterResult("form_error", "login_form", timings)

        pause("login")
        body = urlencode({"csrf_token": login_csrf, "matric_number": matric}).encode()
        started = time.perf_counter()
        status, location, page = send("login", "POST", "/login", body)
        timings["login"] = time.perf_counter() - started
        if status >= 500:
            return VoterResult("server_error", "login", timings)
        if status == 200:
            if ALREADY_VOTED_MARKER in page:
                return VoterResult("already_voted", "login", timings)
            return VoterResult("login_failed", "login", timings)
        if status not in (302, 303) or location != "/ballot":
            return VoterResult("http_error", "login", timings)

        started = time.perf_counter()
        status, _, page = send("ballot", "GET", "/ballot")
        timings["ballot"] = time.perf_counter() - started
        if status >= 500:
            return VoterResult("server_error", "ballot", timings)
        if status in (302, 303):
            return VoterResult("session_lost", "ballot", timings)
        if status != 200:
            return VoterResult("http_error", "ballot", timings)
        ballot_fields = parse_fields(page)
        ballot_csrf = ballot_fields.hidden.get("csrf_token")
        choice_fields = set(ballot_fields.radios) | {
            name for name in ballot_fields.hidden if name.startswith("choice_")
        }
        if not ballot_csrf or not choice_fields:
            return VoterResult("form_error", "ballot", timings)
        # External mode (T268) does not know the server's ballot: None accepts the rendered shape.
        if expected_positions is not None and len(choice_fields) != expected_positions:
            return VoterResult("ballot_shape", "ballot", timings)

        if not submit:
            return VoterResult("logged_in", "ballot", timings)

        pause("ballot")
        selected = {"csrf_token": ballot_csrf}
        for name in sorted(choice_fields):
            values = ballot_fields.radios.get(name)
            selected[name] = (
                values[choice_index % len(values)] if values else ballot_fields.hidden[name]
            )
        body = urlencode(selected).encode()
        started = time.perf_counter()
        status, _, page = send("review", "POST", "/review", body)
        timings["review"] = time.perf_counter() - started
        if status >= 500:
            return VoterResult("server_error", "review", timings)
        if status in (302, 303):
            return VoterResult("session_lost", "review", timings)
        if status != 200:
            return VoterResult("http_error", "review", timings)

        review_fields = parse_fields(page).hidden
        review_csrf = review_fields.get("csrf_token")
        reviewed_choices = {
            name: value for name, value in review_fields.items() if name.startswith("choice_")
        }
        review_expected = len(choice_fields) if expected_positions is None else expected_positions
        if not review_csrf or len(reviewed_choices) != review_expected:
            return VoterResult("review_error", "review", timings)

        body = urlencode({"csrf_token": review_csrf, **reviewed_choices}).encode()
        started = time.perf_counter()
        status, location, _ = send("vote", "POST", "/vote", body)
        timings["submit"] = time.perf_counter() - started
        if status >= 500:
            return VoterResult("server_error", "submit", timings)
        if status in (302, 303):
            if location != "/done":
                return VoterResult("session_lost", "submit", timings)
        elif status == 200:
            return VoterResult("vote_rejected", "submit", timings)
        else:
            return VoterResult("http_error", "submit", timings)

        started = time.perf_counter()
        status, _, page = send("done", "GET", "/done")
        timings["confirm"] = time.perf_counter() - started
        if status >= 500:
            return VoterResult("server_error", "confirm", timings)
        if status != 200 or DONE_MARKER not in page:
            return VoterResult("confirmation_missing", "confirm", timings)
        pause("done")

        return VoterResult("voted", "done", timings)
    except TimeoutError:
        return VoterResult("timeout", "request", timings)
    except (http.client.HTTPException, OSError) as exc:
        return VoterResult(f"transport_error:{type(exc).__name__}", "request", timings)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Scratch database seeding
# --------------------------------------------------------------------------


def connect_owner(url: str) -> psycopg.Connection:
    """Connect as schema_owner to the approved scratch database, or refuse."""
    conn = _lazy("psycopg").connect(url, autocommit=True)
    if conn.info.user != OWNER_ROLE:
        role = conn.info.user
        conn.close()
        raise SystemExit(
            f"REFUSED: LOAD_TEST_DATABASE_URL must connect as {OWNER_ROLE}, "
            f"got role {role!r}. Seeding needs owner rights."
        )
    if conn.info.dbname not in APPROVED_DATABASES:
        dbname = conn.info.dbname
        conn.close()
        raise SystemExit(
            f"REFUSED: database {dbname!r} is not an approved load-test scratch "
            f"database {sorted(APPROVED_DATABASES)}. This script only ever seeds "
            "an approved scratch database."
        )
    return conn


# Tables that must be empty for a run to be repeatable. Voting rows are
# append-only by schema design (selection, admin_action, security_event and the
# permanent snapshots refuse DELETE/TRUNCATE even for the owner), so the fixture
# is built once per freshly migrated database instead of being reset in place.
FRESHNESS_TABLES = (
    "election",
    "position",
    "choice",
    "voter",
    "voting_code",
    "voter_session",
    "selection",
    "send_batch",
    "send_record",
    "admin_session",
    "admin_action",
    "security_event",
)


def assert_fresh_database(cur) -> None:
    """Refuse unless every voting table is empty, and say which one is not."""
    cur.execute(
        " UNION ALL ".join(
            f"SELECT '{table}' AS table_name, count(*) FROM {table}"
            for table in FRESHNESS_TABLES
        )
    )
    populated = [name for name, count in cur.fetchall() if count]
    if populated:
        raise SystemExit(
            "REFUSED: this load test needs a freshly migrated, empty scratch "
            f"database; these tables already hold rows: {', '.join(populated)}. "
            "Voting rows are append-only, so recreate it first: "
            "./scripts/bootstrap_db.sh voting_load <superuser> <port> <host>, then "
            "MIGRATE_DATABASE_URL=<schema_owner url for voting_load> ./scripts/migrate.sh."
        )


def seed_fixture(
    conn: psycopg.Connection, voters: int, positions: Optional[int] = None
) -> List[str]:
    """Build a synthetic named roster and candidate-only ballot, then open it.

    `voters` is the registered roster size; `positions` is the number of synthetic
    positions (None keeps the three named ones).
    """
    seeded: List[str] = []
    with conn.transaction():
        with conn.cursor() as cur:
            assert_fresh_database(cur)
            cur.execute(
                """
                INSERT INTO election (
                    name, status, window_minutes, session_minutes,
                    max_wrong_attempts, cooldown_minutes, helpdesk_code_minutes,
                    admin_idle_minutes, step_up_minutes, dispute_window_days,
                    daily_send_cap, scheduled_opens_at
                ) VALUES (
                    'Load Test Election', 'draft', %s, 20,
                    5, 15, 15,
                    15, 5, 14,
                    300, clock_timestamp() + interval '1 hour'
                )
                RETURNING id;
                """,
                (WINDOW_MINUTES,),
            )
            election_id = cur.fetchone()[0]

            for order, (title, candidates) in enumerate(build_positions(positions), start=1):
                cur.execute(
                    "INSERT INTO position (election_id, title, display_order) "
                    "VALUES (%s, %s, %s) RETURNING id;",
                    (election_id, title, order),
                )
                position_id = cur.fetchone()[0]
                for choice_order, label in enumerate(candidates, start=1):
                    cur.execute(
                        "INSERT INTO choice (position_id, label, is_abstain, display_order) "
                        "VALUES (%s, %s, false, %s);",
                        (position_id, label, choice_order),
                    )

            for index in range(1, voters + 1):
                matric = f"LOAD/2026/{index:04d}"
                name = f"Synthetic Load Voter {index:04d}"
                cur.execute(
                    "INSERT INTO voter (matric_number, name, email) VALUES (%s, %s, NULL);",
                    (matric, name),
                )
                seeded.append(matric)

    with conn.cursor() as cur:
        _lazy("force_open_election")(cur, window_minutes=WINDOW_MINUTES)
    return seeded


def database_totals(conn: psycopg.Connection) -> Dict[str, object]:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM voter;")
        registered = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM voter WHERE has_voted;")
        voted = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM selection;")
        selections = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM position;")
        positions = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM voting_code;")
        code_rows = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM choice WHERE is_abstain;")
        abstain_choices = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM voter_session WHERE state = 'active';")
        active_sessions = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM (SELECT position_id FROM selection "
            "GROUP BY position_id) AS per_position;"
        )
        positions_with_rows = cur.fetchone()[0]
    return {
        "registered": registered,
        "voted": voted,
        "selections": selections,
        "positions": positions,
        "positions_with_rows": positions_with_rows,
        "code_rows": code_rows,
        "abstain_choices": abstain_choices,
        "active_sessions": active_sessions,
    }


# --------------------------------------------------------------------------
# Admin consoles under load (T246)
# --------------------------------------------------------------------------


def start_admin_sessions(conn: psycopg.Connection, count: int) -> List[Tuple[str, bytes]]:
    """Start `count` real admin sessions as the owner. Returns (raw cookie token, hash) pairs.

    admin_start_session is the call the admin login makes after the password and authenticator
    check, so no admin credential is needed here. Two sessions coexist; a third would evict the oldest.
    """
    sessions: List[Tuple[str, bytes]] = []
    with conn.cursor() as cur:
        for _ in range(count):
            raw, token_hash = _lazy("generate_session_token")()
            cur.execute("SELECT admin_start_session(%s);", (token_hash,))
            result = cur.fetchone()[0]
            if not isinstance(result, dict) or result.get("status") != "ok":
                raise SystemExit("REFUSED: could not start an admin session for the admin timing probe.")
            sessions.append((raw, token_hash))
    return sessions


class AdminProbe(threading.Thread):
    """One admin console reading one thing repeatedly: the dashboard, admin_turnout or admin_live_tally.

    Each read runs in its own thread per console, so a slow dashboard does not throttle the sampling
    of the database reads. Records only durations and failure counts. The session token stays in memory.
    """

    def __init__(
        self,
        host: str,
        port: int,
        use_https: bool,
        owner_url: str,
        session: Tuple[str, bytes],
        read: str,
        interval: float = ADMIN_PROBE_INTERVAL_SECONDS,
    ) -> None:
        super().__init__(daemon=True)
        if read not in ADMIN_READS:
            raise ValueError(f"unknown admin read {read!r}")
        self.read = read
        self.host, self.port, self.use_https = host, port, use_https
        self.owner_url = owner_url
        self.raw_token, self.token_hash = session
        self.interval = interval
        self.timings: Dict[str, List[float]] = {name: [] for name in ADMIN_READS}
        self.errors = 0
        self.error_reasons: Dict[str, int] = {}
        self._stop_event = threading.Event()

    def _fail(self, reason: str) -> None:
        """Count one failure under a non-secret reason: a function name, status word or exception class."""
        self.errors += 1
        self.error_reasons[reason] = self.error_reasons.get(reason, 0) + 1

    def _database_read(self, conn: psycopg.Connection, function: str) -> None:
        started = time.perf_counter()
        with conn.cursor() as cur:
            cur.execute(f"SELECT {function}(%s);", (self.token_hash,))
            result = cur.fetchone()[0]
        elapsed = time.perf_counter() - started
        if isinstance(result, dict) and result.get("status") == "ok":
            self.timings[function].append(elapsed)
        else:
            status = result.get("status") if isinstance(result, dict) else type(result).__name__
            self._fail(f"{function}:{str(status)[:30]}")

    def _dashboard(self, http_conn: http.client.HTTPConnection, jar: CookieJar) -> None:
        started = time.perf_counter()
        status, _, _ = request(http_conn, "GET", "/admin/", jar)
        elapsed = time.perf_counter() - started
        if status == 200:
            self.timings["dashboard"].append(elapsed)
        else:
            self._fail(f"dashboard:http_{status}")

    def run(self) -> None:
        connection_class = http.client.HTTPSConnection if self.use_https else http.client.HTTPConnection
        psycopg = _lazy("psycopg")
        jar = CookieJar({ADMIN_COOKIE_NAME: self.raw_token})
        http_conn = connection_class(self.host, self.port, timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            with psycopg.connect(self.owner_url, autocommit=True) as db:
                while not self._stop_event.is_set():
                    try:
                        if self.read == "dashboard":
                            self._dashboard(http_conn, jar)
                        else:
                            self._database_read(db, self.read)
                    except (http.client.HTTPException, OSError, psycopg.Error) as exc:
                        self._fail(f"exception:{type(exc).__name__}")
                        http_conn.close()
                        http_conn = connection_class(self.host, self.port, timeout=REQUEST_TIMEOUT_SECONDS)
                    self._stop_event.wait(self.interval)
        except psycopg.Error as exc:
            self._fail(f"connect:{type(exc).__name__}")
        finally:
            http_conn.close()

    def stop(self) -> None:
        self._stop_event.set()


def merge_admin_timings(
    probes: List[AdminProbe],
) -> Tuple[Dict[str, List[float]], int, Dict[str, int]]:
    merged: Dict[str, List[float]] = {name: [] for name in ADMIN_READS}
    errors = 0
    reasons: Dict[str, int] = {}
    for probe in probes:
        errors += probe.errors
        for reason, count in probe.error_reasons.items():
            reasons[reason] = reasons.get(reason, 0) + count
        for name, values in probe.timings.items():
            merged[name].extend(values)
    return merged, errors, reasons


def limit_checks(
    stage_times: Dict[str, List[float]],
    admin_times: Dict[str, List[float]],
) -> List[Tuple[str, bool]]:
    """T246 gates. Every voter stage p95 < 2 s and every admin read p95 < 100 ms, with samples present."""
    checks: List[Tuple[str, bool]] = []
    for stage in VOTER_STAGES:
        values = stage_times.get(stage, [])
        p95 = percentile(values, 0.95)
        checks.append((
            f"voter page {stage} p95 {p95 * 1000:.1f} ms is below {VOTER_PAGE_P95_LIMIT_SECONDS * 1000:.0f} ms",
            bool(values) and p95 < VOTER_PAGE_P95_LIMIT_SECONDS,
        ))
    for name in ADMIN_READS:
        values = admin_times.get(name, [])
        p95 = percentile(values, 0.95)
        enough = len(values) >= MIN_ADMIN_SAMPLES
        checks.append((
            f"admin {name} p95 {p95 * 1000:.1f} ms is below {ADMIN_READ_P95_LIMIT_SECONDS * 1000:.0f} ms "
            f"(n={len(values)}{'' if enough else f', fewer than the {MIN_ADMIN_SAMPLES} samples required'})",
            enough and p95 < ADMIN_READ_P95_LIMIT_SECONDS,
        ))
    return checks


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------


def run_scale(
    voters: List[str],
    host: str,
    port: int,
    expected_positions: int,
    use_https: bool = False,
) -> Tuple[List[VoterResult], float]:
    """Release all voter threads together and collect their results."""
    results: List[Optional[VoterResult]] = [None] * len(voters)
    barrier = threading.Barrier(len(voters))

    def worker(index: int, matric: str) -> None:
        barrier.wait(timeout=REQUEST_TIMEOUT_SECONDS)
        results[index] = voter_flow(
            host,
            port,
            REQUEST_TIMEOUT_SECONDS,
            matric,
            choice_index=index,
            expected_positions=expected_positions,
            use_https=use_https,
        )

    threads = [
        threading.Thread(target=worker, args=(index, matric), daemon=True)
        for index, matric in enumerate(voters)
    ]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - started
    return [item for item in results if item is not None], elapsed


def report(
    results: List[VoterResult],
    elapsed: float,
    before: Optional[MemoryReading],
    after: Optional[MemoryReading],
    sampler: MemorySampler,
    connections: ConnectionSampler,
    totals: Dict[str, object],
    expected_voters: int,
    expected_positions: int,
    expected_roster: Optional[int] = None,
    admin_times: Optional[Dict[str, List[float]]] = None,
    admin_errors: int = 0,
    admin_error_reasons: Optional[Dict[str, int]] = None,
) -> int:
    stages = VOTER_STAGES
    expected_roster = expected_voters if expected_roster is None else expected_roster
    admin_times = admin_times or {name: [] for name in ADMIN_READS}
    outcomes: Dict[str, int] = {}
    stage_times: Dict[str, List[float]] = {stage: [] for stage in stages}
    totals_time: List[float] = []
    for result in results:
        outcomes[result.outcome] = outcomes.get(result.outcome, 0) + 1
        for stage, seconds in result.timings.items():
            stage_times.setdefault(stage, []).append(seconds)
        if result.outcome == "voted":
            totals_time.append(sum(result.timings.values()))

    server_errors = sum(count for name, count in outcomes.items() if name == "server_error")
    transport_errors = sum(
        count for name, count in outcomes.items() if name.startswith("transport_error")
    )
    voted = outcomes.get("voted", 0)
    already_voted = outcomes.get("already_voted", 0)

    print("")
    print("Per-request latency (successful stages):")
    for stage in stages:
        values = stage_times.get(stage, [])
        print(
            f"  {stage:<11} n={len(values):<4} "
            f"p50={percentile(values, 0.50) * 1000:8.1f} ms  "
            f"p95={percentile(values, 0.95) * 1000:8.1f} ms"
        )
    print(
        f"  {'voter flow':<11} n={len(totals_time):<4} "
        f"p50={percentile(totals_time, 0.50) * 1000:8.1f} ms  "
        f"p95={percentile(totals_time, 0.95) * 1000:8.1f} ms  "
        f"max={percentile(totals_time, 1.0) * 1000:8.1f} ms"
    )
    print("")
    print(f"Admin reads under load ({ADMIN_CONSOLES} consoles; direct calls run as the owner connection):")
    for name in ADMIN_READS:
        values = admin_times.get(name, [])
        print(
            f"  {name:<14} n={len(values):<4} "
            f"p50={percentile(values, 0.50) * 1000:8.1f} ms  "
            f"p95={percentile(values, 0.95) * 1000:8.1f} ms  "
            f"max={percentile(values, 1.0) * 1000:8.1f} ms"
        )
    print(f"  admin errors: {admin_errors}")
    for reason in sorted(admin_error_reasons or {}):
        print(f"    {reason}: {(admin_error_reasons or {})[reason]}")
    rate = (voted / elapsed) if elapsed > 0 else 0.0
    print(f"Wall clock: {elapsed:.2f} s for {len(results)} voters ({rate:.1f} completed votes/s)")

    print("")
    print("Outcomes:")
    for name in sorted(outcomes):
        print(f"  {name}: {outcomes[name]}")

    print("")
    if before is not None and after is not None:
        print("Memory (/proc/meminfo, free -m equivalents):")
        print(
            f"  before: available {before.available_mb:8.1f} MB  "
            f"swap used {before.swap_used_mb:7.1f} MB"
        )
        print(
            f"  after : available {after.available_mb:8.1f} MB  "
            f"swap used {after.swap_used_mb:7.1f} MB"
        )
        print(
            f"  during: minimum available {sampler.min_available_mb if sampler.min_available_mb is not None else 0.0:8.1f} MB"
            f"  peak swap used {sampler.max_swap_used_mb if sampler.max_swap_used_mb is not None else 0.0:7.1f} MB"
            f"  ({sampler.samples} samples)"
        )
        print(
            f"  total RAM {before.total_mb:8.1f} MB  swap total {before.swap_total_mb:7.1f} MB; "
            "whether that fits the operating budget is judged against free -m on the target VM."
        )
    else:
        print("Memory: unavailable (no /proc/meminfo on this host).")

    print("")
    if connections.available:
        print("Connections (pg_stat_activity during the measured run):")
        print(f"  peak client connections: {connections.max_client_connections}")
        print(f"  samples: {connections.samples}")
    else:
        print("Connections: unavailable (sampling query failed).")

    print("")
    print("Database totals after the run:")
    for key in ("registered", "voted", "selections", "positions", "positions_with_rows",
                "code_rows", "abstain_choices", "active_sessions"):
        print(f"  {key}: {totals[key]}")

    checks: List[Tuple[str, bool]] = [
        (f"every voter completed once ({voted}/{expected_voters})", voted == expected_voters),
        ("no 5xx responses", server_errors == 0),
        ("no transport or timeout errors", transport_errors == 0
         and outcomes.get("timeout", 0) == 0),
        ("no already_voted responses", already_voted == 0),
        (f"registered voters is {expected_roster}", totals["registered"] == expected_roster),
        ("no admin read failed", admin_errors == 0),
        (
            f"voters marked voted is {expected_voters}",
            totals["voted"] == expected_voters,
        ),
        (
            f"one selection per position per voter "
            f"({totals['selections']} == {expected_voters} x {expected_positions})",
            totals["selections"] == expected_voters * expected_positions,
        ),
        ("every position has rows", totals["positions_with_rows"] == expected_positions),
        ("no voting-code row exists", totals["code_rows"] == 0),
        ("no Abstain choice exists", totals["abstain_choices"] == 0),
        ("no active session left", totals["active_sessions"] == 0),
        ("connection sampling succeeded", connections.available and connections.samples > 0
         and connections.max_client_connections > 0),
    ]

    checks.extend(limit_checks(stage_times, admin_times))

    print("")
    print("Checks:")
    failed = 0
    for label, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        if not ok:
            failed += 1
    print("")
    print("PASS" if failed == 0 else f"FAIL ({failed} check(s) failed)")
    return 0 if failed == 0 else 1


# --------------------------------------------------------------------------
# Realistic-arrival profile (T266). Separate from the T246 gate: selected only by
# --profile realistic, with its own thresholds, which are proposed and not the gate.
# --------------------------------------------------------------------------

REALISTIC_DEFAULTS = {
    "voters": 500,
    "burst_voters": 400,
    "burst_minutes": 15.0,
    "tail_minutes": 15.0,
    "think_login": (5.0, 15.0),
    "think_ballot": (45.0, 150.0),
    "think_done": (2.0, 5.0),
    "time_scale": 1.0,
    "seed": 1,
}
REALISTIC_ONLY_FLAGS = (
    "burst_voters", "burst_minutes", "tail_minutes", "think_login", "think_ballot",
    "think_done", "time_scale", "seed", "sample_steal",
)
REQUEST_TYPES = ("login_form", "login", "ballot", "review", "vote", "done")
# Proposed for this profile only. Not the T246 gate, which is unchanged above.
REALISTIC_COMPLETION_MINIMUM = 0.99
REALISTIC_P95_LIMITS_SECONDS = {"login": 2.0, "ballot": 3.0, "vote": 3.0}
STEAL_SAMPLE_SECONDS = 5.0
REALISTIC_RESOURCE_SAMPLE_SECONDS = 1.0
INVALID_SCALE_LABEL = "NOT A VALID CAPACITY RESULT"


def parse_range(text: str) -> Tuple[float, float]:
    """'5,15' -> (5.0, 15.0). Raises argparse.ArgumentTypeError for anything else."""
    try:
        low_text, high_text = text.split(",")
        low, high = float(low_text), float(high_text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not 'low,high' in seconds") from None
    if not (0 <= low <= high) or not math.isfinite(high):
        raise argparse.ArgumentTypeError(f"{text!r} needs 0 <= low <= high")
    return low, high


def build_schedule(
    voters: int, burst_voters: int, burst_minutes: float, tail_minutes: float, seed: int
) -> List[float]:
    """Sorted arrival offsets in seconds, before any time scale.

    min(burst_voters, voters) arrive uniformly in [0, burst_minutes); the rest arrive uniformly in
    [burst_minutes, burst_minutes + tail_minutes). The same seed gives the same list.
    """
    rng = random.Random(f"{seed}:schedule")
    burst = max(0, min(burst_voters, voters))
    tail = voters - burst
    burst_end = burst_minutes * 60.0
    tail_end = burst_end + tail_minutes * 60.0
    offsets = [rng.uniform(0.0, burst_end) for _ in range(burst)]
    offsets += [rng.uniform(burst_end, tail_end) for _ in range(tail)]
    return sorted(offsets)


def draw_pauses(
    seed: int,
    index: int,
    think_login: Tuple[float, float],
    think_ballot: Tuple[float, float],
    think_done: Tuple[float, float],
    time_scale: float = 1.0,
) -> Dict[str, float]:
    """One voter's three pauses in seconds, uniform in each range, divided by time_scale."""
    rng = random.Random(f"{seed}:pauses:{index}")
    return {
        "login": rng.uniform(*think_login) / time_scale,
        "ballot": rng.uniform(*think_ballot) / time_scale,
        "done": rng.uniform(*think_done) / time_scale,
    }


class RealisticRecorder:
    """Thread-safe counters shared by every voter thread. Counts, durations and byte totals only."""

    def __init__(self, sleep: Callable[[float], None] = time.sleep) -> None:
        self._lock = threading.Lock()
        self._sleep = sleep
        self.latencies: Dict[str, List[float]] = {name: [] for name in REQUEST_TYPES}
        self.bytes: Dict[str, int] = {name: 0 for name in REQUEST_TYPES}
        self.server_errors = 0
        self.failed_requests = 0
        self.in_flight = 0
        self.peak_in_flight = 0
        self.sessions = 0
        self.peak_sessions = 0

    def begin(self, name: str) -> None:
        with self._lock:
            self.in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)

    def end(self, name: str, seconds, nbytes, status) -> None:
        with self._lock:
            self.in_flight -= 1
            if seconds is None:
                self.failed_requests += 1
                return
            self.latencies.setdefault(name, []).append(seconds)
            self.bytes[name] = self.bytes.get(name, 0) + int(nbytes or 0)
            if status is not None and status >= 500:
                self.server_errors += 1

    def session_start(self) -> None:
        with self._lock:
            self.sessions += 1
            self.peak_sessions = max(self.peak_sessions, self.sessions)

    def session_end(self) -> None:
        with self._lock:
            self.sessions -= 1


class VoterHooks:
    """The hooks voter_flow calls for one voter: shared recorder plus this voter's own pauses."""

    def __init__(self, recorder: RealisticRecorder, pauses: Dict[str, float]) -> None:
        self.recorder = recorder
        self.pauses = pauses

    def begin(self, name: str) -> None:
        self.recorder.begin(name)

    def end(self, name: str, seconds, nbytes, status) -> None:
        self.recorder.end(name, seconds, nbytes, status)

    def pause(self, name: str) -> None:
        self.recorder._sleep(self.pauses[name])


# CPU steal (Linux /proc/stat), sampled on the machine that runs this script.


def parse_cpu_stat(text: str) -> Optional[Tuple[int, int]]:
    """(steal, total) jiffies from the aggregate 'cpu' line of /proc/stat, or None.

    Fields: user nice system idle iowait irq softirq steal guest guest_nice. Total is the first
    eight; guest time is already inside user and nice.
    """
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "cpu":
            try:
                numbers = [int(item) for item in parts[1:]]
            except ValueError:
                return None
            if len(numbers) < 8:
                return None
            return numbers[7], sum(numbers[:8])
    return None


def read_cpu_stat(path: str = "/proc/stat") -> Optional[Tuple[int, int]]:
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open(path, "r", encoding="ascii") as handle:
            return parse_cpu_stat(handle.read())
    except OSError:
        return None


def steal_summary(samples: List[Tuple[int, int]]) -> Optional[Dict[str, float]]:
    """Mean (whole span) and max (worst sample interval) steal percent, or None with under 2 samples."""
    if len(samples) < 2 or samples[-1][1] <= samples[0][1]:
        return None
    mean = 100.0 * (samples[-1][0] - samples[0][0]) / (samples[-1][1] - samples[0][1])
    worst = 0.0
    for (steal_a, total_a), (steal_b, total_b) in zip(samples, samples[1:]):
        if total_b > total_a:
            worst = max(worst, 100.0 * (steal_b - steal_a) / (total_b - total_a))
    return {"mean": mean, "max": worst, "samples": float(len(samples))}


class StealSampler(threading.Thread):
    def __init__(self, interval: float = STEAL_SAMPLE_SECONDS) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.samples: List[Tuple[int, int]] = []
        self._stop_event = threading.Event()

    def _record(self) -> None:
        reading = read_cpu_stat()
        if reading is not None:
            self.samples.append(reading)

    def run(self) -> None:
        self._record()
        while not self._stop_event.wait(self.interval):
            self._record()

    def stop(self) -> None:
        self._stop_event.set()
        self._record()

    def summary(self) -> Optional[Dict[str, float]]:
        return steal_summary(self.samples)


def request_summary(
    latencies: Dict[str, List[float]], byte_totals: Dict[str, int], completed: int
) -> Dict[str, Dict[str, float]]:
    """Per request type: count, p50, p95, p99, max (seconds) and bytes (total and per completed voter)."""
    rows: Dict[str, Dict[str, float]] = {}
    for name in REQUEST_TYPES:
        values = latencies.get(name, [])
        total = byte_totals.get(name, 0)
        rows[name] = {
            "n": len(values),
            "p50": percentile(values, 0.50),
            "p95": percentile(values, 0.95),
            "p99": percentile(values, 0.99),
            "max": percentile(values, 1.0),
            "bytes": total,
            "bytes_per_voter": (total / completed) if completed else 0.0,
        }
    return rows


def arrivals_per_minute(offsets: List[float]) -> List[int]:
    """Voters started in each wall-clock minute of the run, from the measured start offsets."""
    if not offsets:
        return []
    counts = [0] * (int(max(offsets) // 60) + 1)
    for offset in offsets:
        counts[int(offset // 60)] += 1
    return counts


def realistic_failures(
    voters: int,
    outcomes: Dict[str, int],
    summary: Dict[str, Dict[str, float]],
    totals: Dict[str, object],
    expected_positions: int,
    server_errors: int,
) -> List[str]:
    """Items that fail the proposed REALISTIC thresholds. Empty means REALISTIC PASS."""
    failed: List[str] = []
    completed = outcomes.get("voted", 0)
    if voters < 1 or completed < REALISTIC_COMPLETION_MINIMUM * voters:
        failed.append(f"completion {completed}/{voters} is below {REALISTIC_COMPLETION_MINIMUM:.0%}")
    if server_errors or outcomes.get("server_error", 0):
        failed.append(f"5xx responses: {max(server_errors, outcomes.get('server_error', 0))}")
    duplicate = outcomes.get("already_voted", 0) + max(0, int(totals["selections"]) - completed * expected_positions)
    lost = max(0, completed - int(totals["voted"])) + max(0, completed * expected_positions - int(totals["selections"]))
    if duplicate or int(totals["voted"]) > completed:
        failed.append("duplicate votes")
    if lost:
        failed.append("lost votes")
    for name, limit in REALISTIC_P95_LIMITS_SECONDS.items():
        row = summary[name]
        if not row["n"]:
            failed.append(f"{name} p95: no samples")
        elif row["p95"] > limit:
            failed.append(f"{name} p95 {row['p95']:.3f} s is above {limit:g} s")
    return failed


def format_range(pair: Tuple[float, float]) -> str:
    return f"{pair[0]:g},{pair[1]:g}"


def realistic_report(
    results: List[VoterResult],
    elapsed: float,
    recorder: RealisticRecorder,
    start_offsets: List[float],
    totals: Dict[str, object],
    expected_voters: int,
    expected_positions: int,
    time_scale: float,
    steal: Optional[Dict[str, float]] = None,
    steal_requested: bool = False,
    before: Optional[MemoryReading] = None,
    after: Optional[MemoryReading] = None,
    sampler: Optional[MemorySampler] = None,
    connections: Optional[ConnectionSampler] = None,
) -> int:
    """Print counts and timings only. Verdict only when time_scale is 1; exit 0 means no failure."""
    valid = time_scale == 1
    outcomes: Dict[str, int] = {}
    for result in results:
        outcomes[result.outcome] = outcomes.get(result.outcome, 0) + 1
    completed = outcomes.get("voted", 0)
    summary = request_summary(recorder.latencies, recorder.bytes, completed)

    print("")
    if not valid:
        print(f"{INVALID_SCALE_LABEL}: --time-scale {time_scale:g} shortens every arrival and pause (smoke run only).")
    print("Realistic-arrival profile (T266; separate from the T246 gate)")
    print(f"Voters started: {len(results)} of {expected_voters}; completed: {completed}")
    print("Failures by type:")
    failures = {name: count for name, count in outcomes.items() if name != "voted"}
    if failures:
        for name in sorted(failures):
            print(f"  {name}: {failures[name]}")
    else:
        print("  none")
    print(f"Failed requests with no response (timeout or transport): {recorder.failed_requests}")
    print(f"5xx responses: {recorder.server_errors}")
    print(f"Peak concurrent voters mid-session: {recorder.peak_sessions}")
    print(f"Peak in-flight requests: {recorder.peak_in_flight}")
    print(f"Wall clock: {elapsed:.1f} s")

    print("")
    print("Per request type (latency in ms):")
    for name in REQUEST_TYPES:
        row = summary[name]
        print(
            f"  {name:<10} n={int(row['n']):<5} p50={row['p50'] * 1000:8.1f} p95={row['p95'] * 1000:8.1f} "
            f"p99={row['p99'] * 1000:8.1f} max={row['max'] * 1000:8.1f}"
        )

    print("")
    print("Arrivals per minute of wall clock (measured start times):")
    for minute, count in enumerate(arrivals_per_minute(start_offsets)):
        print(f"  minute {minute:>3}: {count}")

    print("")
    print("Bytes (response status line, headers and body as counted by the client):")
    for name in REQUEST_TYPES:
        row = summary[name]
        print(f"  {name:<10} total={int(row['bytes']):>10}  per completed voter={row['bytes_per_voter']:10.0f}")
    total_bytes = sum(int(summary[name]["bytes"]) for name in REQUEST_TYPES)
    print(f"  total      {total_bytes:>10}  per completed voter={(total_bytes / completed) if completed else 0.0:10.0f}")

    if steal_requested:
        print("")
        if steal is None:
            print("CPU steal: NOT MEASURED")
        else:
            print(
                f"CPU steal on this host: mean {steal['mean']:.2f} percent, max {steal['max']:.2f} percent "
                f"({int(steal['samples'])} samples)"
            )

    if before is not None and after is not None and sampler is not None:
        print("")
        print(
            f"Memory: available before {before.available_mb:.1f} MB, after {after.available_mb:.1f} MB, "
            f"minimum during {sampler.min_available_mb or 0.0:.1f} MB; "
            f"peak swap used {sampler.max_swap_used_mb or 0.0:.1f} MB"
        )
    if connections is not None and connections.available:
        print(f"Peak client connections: {connections.max_client_connections}")

    print("")
    print(
        f"Database totals: registered {totals['registered']}, voted {totals['voted']}, "
        f"selections {totals['selections']} (expected {completed * expected_positions}), "
        f"active sessions {totals['active_sessions']}"
    )

    if not valid:
        print("")
        print(f"{INVALID_SCALE_LABEL}. No verdict is given for a scaled run.")
        clean = (
            completed == expected_voters
            and not recorder.server_errors
            and not recorder.failed_requests
        )
        return 0 if clean else 1

    failed = realistic_failures(
        expected_voters, outcomes, summary, totals, expected_positions, recorder.server_errors
    )
    print("")
    if failed:
        print("REALISTIC FAIL: " + "; ".join(failed))
        return 1
    print("REALISTIC PASS")
    return 0


def run_realistic(
    seeded: List[str],
    host: str,
    port: int,
    expected_positions: int,
    settings: Dict[str, object],
    use_https: bool = False,
) -> Tuple[List[VoterResult], float, RealisticRecorder, List[float]]:
    """Start each voter at its scheduled time and let it run with pauses between steps."""
    scale = float(settings["time_scale"])
    schedule = build_schedule(
        len(seeded), int(settings["burst_voters"]), float(settings["burst_minutes"]),
        float(settings["tail_minutes"]), int(settings["seed"]),
    )
    recorder = RealisticRecorder()
    results: List[Optional[VoterResult]] = [None] * len(seeded)
    started_at: List[float] = [0.0] * len(seeded)
    t0 = time.perf_counter()

    def worker(index: int, matric: str, arrival: float) -> None:
        delay = t0 + arrival / scale - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        started_at[index] = time.perf_counter() - t0
        hooks = VoterHooks(
            recorder,
            draw_pauses(
                int(settings["seed"]), index, settings["think_login"], settings["think_ballot"],
                settings["think_done"], scale,
            ),
        )
        recorder.session_start()
        try:
            results[index] = voter_flow(
                host, port, REQUEST_TIMEOUT_SECONDS, matric, choice_index=index,
                expected_positions=expected_positions, use_https=use_https, hooks=hooks,
            )
        finally:
            recorder.session_end()

    threads = [
        threading.Thread(target=worker, args=(index, matric, schedule[index]), daemon=True)
        for index, matric in enumerate(seeded)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - t0
    done = [i for i, item in enumerate(results) if item is not None]
    return [results[i] for i in done], elapsed, recorder, [started_at[i] for i in done]


def run_realistic_profile(
    conn: psycopg.Connection,
    owner_url: str,
    host: str,
    port: int,
    use_https: bool,
    seeded: List[str],
    expected_positions: int,
    args,
    settings: Dict[str, object],
) -> int:
    scale = float(settings["time_scale"])
    if scale != 1:
        print(f"{INVALID_SCALE_LABEL}: --time-scale {scale:g}; smoke run only, no capacity verdict will be given.")
    print(
        f"Profile realistic: {len(seeded)} voters, {min(int(settings['burst_voters']), len(seeded))} in the first "
        f"{settings['burst_minutes']:g} min, the rest in the next {settings['tail_minutes']:g} min; "
        f"seed {settings['seed']}; time scale {scale:g}."
    )
    before = read_memory()
    sampler = MemorySampler(REALISTIC_RESOURCE_SAMPLE_SECONDS)
    connections = ConnectionSampler(owner_url, REALISTIC_RESOURCE_SAMPLE_SECONDS)
    steal = StealSampler() if args.sample_steal else None
    sampler.start()
    connections.start()
    if steal is not None:
        steal.start()
    results, elapsed, recorder, start_offsets = run_realistic(
        seeded, host, port, expected_positions, settings, use_https=use_https,
    )
    sampler.stop()
    connections.stop()
    if steal is not None:
        steal.stop()
    sampler.join(timeout=5)
    connections.join(timeout=5)
    after = read_memory()
    return realistic_report(
        results, elapsed, recorder, start_offsets, database_totals(conn),
        expected_voters=len(seeded), expected_positions=expected_positions, time_scale=scale,
        steal=steal.summary() if steal is not None else None,
        steal_requested=steal is not None,
        before=before, after=after, sampler=sampler, connections=connections,
    )


def resolve_realistic_settings(args) -> Dict[str, object]:
    """Fill every realistic flag the caller left out with its default."""
    return {
        key: (REALISTIC_DEFAULTS[key] if getattr(args, key) is None else getattr(args, key))
        for key in REALISTIC_DEFAULTS if key != "voters"
    }


def validate_realistic_settings(settings: Dict[str, object]) -> Optional[str]:
    if int(settings["burst_voters"]) < 0:
        return "--burst-voters must be 0 or more."
    if float(settings["burst_minutes"]) <= 0 or float(settings["tail_minutes"]) <= 0:
        return "--burst-minutes and --tail-minutes must be above 0."
    if not float(settings["time_scale"]) > 0 or not math.isfinite(float(settings["time_scale"])):
        return "--time-scale must be above 0."
    return None


# --------------------------------------------------------------------------
# External mode (T268): realistic profile against a public HTTPS rehearsal host,
# from another machine. No database, no seeding, no database verification.
# --------------------------------------------------------------------------

EXTERNAL_MATRIC_PATTERN = re.compile(r"RUN/2026/[0-9]{4}")
EXTERNAL_FLAGS = ("external", "matric_file", "confirm_rehearsal_host")
EXTERNAL_NOT_ALLOWED = ("--roster", "--positions")
EXTERNAL_INTEGRITY_NOTICE = (
    "VOTE INTEGRITY NOT VERIFIED BY THIS CLIENT. It saw only HTTP statuses and the done page; it has "
    "no database access. Check on the server, in the admin console tally: voted must equal "
    "{completed} (this run's completed voters, plus any earlier rehearsal votes) and every position's "
    "candidate counts must sum to the same figure."
)


def load_matric_file(path: str) -> List[str]:
    """Matric numbers, one per line. Returns the list, or raises ValueError naming the line number.

    Every matric must be RUN/2026/ plus four digits, exactly; no surrounding spaces, no duplicates.
    Blank lines are skipped. The message never prints the matric itself (it may be real by mistake).
    """
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read --matric-file ({type(exc).__name__})") from None
    matrics: List[str] = []
    seen = set()
    for number, line in enumerate(text.splitlines(), start=1):
        if line == "":
            continue
        if not EXTERNAL_MATRIC_PATTERN.fullmatch(line):
            raise ValueError(f"line {number} of --matric-file is not RUN/2026/NNNN; nothing was sent")
        if line in seen:
            raise ValueError(f"line {number} of --matric-file repeats an earlier matric; nothing was sent")
        seen.add(line)
        matrics.append(line)
    if not matrics:
        raise ValueError("--matric-file holds no matric numbers")
    return matrics


def check_external_target(base_url: str, confirm_host: Optional[str]) -> Tuple[Optional[str], Optional[Tuple[str, int]]]:
    """(problem, None) or (None, (host, port)). https only, origin only, explicit host confirmation."""
    parts = urlsplit(base_url)
    if parts.scheme != "https":
        return "--external needs an https:// --base-url.", None
    if (not parts.hostname or parts.path not in ("", "/") or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None):
        return "--base-url must be an https:// origin with no path, query or credentials.", None
    if not confirm_host:
        return "--external needs --confirm-rehearsal-host <host>, the exact host of --base-url.", None
    if confirm_host != parts.hostname:
        return "--confirm-rehearsal-host does not equal the host in --base-url.", None
    try:
        port = parts.port or 443
    except ValueError:
        return "--base-url has an invalid port.", None
    return None, (parts.hostname, port)


def external_failures(
    voters: int, outcomes: Dict[str, int], summary: Dict[str, Dict[str, float]], server_errors: int
) -> List[str]:
    """Items that fail, judged only from what the client saw. Empty means EXTERNAL PASS (client side)."""
    failed: List[str] = []
    completed = outcomes.get("voted", 0)
    if voters < 1 or completed < REALISTIC_COMPLETION_MINIMUM * voters:
        failed.append(f"completion {completed}/{voters} is below {REALISTIC_COMPLETION_MINIMUM:.0%}")
    if server_errors or outcomes.get("server_error", 0):
        failed.append(f"5xx responses: {max(server_errors, outcomes.get('server_error', 0))}")
    if outcomes.get("already_voted", 0):
        failed.append(f"already_voted responses: {outcomes['already_voted']} (matrics reused from an earlier run?)")
    for name, limit in REALISTIC_P95_LIMITS_SECONDS.items():
        row = summary[name]
        if not row["n"]:
            failed.append(f"{name} p95: no samples")
        elif row["p95"] > limit:
            failed.append(f"{name} p95 {row['p95']:.3f} s is above {limit:g} s")
    return failed


def external_report(
    results: List[VoterResult],
    elapsed: float,
    recorder: RealisticRecorder,
    start_offsets: List[float],
    expected_voters: int,
    time_scale: float,
    steal: Optional[Dict[str, float]] = None,
    steal_requested: bool = False,
) -> int:
    """Client-side report. Counts and timings only. Exit 0 means no client-side failure."""
    valid = time_scale == 1
    outcomes: Dict[str, int] = {}
    for result in results:
        outcomes[result.outcome] = outcomes.get(result.outcome, 0) + 1
    completed = outcomes.get("voted", 0)
    summary = request_summary(recorder.latencies, recorder.bytes, completed)

    print("")
    if not valid:
        print(f"{INVALID_SCALE_LABEL}: --time-scale {time_scale:g} shortens every arrival and pause (smoke run only).")
    print("External realistic-arrival run (T268): client side only")
    print(f"Voters started: {len(results)} of {expected_voters}; completed (done page seen): {completed}")
    print("Failures by type:")
    failures = {name: count for name, count in outcomes.items() if name != "voted"}
    if failures:
        for name in sorted(failures):
            print(f"  {name}: {failures[name]}")
    else:
        print("  none")
    print(f"Failed requests with no response (timeout or transport): {recorder.failed_requests}")
    print(f"5xx responses: {recorder.server_errors}")
    print(f"Peak concurrent voters mid-session: {recorder.peak_sessions}")
    print(f"Peak in-flight requests: {recorder.peak_in_flight}")
    print(f"Wall clock: {elapsed:.1f} s")
    print("Latency here includes this machine's network path and TLS; it is not a server-side or VM figure.")

    print("")
    print("Per request type (latency in ms):")
    for name in REQUEST_TYPES:
        row = summary[name]
        print(
            f"  {name:<10} n={int(row['n']):<5} p50={row['p50'] * 1000:8.1f} p95={row['p95'] * 1000:8.1f} "
            f"p99={row['p99'] * 1000:8.1f} max={row['max'] * 1000:8.1f}"
        )

    print("")
    print("Arrivals per minute of wall clock (measured start times):")
    for minute, count in enumerate(arrivals_per_minute(start_offsets)):
        print(f"  minute {minute:>3}: {count}")

    print("")
    print("Bytes (response status line, headers and body as counted by the client):")
    for name in REQUEST_TYPES:
        row = summary[name]
        print(f"  {name:<10} total={int(row['bytes']):>10}  per completed voter={row['bytes_per_voter']:10.0f}")
    total_bytes = sum(int(summary[name]["bytes"]) for name in REQUEST_TYPES)
    print(f"  total      {total_bytes:>10}  per completed voter={(total_bytes / completed) if completed else 0.0:10.0f}")

    if steal_requested:
        print("")
        if steal is None:
            print("CPU steal on this machine: NOT MEASURED")
        else:
            print(
                f"CPU steal on this machine (not the server): mean {steal['mean']:.2f} percent, "
                f"max {steal['max']:.2f} percent ({int(steal['samples'])} samples)"
            )

    print("")
    print(EXTERNAL_INTEGRITY_NOTICE.format(completed=completed))

    if not valid:
        print("")
        print(f"{INVALID_SCALE_LABEL}. No verdict is given for a scaled run.")
        clean = completed == expected_voters and not recorder.server_errors and not recorder.failed_requests
        return 0 if clean else 1

    failed = external_failures(expected_voters, outcomes, summary, recorder.server_errors)
    print("")
    if failed:
        print("EXTERNAL FAIL (client side): " + "; ".join(failed))
        return 1
    print("EXTERNAL PASS (client side only; vote integrity not verified, see above)")
    return 0


def run_external(args, settings: Dict[str, object]) -> int:
    """Validate every guard, print the target, then run the realistic schedule. No database."""
    explicit = [flag for flag in EXTERNAL_NOT_ALLOWED
                if any(arg == flag or arg.startswith(flag + "=") for arg in sys.argv[1:])]
    if explicit:
        print("REFUSED: " + ", ".join(explicit) + " do not apply to --external (no database, no seeding).",
              file=sys.stderr)
        return 1
    if not args.matric_file:
        print("REFUSED: --external needs --matric-file (one matric per line).", file=sys.stderr)
        return 1
    problem, target = check_external_target(args.base_url, args.confirm_rehearsal_host)
    if problem:
        print(f"REFUSED: {problem}", file=sys.stderr)
        return 1
    try:
        matrics = load_matric_file(args.matric_file)
    except ValueError as exc:
        print(f"REFUSED: {exc}.", file=sys.stderr)
        return 1
    voters = len(matrics) if args.voters is None else args.voters
    if voters < 1:
        print("REFUSED: --voters must be at least 1.", file=sys.stderr)
        return 1
    if voters > len(matrics):
        print(f"REFUSED: --voters {voters} is more than the {len(matrics)} matrics in --matric-file.",
              file=sys.stderr)
        return 1
    host, port = target
    seeded = matrics[:voters]
    scale = float(settings["time_scale"])
    print(f"EXTERNAL MODE: target host {host} port {port} (https). No database access, no seeding.")
    print("Only synthetic RUN/2026/NNNN matrics are sent. Use a rehearsal server, never a live election.")
    if scale != 1:
        print(f"{INVALID_SCALE_LABEL}: --time-scale {scale:g}; smoke run only, no capacity verdict will be given.")
    print(
        f"Profile realistic: {len(seeded)} voters, {min(int(settings['burst_voters']), len(seeded))} in the first "
        f"{settings['burst_minutes']:g} min, the rest in the next {settings['tail_minutes']:g} min; "
        f"seed {settings['seed']}; time scale {scale:g}."
    )
    steal = StealSampler() if args.sample_steal else None
    if steal is not None:
        steal.start()
    results, elapsed, recorder, start_offsets = run_realistic(
        seeded, host, port, None, settings, use_https=True,
    )
    if steal is not None:
        steal.stop()
    return external_report(
        results, elapsed, recorder, start_offsets, expected_voters=len(seeded), time_scale=scale,
        steal=steal.summary() if steal is not None else None, steal_requested=steal is not None,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--voters", type=int, default=None,
                        help="voters who complete a vote (default 200; 500 with --profile realistic)")
    parser.add_argument("--roster", type=int, default=DEFAULT_ROSTER,
                        help="registered synthetic voters seeded (default 1500)")
    parser.add_argument("--positions", type=int, default=DEFAULT_POSITIONS,
                        help="synthetic positions on the ballot, 1 to 50 (default 50)")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    realistic = parser.add_argument_group(
        "realistic profile (T266; only with --profile realistic; not the T246 gate)")
    realistic.add_argument("--profile", choices=("default", "realistic"), default="default",
                           help="default is the T246 gate; realistic is the front-loaded arrival profile")
    realistic.add_argument("--burst-voters", type=int, default=None,
                           help="voters arriving in the first --burst-minutes (default 400)")
    realistic.add_argument("--burst-minutes", type=float, default=None,
                           help="length of the burst window in minutes (default 15)")
    realistic.add_argument("--tail-minutes", type=float, default=None,
                           help="length of the window after the burst, in minutes (default 15)")
    realistic.add_argument("--think-login", type=parse_range, default=None, metavar="LOW,HIGH",
                           help="seconds before submitting the login (default 5,15)")
    realistic.add_argument("--think-ballot", type=parse_range, default=None, metavar="LOW,HIGH",
                           help="seconds between loading the ballot and submitting it (default 45,150)")
    realistic.add_argument("--think-done", type=parse_range, default=None, metavar="LOW,HIGH",
                           help="seconds on the done page (default 2,5)")
    realistic.add_argument("--time-scale", type=float, default=None,
                           help="divide every arrival time and pause by this (default 1); "
                                "any other value is labelled NOT A VALID CAPACITY RESULT")
    realistic.add_argument("--seed", type=int, default=None,
                           help="random seed for arrivals and pauses (default 1)")
    realistic.add_argument("--sample-steal", action="store_true", default=None,
                           help="sample CPU steal from /proc/stat every 5 s (Linux only)")
    external = parser.add_argument_group(
        "external mode (T268; only with --profile realistic --external; no database access)")
    external.add_argument("--external", action="store_true", default=None,
                          help="drive a public https rehearsal server from this machine; no database, "
                               "no seeding, client-side checks only")
    external.add_argument("--matric-file", default=None, metavar="FILE",
                          help="one matric per line, each RUN/2026/NNNN (see scripts/make_synthetic_roster.py)")
    external.add_argument("--confirm-rehearsal-host", default=None, metavar="HOST",
                          help="must equal the host in --base-url; proves you meant this server")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    realistic = args.profile == "realistic"
    if not realistic:
        stray = [key for key in REALISTIC_ONLY_FLAGS if getattr(args, key) is not None]
        if stray:
            print("REFUSED: " + ", ".join("--" + key.replace("_", "-") for key in stray)
                  + " need --profile realistic.", file=sys.stderr)
            return 1
    stray = [key for key in EXTERNAL_FLAGS if getattr(args, key) is not None]
    if stray and not args.external:
        print("REFUSED: " + ", ".join("--" + key.replace("_", "-") for key in stray)
              + " need --external.", file=sys.stderr)
        return 1
    if args.external and not realistic:
        print("REFUSED: --external needs --profile realistic.", file=sys.stderr)
        return 1
    settings = resolve_realistic_settings(args) if realistic else {}
    if realistic:
        problem = validate_realistic_settings(settings)
        if problem:
            print(f"REFUSED: {problem}", file=sys.stderr)
            return 1
    if args.external:
        return run_external(args, settings)
    if args.voters is None:
        args.voters = REALISTIC_DEFAULTS["voters"] if realistic else DEFAULT_VOTERS

    if args.voters < 1:
        print("REFUSED: --voters must be at least 1.", file=sys.stderr)
        return 1
    if args.roster < args.voters:
        print("REFUSED: --roster must be at least --voters.", file=sys.stderr)
        return 1
    if not 1 <= args.positions <= MAX_POSITIONS:
        print(f"REFUSED: --positions must be from 1 to {MAX_POSITIONS}.", file=sys.stderr)
        return 1

    owner_url = os.environ.get("LOAD_TEST_DATABASE_URL", DEFAULT_OWNER_URL)

    parts = urlsplit(args.base_url)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        print("REFUSED: --base-url must be an http:// or https:// origin with no path.", file=sys.stderr)
        return 1
    host = parts.hostname
    use_https = parts.scheme == "https"
    port = parts.port or (443 if use_https else 80)

    conn = connect_owner(owner_url)
    try:
        dbname = conn.info.dbname
        print(f"Load test database: {dbname} (role {OWNER_ROLE}); base URL {args.base_url}")
        print(
            f"Seeding {args.roster} synthetic named voters and a candidate-only ballot "
            f"of {args.positions} positions; {args.voters} will vote "
            f"{'on the realistic arrival schedule' if realistic else 'concurrently'}..."
        )
        roster = seed_fixture(conn, args.roster, positions=args.positions)
        seeded = roster[: args.voters]
        admin_sessions = start_admin_sessions(conn, ADMIN_CONSOLES)

        totals = database_totals(conn)
        expected_positions = int(totals["positions"])
        if expected_positions < 1:
            print("REFUSED: the seeded election has no positions.", file=sys.stderr)
            return 1

        # Prove --base-url is serving this database with one login only. The measured
        # relogin replaces this smoke session, so the same synthetic voter can still vote.
        smoke = voter_flow(
            host,
            port,
            REQUEST_TIMEOUT_SECONDS,
            seeded[0],
            choice_index=0,
            expected_positions=expected_positions,
            submit=False,
            use_https=use_https,
        )
        if smoke.outcome != "logged_in":
            print(
                f"REFUSED: the app at {args.base_url} did not accept a seeded voter "
                f"(smoke login outcome: {smoke.outcome}). It is probably not serving "
                f"database {dbname}; check DATABASE_URL_VOTER for that app.",
                file=sys.stderr,
            )
            return 1
        print("Smoke login succeeded; starting the measured run.")

        if realistic:
            return run_realistic_profile(
                conn, owner_url, host, port, use_https, seeded, expected_positions,
                args, settings,
            )

        before = read_memory()
        sampler = MemorySampler()
        connections = ConnectionSampler(owner_url)
        probes = [
            AdminProbe(host, port, use_https, owner_url, session, read)
            for session in admin_sessions
            for read in ADMIN_READS
        ]
        sampler.start()
        connections.start()
        for probe in probes:
            probe.start()
        results, elapsed = run_scale(
            seeded, host, port, expected_positions, use_https=use_https,
        )
        for probe in probes:
            probe.stop()
        for probe in probes:
            probe.join(timeout=10)
        sampler.stop()
        connections.stop()
        sampler.join(timeout=5)
        connections.join(timeout=5)
        after = read_memory()

        totals = database_totals(conn)
        admin_times, admin_errors, admin_error_reasons = merge_admin_timings(probes)
        return report(
            results,
            elapsed,
            before,
            after,
            sampler,
            connections,
            totals,
            expected_voters=args.voters,
            expected_positions=expected_positions,
            expected_roster=args.roster,
            admin_times=admin_times,
            admin_errors=admin_errors,
            admin_error_reasons=admin_error_reasons,
        )
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
