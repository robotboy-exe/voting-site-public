#!/usr/bin/env python3
"""Constitution Security Probes Runner for Online Student Election.

Executes probes directly using real psycopg 3 driver and database roles.
Probes implemented for Phase 2:
- Probe 1: Direct table access denied for voter_app and admin_app, and catalog-proven for the dormant reporting role, on all voting tables
- Probe 8: Temp table shadowing prevention (functions pin search_path with pg_temp last)
- Probe 9: PUBLIC EXECUTE revoked on application functions
- Probe 55: admin_record_picture_upload and admin_record_picture_delete are executable by admin_app only (not PUBLIC, voter_app, close_role or reporting)
- Probe 54: no function (extension functions included) executable by PUBLIC or an app role beyond the named application functions
- Probe 14: track_commit_timestamp is off
- Probe 20: CSP and cache headers on voter/app responses, and same-origin digest-named candidate pictures (self-contained HTTP test)
- Probe 34: post-close voter results (eligible matric, committed close, results_audience 'voters'; every other case refused)
- Probe 36: candidate-picture validation, same-origin serving, served-byte digest and ballot-hash binding
- Probe 21: voter_app and admin_app cannot DELETE/TRUNCATE or disable triggers/guards; reporting is catalog-proven unable to
"""

import base64
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from html.parser import HTMLParser
from datetime import datetime, timedelta
from pathlib import Path

# Auto-reexec into project .venv if not already running in a virtual environment
REPO_ROOT = Path(__file__).resolve().parent.parent
venv_python = REPO_ROOT / ".venv" / "bin" / "python"
if venv_python.exists() and sys.prefix != str(REPO_ROOT / ".venv"):
    os.execv(str(venv_python), [str(venv_python)] + sys.argv)

# Ensure repo root is on sys.path regardless of execution directory or python invocation
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import psycopg
from probes.lib import ProbeRunner, assert_reporting_dormant, force_open_election, unauthorized_function_privileges
from app.config import Config
from app import create_app

VOTING_TABLES = [
    "election",
    "position",
    "choice",
    "voter",
    "voting_code",
    "voter_session",
    "send_batch",
    "send_record",
    "selection",
    "admin_session",
    "admin_action",
    "security_event",
    "reconciliation_addendum",
    "tally_snapshot",
    "reconciliation_snapshot",
]


_T159_TABLE_PRIVS = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
_T159_SEQUENCE_PRIVS = ("USAGE", "SELECT", "UPDATE")
_T159_COLUMN_PRIVS = "SELECT,INSERT,UPDATE,REFERENCES"


def _t159_public_relations(cur):
    """Every table-like relation and every sequence in schema public, read from the catalog.

    Returns (relations, sequences). Relations cover ordinary and partitioned tables, views, materialized
    views and foreign tables, so a view over ballot data cannot hide from the probe.
    """
    cur.execute("""
        SELECT c.relkind, c.relname
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_depend d ON d.objid = c.oid AND d.deptype = 'e'
        WHERE n.nspname = 'public' AND d.objid IS NULL AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
        ORDER BY c.relname;
    """)
    rows = cur.fetchall()
    relations = [name for kind, name in rows if kind != "S"]
    sequences = [name for kind, name in rows if kind == "S"]
    missing = sorted(set(VOTING_TABLES) - set(relations))
    assert not missing, f"Catalog is missing expected voting tables: {missing}"
    return relations, sequences


def _t159_table_privilege_names(cur):
    cur.execute("SHOW server_version_num;")
    # MAINTAIN exists from PostgreSQL 17.
    return _T159_TABLE_PRIVS + (("MAINTAIN",) if int(cur.fetchone()[0]) >= 170000 else ())


def _t159_assert_no_relation_privileges(cur, grantee, relations, sequences) -> int:
    """`grantee` ('PUBLIC' or a role) holds no privilege of any kind on any public relation or sequence."""
    quoted = grantee.lower() if grantee == "PUBLIC" else grantee  # has_*_privilege spells the pseudo-role 'public'
    held = []
    table_privs = _t159_table_privilege_names(cur)
    for rel in relations:
        for priv in table_privs:
            cur.execute("SELECT has_table_privilege(%s, %s::regclass, %s);", (quoted, f"public.{rel}", priv))
            if cur.fetchone()[0]:
                held.append(f"{priv} on {rel}")
        cur.execute("SELECT has_any_column_privilege(%s, %s::regclass, %s);", (quoted, f"public.{rel}", _T159_COLUMN_PRIVS))
        if cur.fetchone()[0]:
            held.append(f"column privilege on {rel}")
    for seq in sequences:
        for priv in _T159_SEQUENCE_PRIVS:
            cur.execute("SELECT has_sequence_privilege(%s, %s::regclass, %s);", (quoted, f"public.{seq}", priv))
            if cur.fetchone()[0]:
                held.append(f"{priv} on sequence {seq}")
    assert not held, f"{grantee} holds unauthorized privileges: {held}"
    return len(relations) + len(sequences)


def probe_1_table_access_denied(runner: ProbeRunner) -> str:
    """Probe 1: Direct SELECT/INSERT/UPDATE/DELETE/TRUNCATE on every voting table denied for app roles.

    Tables and sequences come from the catalog, not a hand-kept list. A denial counts only when PostgreSQL
    raises InsufficientPrivilege; a NOT NULL or other constraint error would mean the privilege check passed.
    """
    from psycopg import sql

    roles = [
        ("voter_app", runner.voter_url),
        ("admin_app", runner.admin_url),
    ]
    if runner.close_url:
        roles.append(("close_role", runner.close_url))

    # reporting is dormant and cannot log in: prove it from the catalog, never by logging in.
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            relations, sequences = _t159_public_relations(cur)
            # UPDATE needs a real column name or parsing fails before the privilege check runs.
            cur.execute("""
                SELECT c.relname, (SELECT a.attname FROM pg_attribute a
                                   WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                                   ORDER BY a.attnum LIMIT 1)
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = ANY(%s);
            """, (relations,))
            first_column = dict(cur.fetchall())
            assert all(first_column.get(r) for r in relations), "a public relation has no column"
            assert_reporting_dormant(cur, relations)
            for grantee in ("PUBLIC", "voter_app", "admin_app", "close_role", "reporting"):
                _t159_assert_no_relation_privileges(cur, grantee, relations, sequences)

    def denied(cur, conn, role_name, verb, statement):
        try:
            cur.execute(statement)
        except psycopg.errors.InsufficientPrivilege:
            conn.rollback()
            return
        except psycopg.Error as exc:
            conn.rollback()
            raise AssertionError(
                f"Role {role_name} {verb} was not refused by privilege ({type(exc).__name__}): {exc}"
            ) from None
        conn.rollback()
        raise AssertionError(f"Role {role_name} was able to {verb}")

    for role_name, url in roles:
        with psycopg.connect(url, autocommit=False) as conn:
            with conn.cursor() as cur:
                for table in relations:
                    ident = sql.Identifier(table)
                    denied(cur, conn, role_name, f"SELECT from {table}",
                           sql.SQL("SELECT 1 FROM {} LIMIT 1;").format(ident))
                    denied(cur, conn, role_name, f"INSERT into {table}",
                           sql.SQL("INSERT INTO {} DEFAULT VALUES;").format(ident))
                    denied(cur, conn, role_name, f"UPDATE {table}",
                           sql.SQL("UPDATE {0} SET {1} = {1} WHERE false;").format(
                               ident, sql.Identifier(first_column[table])))
                    denied(cur, conn, role_name, f"DELETE from {table}",
                           sql.SQL("DELETE FROM {};").format(ident))
                    denied(cur, conn, role_name, f"TRUNCATE {table}",
                           sql.SQL("TRUNCATE {};").format(ident))
                for seq in sequences:
                    denied(cur, conn, role_name, f"nextval on {seq}",
                           sql.SQL("SELECT nextval({});").format(sql.Literal(f"public.{seq}")))

    return (
        f"Denied by InsufficientPrivilege on all {len(relations)} public relations and {len(sequences)} sequences "
        f"for {', '.join(r for r, _ in roles)}; PUBLIC, those roles and reporting hold no table, column or sequence "
        "privilege (catalog); reporting is NOLOGIN with zero grants"
    )


def probe_8_temp_table_shadowing(runner: ProbeRunner) -> str:
    """Probe 8: Temp table shadowing prevention (search_path pinned with pg_temp last for all SECURITY DEFINER functions)."""
    # 1. Inspect pg_proc for every application SECURITY DEFINER function
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.proname, p.proconfig
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                LEFT JOIN pg_depend d ON d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname = 'public' AND d.objid IS NULL AND p.prosecdef = true;
            """)
            rows = cur.fetchall()
            assert len(rows) > 0, "No SECURITY DEFINER functions found in schema!"
            for proname, proconfig in rows:
                assert proconfig is not None, f"Function {proname} has no pinned configuration!"
                search_paths = [cfg for cfg in proconfig if cfg.startswith("search_path=")]
                assert search_paths, f"Function {proname} does not pin search_path!"
                sp_val = search_paths[0].split("=", 1)[1]
                parts = [p.strip() for p in sp_val.split(",")]
                assert parts[-1] == "pg_temp", (
                    f"Function {proname} does not pin pg_temp last! search_path={sp_val}"
                )

    # 2. Behavioral verification: create temp table shadowing election and execute public_election_info
    with psycopg.connect(runner.voter_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TEMP TABLE election (
                    status text
                );
                INSERT INTO election (status) VALUES ('HACKED_STATUS');
            """)
            cur.execute("SELECT public_election_info();")
            row = cur.fetchone()
            if row is not None and row[0] is not None:
                assert row[0].get("status") != "HACKED_STATUS", "Function read from temp table shadow instead of real table!"
            conn.rollback()

    return "All SECURITY DEFINER functions pin search_path with pg_temp last; temp table shadow ignored"


def probe_9_public_execute_revoked(runner: ProbeRunner) -> str:
    """Probe 9: PUBLIC EXECUTE on every application function (not extension built-ins) is revoked."""
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.proname
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                LEFT JOIN pg_depend d ON d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname = 'public'
                  AND d.objid IS NULL
                  AND has_function_privilege('public', p.oid, 'EXECUTE');
            """)
            rows = cur.fetchall()
            leaked = [r[0] for r in rows]
            assert len(leaked) == 0, f"PUBLIC has EXECUTE on application functions: {leaked}"

    return "PUBLIC has no EXECUTE privilege on application functions"


def probe_14_track_commit_timestamp_off(runner: ProbeRunner) -> str:
    """Probe 14: track_commit_timestamp is off."""
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SHOW track_commit_timestamp;")
            val = cur.fetchone()[0]
            assert val.lower() == "off", f"track_commit_timestamp is {val}, expected off"

    return "track_commit_timestamp is off"


# Two real 400x400 lossless WebP files (48 bytes each), used by Probes 20 and 36.
_PROBE_WEBP_A = base64.b64decode("UklGRigAAABXRUJQVlA4TBwAAAAvj8FjAAdQrXoUtP8BAEX6/58i+p/63//+97+I")
_PROBE_WEBP_B = base64.b64decode("UklGRigAAABXRUJQVlA4TBwAAAAvj8FjAAdQniIXpf8BAEX6/58i+p/63//+97+I")


def _parse_csp(csp: str) -> dict:
    directives = {}
    for part in csp.split(";"):
        tokens = part.split()
        if tokens:
            directives[tokens[0]] = tokens[1:]
    return directives


class _HTMLImgFinder(HTMLParser):
    """Collects the src of every candidate <img> in a page (excluding site-wide chrome/logo)."""

    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            src = dict(attrs).get("src")
            if src != "/static/header-logo.png":
                self.sources.append(src)

    @classmethod
    def find(cls, html: str) -> list:
        finder = cls()
        finder.feed(html)
        return finder.sources


def _padded_webp(data: bytes, total: int) -> bytes:
    """data with a trailing JUNK chunk so the file is exactly total bytes and still a valid RIFF/WebP."""
    extra = total - len(data)
    assert extra >= 8 and extra % 2 == 0, extra
    body = data[8:] + b"JUNK" + (extra - 8).to_bytes(4, "little") + b"\x00" * (extra - 8)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def _canonical_ballot_hash(cur) -> str:
    """Independent recomputation of the ballot hash from the stored rows (data-model.md)."""
    cur.execute("SELECT id, title, display_order FROM position ORDER BY display_order, id;")
    ballot = []
    for pos_id, title, pos_order in cur.fetchall():
        cur.execute(
            "SELECT id, label, display_order, image_path, image_sha256 FROM choice "
            "WHERE position_id = %s ORDER BY display_order, id;",
            (pos_id,),
        )
        choices = [
            {
                "display_order": order,
                "id": str(choice_id),
                "image_path": image_path,
                "image_sha256": image_sha256,
                "is_abstain": False,
                "label": label,
            }
            for choice_id, label, order, image_path, image_sha256 in cur.fetchall()
        ]
        ballot.append({"choices": choices, "display_order": pos_order, "id": str(pos_id), "title": title})
    canonical = json.dumps(ballot, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def probe_20_csp_and_cache_headers(runner: ProbeRunner) -> str:
    """Probe 20: CSP and cache headers on voter pages."""
    cfg = Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=runner.voter_url,
        database_url_admin=runner.admin_url,
        election_timezone="Africa/Lagos",
        max_pool_conn=2,
        min_pool_conn=1,
    )
    app = create_app(cfg)
    client = app.test_client()

    # Check /health (or any non-static route)
    resp = client.get("/health")
    assert resp.status_code == 200

    csp = resp.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp, "Missing default-src 'self' in CSP"
    assert "script-src 'self'" in csp, "Missing script-src 'self' in CSP"
    assert "object-src 'none'" in csp, "Missing object-src 'none' in CSP"

    cache = resp.headers.get("Cache-Control", "")
    assert "no-store" in cache, f"Missing no-store in Cache-Control: {cache}"

    xfo = resp.headers.get("X-Frame-Options", "")
    assert xfo == "DENY", f"X-Frame-Options is {xfo}, expected DENY"

    # T217: every fetch directive allows only 'self' or 'none'; pictures come only from the same origin.
    directives = _parse_csp(csp)
    assert directives.get("img-src") == ["'self'"], f"img-src is {directives.get('img-src')}, expected only 'self'"
    for name, sources in directives.items():
        if name in ("form-action", "frame-ancestors", "base-uri"):
            continue
        assert sources and all(src in ("'self'", "'none'") for src in sources), (
            f"CSP directive {name} allows a non-same-origin source: {sources}"
        )
    for forbidden in ("data:", "blob:", "http:", "https:", "*", "'unsafe-inline'", "'unsafe-eval'"):
        assert forbidden not in csp, f"CSP contains {forbidden}"

    # HTML responses are no-store, including the voter login page.
    login = client.get("/")
    assert login.status_code == 200
    assert "no-store" in login.headers.get("Cache-Control", ""), "voter login page is not no-store"
    assert not _HTMLImgFinder.find(login.get_data(as_text=True)), "login page references a picture"

    # A candidate WebP is served from the same origin under its digest filename, byte for byte.
    work = tempfile.mkdtemp(prefix="probe20_")
    try:
        static = Path(work) / "static"
        (static / "candidates").mkdir(parents=True)
        digest = hashlib.sha256(_PROBE_WEBP_A).hexdigest()
        (static / "candidates" / f"{digest}.webp").write_bytes(_PROBE_WEBP_A)
        app.static_folder = str(static)
        image = client.get(f"/static/candidates/{digest}.webp")
        assert image.status_code == 200, f"candidate picture status {image.status_code}"
        assert image.headers.get("Content-Type", "").startswith("image/webp"), image.headers.get("Content-Type")
        assert image.data == _PROBE_WEBP_A, "served bytes differ from the preloaded file"
        assert hashlib.sha256(image.data).hexdigest() == digest, "served bytes do not match the digest filename"
        assert image.headers.get("X-Content-Type-Options") == "nosniff"
        assert image.headers.get("Content-Security-Policy") == csp
        # Any other origin form is not a same-origin static path.
        assert client.get(f"//cdn.example.com/{digest}.webp").status_code == 404
        assert client.get(f"/static/candidates/../{digest}.webp").status_code in (308, 404)
        assert client.get("/static/candidates/" + "0" * 64 + ".webp").status_code == 404
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return (
        "Strict CSP (self only, img-src 'self'), Cache-Control: no-store on HTML, and a digest-named "
        "candidate WebP served same-origin with matching bytes"
    )


def probe_21_roles_cannot_disable_guards(runner: ProbeRunner) -> str:
    """Probe 21: voter_app and admin_app cannot DELETE/TRUNCATE or disable triggers/guards; reporting is
    proven unable to from the catalog (NOLOGIN, owns nothing, no table privilege, not a schema_owner member)."""
    roles = [
        ("voter_app", runner.voter_url),
        ("admin_app", runner.admin_url),
    ]

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert_reporting_dormant(cur, VOTING_TABLES)

    for role_name, url in roles:
        with psycopg.connect(url, autocommit=False) as conn:
            with conn.cursor() as cur:
                # 1. Attempt ALTER TABLE DISABLE TRIGGER
                for table in ["selection", "voter", "position", "choice", "admin_action", "security_event"]:
                    try:
                        cur.execute(f"ALTER TABLE {table} DISABLE TRIGGER ALL;")
                        raise AssertionError(f"Role {role_name} was able to disable triggers on {table}")
                    except psycopg.errors.InsufficientPrivilege:
                        conn.rollback()

                    # 2. Attempt DROP TRIGGER (target actual trigger existing on table)
                    trigger_map = {
                        "selection": "trg_selection_no_update_delete",
                        "voter": "trg_voter_has_voted",
                        "position": "trg_position_freeze",
                        "choice": "trg_choice_freeze",
                        "admin_action": "trg_admin_action_no_update_delete",
                        "security_event": "trg_security_event_no_update_delete",
                    }
                    trg_name = trigger_map[table]
                    try:
                        cur.execute(f"DROP TRIGGER {trg_name} ON {table};")
                        raise AssertionError(f"Role {role_name} was able to drop trigger {trg_name} on {table}")
                    except psycopg.errors.InsufficientPrivilege:
                        conn.rollback()

    return (
        "voter_app and admin_app denied ALTER TABLE, DROP TRIGGER and disabling triggers on voting tables; "
        "reporting is NOLOGIN, owns nothing and has no table privilege (catalog)"
    )


_P15_SOURCE = "voting_probe_backup_src"
_P15_RESTORED = "voting_probe_backup_restored"
_P15_EXPIRED = "voting_probe_backup_expired"
_P15_PASSPHRASE = "probe-15-passphrase-" + "x" * 12


def normalize_tally(payload):
    """Counts only, order independent: {(position title, candidate label): votes}."""
    out = {}
    for position in payload["positions"]:
        for choice in position["choices"]:
            key = (position["title"], choice["label"])
            assert key not in out, f"duplicate tally key {key}"
            out[key] = choice["votes"]
    return out


def compare_restored_state(source: dict, restored: dict) -> None:
    """Raise AssertionError on any difference between two observations of a database.

    Each observation is {"tally": normalized counts, "certified": {"tally": hash, "reconciliation": hash},
    "snapshot_tally": normalized counts from the certified payload}."""
    assert source["tally"] == restored["tally"], "restored admin tally counts differ from the source"
    assert source["snapshot_tally"] == restored["snapshot_tally"], "restored certified tally differs"
    assert restored["tally"] == restored["snapshot_tally"], "restored get_tally differs from its certified snapshot"
    assert source["certified"] == restored["certified"], "restored certified hashes differ from the source"


def verify_picture_digests(rows, static_root: Path) -> int:
    """Hash the exact bytes of every candidate picture against its stored digest; return how many."""
    checked = 0
    for image_path, digest in rows:
        data = (static_root / image_path).read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        assert actual == digest, f"picture {image_path}: exact-byte digest {actual} differs from stored {digest}"
        checked += 1
    return checked


def probe_15_backup_restore(runner: ProbeRunner) -> str:
    """Probe 15 (T230): encrypted backup, restore into an approved scratch database, identical
    normalized admin tally and certified hashes, absolute dispute-window expiry, picture digests.

    Needs a pg_dump whose major version equals the server's. Without one the probe FAILS, unless
    PROBE_ALLOW_PG_DUMP_MISMATCH=1 (set only by the cloud environment script): the dump->restore
    step is then replaced by CREATE DATABASE ... TEMPLATE and the result says NOT VERIFIED."""
    import stat
    import subprocess

    from app.db import close_db_pools

    host = os.environ.get("PROBE_PGHOST", "/tmp")
    port = os.environ.get("PROBE_PGPORT", "5432")
    superuser = os.environ.get("PROBE_SUPERUSER", "postgres")
    repo = Path(__file__).resolve().parent.parent
    pg_dump = os.environ.get("PROBE_PG_DUMP", "pg_dump")
    for name in (_P15_SOURCE, _P15_RESTORED, _P15_EXPIRED):
        assert name not in ("voting", "voting_dev", "voting_probe")

    def url(role, database):
        return f"postgresql://{role}@localhost:{port}/{database}?host={host}"

    def run(role, database, sql, params=None):
        with psycopg.connect(url(role, database), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall() if cur.description else None

    def super_exec(sql):
        with psycopg.connect(url(superuser, "postgres"), autocommit=True) as conn:
            conn.execute(sql)

    def drop_all():
        for name in (_P15_SOURCE, _P15_RESTORED, _P15_EXPIRED):
            super_exec(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")

    def observe(database):
        admin = os.urandom(32)
        run("admin_app", database, "SELECT admin_start_session(%s);", (admin,))
        tally = run("admin_app", database, "SELECT get_tally();")[0][0]
        assert tally["status"] == "ok", tally
        rows = run("schema_owner", database,
                   "SELECT payload, payload_hash FROM tally_snapshot;")
        recon = run("schema_owner", database, "SELECT payload_hash FROM reconciliation_snapshot;")
        assert len(rows) == 1 and len(recon) == 1
        return {"tally": normalize_tally(tally), "snapshot_tally": normalize_tally(rows[0][0]),
                "certified": {"tally": rows[0][1], "reconciliation": recon[0][0]}}

    def server_major():
        return int(run("schema_owner", "voting_probe", "SHOW server_version_num;")[0][0]) // 10000

    def client_major():
        out = subprocess.run([pg_dump, "--version"], capture_output=True, text=True).stdout
        match = re.search(r"PostgreSQL\)\s+(\d+)", out)
        return int(match.group(1)) if match else -1

    real_dump = client_major() == server_major()
    if not real_dump:
        assert os.environ.get("PROBE_ALLOW_PG_DUMP_MISMATCH") == "1", (
            f"pg_dump major {client_major()} does not match server major {server_major()}: install the matching "
            "client; the restore cannot be proved without it"
        )

    # Self-tests of the comparators (a verifier that cannot fail proves nothing).
    sample = {"tally": {("Chair", "A"): 1}, "snapshot_tally": {("Chair", "A"): 1}, "certified": {"tally": "a", "reconciliation": "b"}}
    compare_restored_state(sample, dict(sample))
    for broken in ({**sample, "tally": {("Chair", "A"): 2}}, {**sample, "certified": {"tally": "a", "reconciliation": "c"}},
                   {**sample, "snapshot_tally": {("Chair", "A"): 9}}):
        try:
            compare_restored_state(sample, broken)
        except AssertionError:
            pass
        else:
            raise AssertionError("compare_restored_state failed to detect a seeded difference")

    close_db_pools()
    work = tempfile.mkdtemp(prefix="probe15_")
    try:
        work_path = Path(work)
        static = work_path / "static"
        restored_static = work_path / "restored_static"
        (static / "candidates").mkdir(parents=True)
        digests = {}
        for data in (_PROBE_WEBP_A, _PROBE_WEBP_B):
            digest = hashlib.sha256(data).hexdigest()
            (static / "candidates" / f"{digest}.webp").write_bytes(data)
            digests[digest] = f"candidates/{digest}.webp"

        drop_all()
        super_exec(f"CREATE DATABASE {_P15_SOURCE} TEMPLATE voting_probe")
        with psycopg.connect(url("schema_owner", _P15_SOURCE), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session, choice, position, voter;
                    DELETE FROM election;
                """)
                with open(repo / "db/seed/test_election.sql") as f:
                    cur.execute(f.read())
                cur.execute("UPDATE election SET dispute_window_days = 3, results_audience = 'voters';")
                for digest, path in digests.items():
                    cur.execute("""
                        UPDATE choice SET image_path = %s, image_sha256 = %s
                        WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                                    WHERE c.image_path IS NULL ORDER BY p.display_order, c.display_order LIMIT 1);
                    """, (path, digest))
                force_open_election(cur)
                for offset in (0, 1):
                    cur.execute("""
                        INSERT INTO selection (election_id, position_id, choice_id)
                        SELECT p.election_id, p.id,
                               (SELECT c.id FROM choice c WHERE c.position_id = p.id
                                ORDER BY c.display_order OFFSET %s LIMIT 1)
                        FROM position p;
                    """, (offset,))
                cur.execute("UPDATE voter SET has_voted = true WHERE matric_number IN ('RUN/2026/0002', 'RUN/2026/0005');")
                cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
        admin = os.urandom(32)
        run("admin_app", _P15_SOURCE, "SELECT admin_start_session(%s);", (admin,))
        run("admin_app", _P15_SOURCE, "SELECT admin_step_up(%s);", (admin,))
        assert run("admin_app", _P15_SOURCE, "SELECT certify_results(%s);", (admin,))[0][0]["status"] == "ok"
        source_state = observe(_P15_SOURCE)
        assert source_state["tally"], "source tally is empty: the comparison would prove nothing"

        # --- backup through the real script ---
        backups = work_path / "backups"
        (work_path / "backup.env").write_text(f"BACKUP_PASSPHRASE='{_P15_PASSPHRASE}'\n")
        (work_path / "migrate.env").write_text(f"MIGRATE_DATABASE_URL={url('schema_owner', _P15_SOURCE)}\n")
        shim = work_path / "fake_pg_dump"
        shim.write_text("#!/usr/bin/env bash\nprintf '%s' '-- stand-in dump'\n")
        shim.chmod(0o700)
        env = {"PATH": os.environ["PATH"], "HOME": str(work_path),
               "BACKUP_ENV_FILE": str(work_path / "backup.env"), "BACKUP_DB_ENV_FILE": str(work_path / "migrate.env"),
               "BACKUP_DIR": str(backups), "PG_DUMP": pg_dump if real_dump else str(shim)}
        if real_dump:
            env.update({"PGHOST": host, "PGPORT": port})
        done = subprocess.run(["bash", str(repo / "scripts/backup.sh")], env=env, capture_output=True, text=True)
        assert done.returncode == 0, f"backup.sh failed: {done.stderr}"
        dumps = sorted(backups.glob("*.sql.gpg"))
        assert len(dumps) == 1 and stat.S_IMODE(dumps[0].stat().st_mode) == 0o600
        assert _P15_PASSPHRASE not in done.stderr + done.stdout
        gpg_env = {"PATH": os.environ["PATH"], "GNUPGHOME": str(work_path)}
        plain = subprocess.run(["gpg", "--batch", "--quiet", "--pinentry-mode", "loopback", "--passphrase", _P15_PASSPHRASE,
                                "--decrypt", str(dumps[0])], capture_output=True, env=gpg_env)
        assert plain.returncode == 0, "backup did not decrypt with the passphrase"
        assert b"RUN/2026" not in dumps[0].read_bytes(), "plaintext matric visible in the encrypted file"

        # --- restore ---
        if real_dump:
            super_exec(f"CREATE DATABASE {_P15_RESTORED} TEMPLATE template0 OWNER schema_owner")
            restore = subprocess.run(
                ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", host, "-p", port, "-U", superuser, "-d", _P15_RESTORED],
                input=plain.stdout, capture_output=True, env={"PATH": os.environ["PATH"]})
            assert restore.returncode == 0, "restore of the decrypted dump failed"
            restore_mode = "pg_dump -> gpg -> psql restore"
        else:
            super_exec(f"CREATE DATABASE {_P15_RESTORED} TEMPLATE {_P15_SOURCE}")
            restore_mode = "NOT VERIFIED dump/restore (pg_dump major differs from server); TEMPLATE copy stands in"

        restored_state = observe(_P15_RESTORED)
        compare_restored_state(source_state, restored_state)

        # --- candidate pictures: restore the static files and hash every exact byte ---
        shutil.copytree(static, restored_static)
        image_rows = run("schema_owner", _P15_RESTORED,
                         "SELECT image_path, image_sha256 FROM choice WHERE image_path IS NOT NULL ORDER BY image_path;")
        assert len(image_rows) == len(digests) == 2
        assert verify_picture_digests(image_rows, restored_static) == 2
        tampered = restored_static / image_rows[0][0]
        tampered.write_bytes(tampered.read_bytes() + b"\x00")
        try:
            verify_picture_digests(image_rows, restored_static)
        except AssertionError:
            pass
        else:
            raise AssertionError("picture digest check failed to detect a changed byte")

        # --- absolute expiry: past closed_at + dispute_window_days a new dump is refused and the
        # retention script deletes the earlier dump regardless of its own age ---
        super_exec(f"CREATE DATABASE {_P15_EXPIRED} TEMPLATE voting_probe")
        with psycopg.connect(url("schema_owner", _P15_EXPIRED), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session, choice, position, voter;
                    DELETE FROM election;
                """)
                with open(repo / "db/seed/test_election.sql") as f:
                    cur.execute(f.read())
                cur.execute("UPDATE election SET dispute_window_days = 3;")
                force_open_election(cur)
                cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp() - interval '3 days 1 minute';")
        (work_path / "migrate.env").write_text(f"MIGRATE_DATABASE_URL={url('schema_owner', _P15_EXPIRED)}\n")
        refused = subprocess.run(["bash", str(repo / "scripts/backup.sh")], env=env, capture_output=True, text=True)
        assert refused.returncode == 0 and "no new dump is written" in refused.stderr, refused.stderr
        assert sorted(backups.glob("*.sql.gpg")) == dumps, "a dump was written past the absolute expiry"
        retention_env = dict(env, RETENTION_ENV_FILE=str(work_path / "migrate.env"),
                             RETENTION_GO_AHEAD_FILE=str(work_path / "no-go-ahead"))
        swept = subprocess.run(["bash", str(repo / "scripts/retention.sh")], env=retention_env, capture_output=True, text=True)
        assert swept.returncode == 0, swept.stderr
        assert list(backups.glob("*")) == [], "an expired dump survived the retention script"
        assert run("schema_owner", _P15_EXPIRED, "SELECT count(*) FROM voter;")[0][0] > 0, "purge ran without a go-ahead"
    finally:
        close_db_pools()
        drop_all()
        shutil.rmtree(work, ignore_errors=True)

    return (f"Encrypted dump decrypts only with the passphrase; restore mode: {restore_mode}; restored admin tally "
            f"({len(source_state['tally'])} counts) and both certified hashes equal the source; 2 pictures hash to their digests "
            "(tamper detected); dump refused and swept at closed_at + dispute_window_days")


def reset_probe_election(runner: ProbeRunner):
    """Reset voting_probe database using test seed data."""
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, admin_session, choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())


def start_probe_admin(runner: ProbeRunner, step_up: bool = True) -> bytes:
    """Start an admin session on the probe database and optionally step up."""
    token = os.urandom(32)
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_start_session(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            if step_up:
                cur.execute("SELECT admin_step_up(%s);", (token,))
                assert cur.fetchone()[0] == "ok"
    return token


def probe_2_invalid_ballot(runner: ProbeRunner) -> str:
    """Probe 2: Invalid ballot returns invalid_ballot, has_voted unchanged, retry succeeds."""
    import json
    from app.security import generate_session_token

    reset_probe_election(runner)

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    raw_tok, tok_hash = generate_session_token()

    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
            login_res = cur.fetchone()[0]
            assert login_res["status"] == "ok"

            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot_res = cur.fetchone()[0]
            positions = ballot_res["positions"]

            # Scenario A: Missing position (only 2 out of 3 positions provided)
            partial_ballot = [
                {"position_id": positions[0]["id"], "choice_id": positions[0]["choices"][0]["id"]},
                {"position_id": positions[1]["id"], "choice_id": positions[1]["choices"][0]["id"]},
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(partial_ballot)))
            assert cur.fetchone()[0] == "invalid_ballot"

            # Scenario B: Foreign choice (choice from position 1 placed under position 2)
            foreign_ballot = [
                {"position_id": positions[0]["id"], "choice_id": positions[0]["choices"][0]["id"]},
                {"position_id": positions[1]["id"], "choice_id": positions[0]["choices"][0]["id"]},
                {"position_id": positions[2]["id"], "choice_id": positions[2]["choices"][0]["id"]},
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(foreign_ballot)))
            assert cur.fetchone()[0] == "invalid_ballot"

            # Scenario C: Duplicate position entry
            dup_ballot = [
                {"position_id": positions[0]["id"], "choice_id": positions[0]["choices"][0]["id"]},
                {"position_id": positions[0]["id"], "choice_id": positions[0]["choices"][1]["id"]},
                {"position_id": positions[1]["id"], "choice_id": positions[1]["choices"][0]["id"]},
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(dup_ballot)))
            assert cur.fetchone()[0] == "invalid_ballot"

            # Scenario D: Malformed UUID with full ballot length
            malformed_ballot = [
                {"position_id": positions[0]["id"], "choice_id": positions[0]["choices"][0]["id"]},
                {"position_id": positions[1]["id"], "choice_id": "not-a-valid-uuid"},
                {"position_id": positions[2]["id"], "choice_id": positions[2]["choices"][0]["id"]},
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(malformed_ballot)))
            assert cur.fetchone()[0] == "invalid_ballot"

    # Verify voter.has_voted remains false and no selection rows written
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] is False
            cur.execute("SELECT count(*) FROM selection;")
            assert cur.fetchone()[0] == 0

    # Valid retry succeeds
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            valid_ballot = [
                {"position_id": pos["id"], "choice_id": pos["choices"][0]["id"]}
                for pos in positions
            ]
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(valid_ballot)))
            assert cur.fetchone()[0] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] is True
            cur.execute("SELECT count(*) FROM selection;")
            assert cur.fetchone()[0] == len(positions)

    return "invalid_ballot returned for missing/foreign/duplicate/malformed; flag unchanged; retry succeeded"


# --- T242 shared helpers for the login/vote race probes (Probes 3 and 30) -------------------
# Every connection below is a real voter_app connection with its own session token hash. The
# owner connection only reads, or holds a row lock on `voter`; it never writes voter_session.

def _race_voters(runner: ProbeRunner, count: int):
    """Return `count` (voter_id, matric) rows in a stable order."""
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, matric_number FROM voter ORDER BY matric_number LIMIT %s;", (count,))
            rows = cur.fetchall()
    if len(rows) < count:
        raise AssertionError(f"Not enough voters for the race: need {count}, have {len(rows)}")
    return rows


def _race_first_login(runner: ProbeRunner, matric: str):
    """Real first login on its own voter_app connection; returns (token_hash, ballot_json)."""
    import json
    from app.security import generate_session_token

    _, token_hash = generate_session_token()
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, token_hash))
            login = cur.fetchone()[0]
            assert login.get("status") == "ok", f"First login failed: {login}"
            cur.execute("SELECT voter_ballot(%s);", (token_hash,))
            positions = cur.fetchone()[0]["positions"]
    ballot = [
        {"position_id": pos["id"], "choice_id": pos["choices"][0]["id"]}
        for pos in positions
    ]
    return token_hash, json.dumps(ballot)


def _race_vote(runner: ProbeRunner, token_hash, ballot_json: str) -> str:
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (token_hash, ballot_json))
            return cur.fetchone()[0]


def _race_second_login(runner: ProbeRunner, matric: str, token_hash) -> str:
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, token_hash))
            return cur.fetchone()[0].get("status")


def _race_natural(runner: ProbeRunner, matric: str, first_hash, ballot_json: str, second_hash) -> dict:
    """Release a first-token vote and a real second login for the same voter at a barrier."""
    import threading

    barrier = threading.Barrier(2)
    outcome = {}

    def do_login():
        try:
            with psycopg.connect(runner.voter_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    barrier.wait()
                    cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, second_hash))
                    outcome["login"] = cur.fetchone()[0].get("status")
        except Exception as exc:
            outcome["login_exception"] = type(exc).__name__

    def do_vote():
        try:
            with psycopg.connect(runner.voter_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    barrier.wait()
                    cur.execute("SELECT cast_vote(%s, %s::jsonb);", (first_hash, ballot_json))
                    outcome["vote"] = cur.fetchone()[0]
        except Exception as exc:
            outcome["vote_exception"] = type(exc).__name__

    threads = [threading.Thread(target=do_login), threading.Thread(target=do_vote)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "Login/vote race did not finish (possible deadlock)"
    return outcome


def _race_settle(runner: ProbeRunner, outcome: dict, matric: str, first_hash, ballot_json: str, second_hash) -> str:
    """Accept only the two correlated outcomes and complete the surviving-token path.

    Returns "vote-first" or "login-first".
    """
    assert "login_exception" not in outcome and "vote_exception" not in outcome, f"Race raised: {outcome}"
    pair = (outcome.get("vote"), outcome.get("login"))
    if pair == ("ok", "already_voted"):
        return "vote-first"
    if pair == ("invalid_session", "ok"):
        # The voided first token must stay dead, and the surviving second token must vote.
        assert _race_vote(runner, first_hash, ballot_json) == "invalid_session", "Voided first token still accepted"
        assert _race_vote(runner, second_hash, ballot_json) == "ok", "Surviving second token could not vote"
        return "login-first"
    raise AssertionError(f"Uncorrelated login/vote outcome (vote, login) = {pair}: {outcome}")


def _race_assert_rows(runner: ProbeRunner, expected_voted: int, voted_matrics=()):
    """has_voted is set exactly for the expected voters and every position has one row per vote."""
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter WHERE has_voted;")
            assert cur.fetchone()[0] == expected_voted, "has_voted count differs from the expected voters"
            for matric in voted_matrics:
                cur.execute("SELECT has_voted FROM voter WHERE matric_number = %s;", (matric,))
                assert cur.fetchone()[0] is True, "has_voted not set for a voter that voted"
            cur.execute("SELECT count(*) FROM position;")
            positions = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM selection;")
            total = cur.fetchone()[0]
            assert total == expected_voted * positions, (
                f"Expected {expected_voted * positions} selection rows, found {total}"
            )
            cur.execute(
                """
                SELECT p.id, count(s.id)
                FROM position p LEFT JOIN selection s ON s.position_id = p.id
                GROUP BY p.id
                """
            )
            for _, per_position in cur.fetchall():
                assert per_position == expected_voted, (
                    f"A position has {per_position} rows, expected exactly {expected_voted}"
                )
            cur.execute(
                """
                SELECT count(*) FROM selection s
                LEFT JOIN choice c ON c.id = s.choice_id AND c.position_id = s.position_id
                WHERE c.id IS NULL
                """
            )
            assert cur.fetchone()[0] == 0, "A selection row does not match a choice of its own position"


def _race_wait_blocked(owner_conn, pid: int, holder_pid=None, timeout: float = 15.0):
    """Wait until backend `pid` is observed waiting on a lock (pg_locks, granted = false).

    Observed blocking, not elapsed time, is the ordering proof. When `holder_pid` is given it
    must appear in pg_blocking_pids(pid).
    """
    import threading
    import time

    deadline = time.monotonic() + timeout
    pause = threading.Event()
    while time.monotonic() < deadline:
        with owner_conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted;", (pid,))
            waiting = cur.fetchone()[0]
            cur.execute("SELECT pg_blocking_pids(%s);", (pid,))
            blockers = cur.fetchone()[0]
        if waiting and blockers:
            if holder_pid is not None:
                assert holder_pid in blockers, f"Backend {pid} is not blocked by the lock holder {holder_pid}: {blockers}"
            return blockers
        pause.wait(0.02)
    raise AssertionError(f"Backend {pid} was never observed waiting on a lock")


def _race_controlled(runner: ProbeRunner, voter_id, matric: str, login_first: bool) -> dict:
    """Deterministic interleaving around a held `voter` row lock.

    A lock connection holds the voter row. The two real calls are started one at a time and
    each is observed blocked in pg_locks before the next starts, so the lock queue order is the
    chosen order. Releasing the lock then lets the first waiter run first.
    """
    import threading
    from app.security import generate_session_token

    first_hash, ballot_json = _race_first_login(runner, matric)
    _, second_hash = generate_session_token()
    outcome = {}
    pids = {}
    started = {"login": threading.Event(), "vote": threading.Event()}

    def run(name):
        try:
            with psycopg.connect(runner.voter_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid();")
                    pids[name] = cur.fetchone()[0]
                    started[name].set()
                    if name == "login":
                        cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, second_hash))
                        outcome["login"] = cur.fetchone()[0].get("status")
                    else:
                        cur.execute("SELECT cast_vote(%s, %s::jsonb);", (first_hash, ballot_json))
                        outcome["vote"] = cur.fetchone()[0]
        except Exception as exc:
            outcome[name + "_exception"] = type(exc).__name__
            started[name].set()

    threads = {name: threading.Thread(target=run, args=(name,)) for name in ("login", "vote")}
    order = ("login", "vote") if login_first else ("vote", "login")

    with psycopg.connect(runner.owner_url) as lock_conn:
        with psycopg.connect(runner.owner_url, autocommit=True) as watch_conn:
            try:
                with lock_conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid();")
                    holder_pid = cur.fetchone()[0]
                    cur.execute("SELECT id FROM voter WHERE id = %s FOR NO KEY UPDATE;", (voter_id,))

                for position, name in enumerate(order):
                    threads[name].start()
                    assert started[name].wait(15), f"{name} thread did not connect"
                    assert name in pids, f"{name} thread failed before running: {outcome}"
                    blockers = _race_wait_blocked(
                        watch_conn, pids[name], holder_pid if position == 0 else None
                    )
                    assert name + "_result" not in outcome and name not in outcome, (
                        f"{name} finished while the voter row was locked: {outcome}"
                    )
                    assert holder_pid in blockers or pids[order[0]] in blockers, blockers
            finally:
                lock_conn.commit()
            for name in order:
                threads[name].join(timeout=30)
                assert not threads[name].is_alive(), f"{name} did not finish after the lock was released"

    result = _race_settle(runner, outcome, matric, first_hash, ballot_json, second_hash)
    expected = "login-first" if login_first else "vote-first"
    assert result == expected, f"Controlled order {expected} produced {result}: {outcome}"
    return outcome


def probe_3_concurrent_double_submit(runner: ProbeRunner) -> str:
    """Probe 3: a first-login vote races a real second login for the same voter; one vote only.

    Accepted correlated outcomes: first vote ok plus second login already_voted, or first vote
    invalid_session plus second login ok plus a successful vote through the surviving second token.
    Same-token duplicate submit stays as a supplemental case.
    """
    import threading
    from app.security import generate_session_token

    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    rounds = 8
    voters = _race_voters(runner, rounds + 3)
    tallies = {"vote-first": 0, "login-first": 0}
    matrics = []
    for _, matric in voters[:rounds]:
        first_hash, ballot_json = _race_first_login(runner, matric)
        _, second_hash = generate_session_token()
        outcome = _race_natural(runner, matric, first_hash, ballot_json, second_hash)
        tallies[_race_settle(runner, outcome, matric, first_hash, ballot_json, second_hash)] += 1
        matrics.append(matric)
        _race_assert_rows(runner, len(matrics), matrics)

    # The natural race can favour one side every time, so each accepted branch is also driven once
    # deterministically (observed lock waits) with the same correlated-outcome rules.
    for offset, login_first in ((1, True), (2, False)):
        controlled_id, controlled_matric = voters[rounds + offset]
        controlled = _race_controlled(runner, controlled_id, controlled_matric, login_first=login_first)
        expected = ("ok", "invalid_session") if login_first else ("already_voted", "ok")
        assert (controlled.get("login"), controlled.get("vote")) == expected, controlled
        tallies["login-first" if login_first else "vote-first"] += 1
        matrics.append(controlled_matric)
        _race_assert_rows(runner, len(matrics), matrics)

    # Supplemental: duplicate submit on the same token from two connections.
    _, dup_matric = voters[rounds]
    dup_hash, dup_ballot = _race_first_login(runner, dup_matric)
    results = []
    barrier = threading.Barrier(2)

    def submit_vote():
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                cur.execute("SELECT cast_vote(%s, %s::jsonb);", (dup_hash, dup_ballot))
                results.append(cur.fetchone()[0])

    threads = [threading.Thread(target=submit_vote), threading.Thread(target=submit_vote)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "Same-token duplicate submit did not finish"
    assert sorted(results) == ["already_voted", "ok"], f"Same-token duplicate: expected one ok and one already_voted, got {results}"
    matrics.append(dup_matric)
    _race_assert_rows(runner, len(matrics), matrics)

    return (
        f"{rounds} natural plus 2 lock-controlled login-versus-vote races: {tallies['vote-first']} vote-first (ok/already_voted), "
        f"{tallies['login-first']} login-first (invalid_session/ok, surviving token voted ok); "
        "same-token duplicate gave one ok and one already_voted; one selection per position per voter, no extra rows"
    )


def probe_5_tally_gating(runner: ProbeRunner) -> str:
    """Probe 5: admin live tally is open-only/read-only; get_tally remains closed-only."""
    reset_probe_election(runner)
    admin_token = start_probe_admin(runner, step_up=False)

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute(
                """
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT p.election_id,
                       p.id,
                       (
                           SELECT c.id
                           FROM choice c
                           WHERE c.position_id = p.id
                           ORDER BY c.display_order, c.id
                           LIMIT 1
                       )
                FROM position p
                ORDER BY p.display_order, p.id;
                """
            )
            cur.execute(
                """
                SELECT (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM tally_snapshot),
                       (SELECT count(*) FROM reconciliation_snapshot);
                """
            )
            before_counts = cur.fetchone()

    # A valid admin gets only per-position candidate counts, without assigning an XID.
    with psycopg.connect(runner.admin_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (admin_token,))
            live = cur.fetchone()[0]
            assert set(live) == {"status", "positions"}
            assert live["status"] == "ok"
            assert live["positions"]
            assert sum(
                choice["votes"]
                for position in live["positions"]
                for choice in position["choices"]
            ) == len(live["positions"])
            # T225: the active live tally is candidate-only; the key itself is gone.
            assert all(
                "is_abstain" not in choice
                for position in live["positions"]
                for choice in position["choices"]
            )
            cur.execute("SELECT pg_current_xact_id_if_assigned();")
            assert cur.fetchone()[0] is None
        conn.rollback()

    # No non-admin application role can execute the live tally function.
    denied_roles = [
        ("voter_app", runner.voter_url),
        ("close_role", runner.close_url),
    ]
    for role_name, url in denied_roles:
        assert url is not None, f"Missing URL for {role_name}"
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute("SELECT admin_live_tally(%s);", (admin_token,))
                except psycopg.errors.InsufficientPrivilege:
                    pass
                else:
                    raise AssertionError(f"{role_name} executed admin_live_tally")

    # T218: admin_app is the only application role holding get_tally; it is still refused
    # before close, and voter_app and reporting hold no privilege to call it at all.
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "not_closed"
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for role_name in ("voter_app", "reporting", "close_role"):
                cur.execute(
                    "SELECT has_function_privilege(%s, 'get_tally()', 'EXECUTE');",
                    (role_name,),
                )
                assert cur.fetchone()[0] is False, f"{role_name} can execute get_tally"

    # A prior write refuses both tally functions before either reads election data.
    with psycopg.connect(runner.owner_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE tally_write_guard (id integer);")
            cur.execute("INSERT INTO tally_write_guard VALUES (1);")
            cur.execute("SELECT admin_live_tally(%s);", (admin_token,))
            assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
        conn.rollback()

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM tally_snapshot),
                       (SELECT count(*) FROM reconciliation_snapshot);
                """
            )
            assert cur.fetchone() == before_counts
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")

    # After committed close, get_tally succeeds and the live function stops.
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_live_tally(%s);", (admin_token,))
            assert cur.fetchone()[0]["status"] == "not_open"
            cur.execute("SELECT get_tally();")
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM tally_snapshot),
                       (SELECT count(*) FROM reconciliation_snapshot);
                """
            )
            assert cur.fetchone() == before_counts

    return "Valid admin received open count-only totals; non-admin roles denied; no audit/snapshot write; get_tally closed-only; both guards refused after a write"


def probe_11_matric_only_login(runner: ProbeRunner) -> str:
    """Probe 11: matric-only login, reload, relogin and first-session invalidation."""
    import json
    from app.security import generate_session_token

    reset_probe_election(runner)

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
            cur.execute("SELECT pronargs, proargnames FROM pg_proc WHERE proname = 'voter_login';")
            signatures = cur.fetchall()
            assert len(signatures) == 1, signatures
            assert signatures[0][0] == 3, signatures
            assert "password" not in " ".join(signatures[0][1]).lower(), signatures

    _, first_hash = generate_session_token()
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, first_hash))
            assert cur.fetchone()[0]["status"] == "ok"

            cur.execute("SELECT voter_ballot(%s);", (first_hash,))
            first_ballot = cur.fetchone()[0]
            assert first_ballot["status"] == "ok"
            cur.execute("SELECT voter_ballot(%s);", (first_hash,))
            reloaded_ballot = cur.fetchone()[0]
            assert json.dumps(first_ballot, sort_keys=True) == json.dumps(reloaded_ballot, sort_keys=True)

    _, second_hash = generate_session_token()
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, %s, %s);", (matric, b"unused-code-argument-32-bytes!!!", second_hash))
            assert cur.fetchone()[0]["status"] == "ok"

            cur.execute("SELECT voter_ballot(%s);", (first_hash,))
            assert cur.fetchone()[0]["status"] == "invalid_session"

            cur.execute("SELECT voter_ballot(%s);", (second_hash,))
            assert cur.fetchone()[0]["status"] == "ok"

    # T237: a canonically equivalent spelling of the eligible matric logs in through the same
    # internal_normalize_matric() path roster import uses; a non-equivalent one does not.
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in matric)
    equivalent = [
        matric.lower(),
        "\u00a0" + matric + "\u00a0",
        "\u3000" + fullwidth.lower() + "\u3000",
    ]
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for variant in equivalent:
                cur.execute("SELECT internal_normalize_matric(%s);", (variant,))
                assert cur.fetchone()[0] == matric, f"{variant!r} is not canonically equivalent"
    canonical_hashes = []
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for variant in equivalent:
                _, variant_hash = generate_session_token()
                cur.execute("SELECT voter_login(%s, NULL, %s);", (variant, variant_hash))
                result = cur.fetchone()[0]
                assert result["status"] == "ok", f"Canonically equivalent matric {variant!r} was refused: {result}"
                cur.execute("SELECT voter_ballot(%s);", (variant_hash,))
                assert cur.fetchone()[0]["status"] == "ok"
                canonical_hashes.append(variant_hash)
            # Each equivalent login voided the one before it, exactly as a repeat login does.
            for earlier in [second_hash] + canonical_hashes[:-1]:
                cur.execute("SELECT voter_ballot(%s);", (earlier,))
                assert cur.fetchone()[0]["status"] == "invalid_session"
            _, bad_hash = generate_session_token()
            for bad in (matric + "X", "\u00a0", ""):
                cur.execute("SELECT voter_login(%s, NULL, %s);", (bad, bad_hash))
                assert cur.fetchone()[0] == {"status": "invalid_credentials"}, bad

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter_session WHERE state = 'active';")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM voting_code;")
            assert cur.fetchone()[0] == 0

    return (
        "Login without a code, reload, relogin; first session voided and no code or password accepted; "
        "canonically equivalent matric spellings (case, no-break and ideographic spaces, full-width) log in "
        "and non-equivalent ones return invalid_credentials"
    )


def probe_30_cast_vote_login_race(runner: ProbeRunner) -> str:
    """Probe 30: a second matric login voiding the first session must not race a first-session vote.

    Repeated natural races plus two deterministic, lock-controlled interleavings in which the real
    second login performs the void. Ordering is proved by observed lock waits in pg_locks, never by
    elapsed time, and the probe never writes voter_session directly.
    """
    from app.security import generate_session_token

    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    natural_rounds = 20
    voters = _race_voters(runner, natural_rounds + 2)
    outcomes = []
    matrics = []
    for _, matric in voters[:natural_rounds]:
        first_hash, ballot_json = _race_first_login(runner, matric)
        _, second_hash = generate_session_token()
        outcome = _race_natural(runner, matric, first_hash, ballot_json, second_hash)
        assert outcome.get("login_exception") != "DeadlockDetected" and outcome.get("vote_exception") != "DeadlockDetected", (
            f"Natural login/cast race deadlocked: {outcome}"
        )
        assert not (outcome.get("login") == "ok" and outcome.get("vote") == "ok"), (
            f"Natural login/cast race accepted a vote from a voided session: {outcome}"
        )
        outcomes.append(_race_settle(runner, outcome, matric, first_hash, ballot_json, second_hash))
        matrics.append(matric)
        _race_assert_rows(runner, len(matrics), matrics)

    # Deterministic: the real second login takes the voter row first, voids the first session,
    # and the queued first-token vote must then return invalid_session.
    login_voter, login_matric = voters[natural_rounds]
    outcome = _race_controlled(runner, login_voter, login_matric, login_first=True)
    assert (outcome.get("login"), outcome.get("vote")) == ("ok", "invalid_session"), outcome
    matrics.append(login_matric)
    _race_assert_rows(runner, len(matrics), matrics)

    # Deterministic opposite order: the vote takes the voter row first, so the login sees already_voted.
    vote_voter, vote_matric = voters[natural_rounds + 1]
    outcome = _race_controlled(runner, vote_voter, vote_matric, login_first=False)
    assert (outcome.get("vote"), outcome.get("login")) == ("ok", "already_voted"), outcome
    matrics.append(vote_matric)
    _race_assert_rows(runner, len(matrics), matrics)

    return (
        f"No deadlock or stale-session acceptance in {natural_rounds} natural matric login/cast races "
        f"({outcomes.count('login-first')} login-first, {outcomes.count('vote-first')} vote-first); "
        "lock-controlled interleavings: login-first gave invalid_session then a surviving-token ok, "
        "vote-first gave ok then already_voted; one selection per position per voter"
    )


def probe_33_candidate_only_ballot(runner: ProbeRunner) -> str:
    """Probe 33: candidate-only definition and submission reject every legacy true value."""
    import json
    from app.security import generate_session_token

    reset_probe_election(runner)

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT count(*) FILTER (
                           WHERE lower(btrim(label)) IN ('abstain', 'against')
                       ),
                       count(*) FILTER (WHERE is_abstain = true),
                       count(*) FILTER (WHERE is_abstain = false)
                FROM choice;
            """)
            named_legacy, true_count, candidate_count = cur.fetchone()
            assert named_legacy == 0, "Seed contains an Against or Abstain row"
            assert true_count == 0, "Seed contains a true is_abstain value"
            assert candidate_count > 0, "Seed has no candidate choices"

            cur.execute("""
                SELECT convalidated
                FROM pg_constraint
                WHERE conrelid = 'choice'::regclass
                  AND conname = 'choice_is_abstain_false';
            """)
            assert cur.fetchone() == (True,), (
                "False-only choice constraint is missing or not validated"
            )

            cur.execute("SELECT id FROM position ORDER BY display_order, id LIMIT 1;")
            position_id = cur.fetchone()[0]
            try:
                cur.execute("""
                    INSERT INTO choice (position_id, label, is_abstain, display_order)
                    VALUES (%s, 'Rejected legacy value', true, 99);
                """, (position_id,))
            except psycopg.errors.CheckViolation:
                pass
            else:
                raise AssertionError("Direct true is_abstain insertion succeeded")

            cur.execute("SELECT count(*) FROM choice WHERE is_abstain = true;")
            assert cur.fetchone()[0] == 0, "Rejected direct insertion wrote a true choice"

    admin_token = start_probe_admin(runner, step_up=True)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT (SELECT count(*) FROM position),
                       (SELECT count(*) FROM choice),
                       internal_ballot_hash((SELECT id FROM election LIMIT 1)),
                       (SELECT count(*) FROM admin_action WHERE action = 'update_ballot');
            """)
            (before_position_count, before_choice_count,
             before_hash, before_actions) = cur.fetchone()

    legacy_admin_ballot = [{
        "title": "Chair",
        "display_order": 1,
        "choices": [
            {"label": "Candidate A", "display_order": 1},
            {"label": "Legacy true flag", "is_abstain": True, "display_order": 2},
        ],
    }]
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT admin_upsert_ballot(%s, %s::jsonb);",
                (admin_token, json.dumps(legacy_admin_ballot)),
            )
            assert cur.fetchone()[0]["status"] == "invalid_ballot"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT (SELECT count(*) FROM position),
                       (SELECT count(*) FROM choice),
                       internal_ballot_hash((SELECT id FROM election LIMIT 1)),
                       (SELECT count(*) FROM admin_action WHERE action = 'update_ballot');
            """)
            assert cur.fetchone() == (
                before_position_count,
                before_choice_count,
                before_hash,
                before_actions,
            )

    # Reconstruct a pre-constraint true row transactionally. The rollback restores
    # both the constraint and the candidate-only fixture if an assertion fails.
    with psycopg.connect(runner.owner_url, autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE choice DROP CONSTRAINT choice_is_abstain_false;")
                cur.execute("SELECT id FROM position ORDER BY display_order, id LIMIT 1;")
                legacy_position_id = cur.fetchone()[0]
                cur.execute("""
                    INSERT INTO choice (position_id, label, is_abstain, display_order)
                    VALUES (%s, 'Legacy true choice', true, 99)
                    RETURNING id;
                """, (legacy_position_id,))
                legacy_choice_id = cur.fetchone()[0]

                force_open_election(cur)
                cur.execute("SELECT id, matric_number FROM voter ORDER BY matric_number LIMIT 1;")
                voter_id, matric = cur.fetchone()
                _, legacy_token_hash = generate_session_token()
                cur.execute(
                    "SELECT voter_login(%s, NULL, %s);",
                    (matric, legacy_token_hash),
                )
                assert cur.fetchone()[0]["status"] == "ok"

                cur.execute("""
                    SELECT jsonb_agg(
                        jsonb_build_object(
                            'position_id', p.id::text,
                            'choice_id', CASE
                                WHEN p.id = %s THEN %s::text
                                ELSE (
                                    SELECT c.id::text
                                    FROM choice c
                                    WHERE c.position_id = p.id
                                      AND c.is_abstain = false
                                    ORDER BY c.display_order, c.id
                                    LIMIT 1
                                )
                            END
                        )
                        ORDER BY p.display_order, p.id
                    )
                    FROM position p;
                """, (legacy_position_id, legacy_choice_id))
                legacy_ballot = cur.fetchone()[0]
                cur.execute(
                    "SELECT cast_vote(%s, %s::jsonb);",
                    (legacy_token_hash, json.dumps(legacy_ballot)),
                )
                assert cur.fetchone()[0] == "invalid_ballot"

                cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
                assert cur.fetchone()[0] is False
                cur.execute("SELECT count(*) FROM selection;")
                assert cur.fetchone()[0] == 0
                cur.execute(
                    "SELECT state FROM voter_session WHERE token_hash = %s;",
                    (legacy_token_hash,),
                )
                assert cur.fetchone()[0] == "active"
        finally:
            conn.rollback()

    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            voter_id, matric = cur.fetchone()

    _, token_hash = generate_session_token()
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, token_hash))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT voter_ballot(%s);", (token_hash,))
            ballot_result = cur.fetchone()[0]
            assert ballot_result["status"] == "ok"
            positions = ballot_result["positions"]
            assert positions and all(position["choices"] for position in positions)
            assert all(
                choice["is_abstain"] is False
                and choice["label"].strip().lower() not in ("abstain", "against")
                for position in positions
                for choice in position["choices"]
            )

            candidate_ballot = [
                {
                    "position_id": position["id"],
                    "choice_id": position["choices"][0]["id"],
                }
                for position in positions
            ]
            cur.execute(
                "SELECT cast_vote(%s, %s::jsonb);",
                (token_hash, json.dumps(candidate_ballot)),
            )
            assert cur.fetchone()[0] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
            assert cur.fetchone()[0] is True
            cur.execute("SELECT count(*) FROM selection;")
            assert cur.fetchone()[0] == len(positions)
            cur.execute("""
                SELECT count(*)
                FROM selection s
                LEFT JOIN choice c ON c.id = s.choice_id
                WHERE c.id IS NULL OR c.is_abstain = true;
            """)
            assert cur.fetchone()[0] == 0

    # T235: a one-candidate (unopposed) position. The locked sole candidate must still be
    # submitted: a missing or altered selection is rejected with no write, the accepted ballot
    # carries exactly one selection per position, a second submit is refused, and the sole
    # candidate's tally equals accepted ballots cast with no schema special case.
    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM position ORDER BY display_order, id LIMIT 1;")
            sole_position_id = cur.fetchone()[0]
            cur.execute("""
                DELETE FROM choice WHERE id IN (
                    SELECT id FROM choice WHERE position_id = %s
                    ORDER BY display_order, id OFFSET 1);
            """, (sole_position_id,))
            cur.execute("SELECT count(*) FROM choice WHERE position_id = %s;", (sole_position_id,))
            assert cur.fetchone()[0] == 1, "Unopposed fixture did not leave one candidate"
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter ORDER BY matric_number LIMIT 2;")
            two_voters = cur.fetchall()
    assert len(two_voters) == 2

    accepted = 0
    sole_choice_id = None
    for index, (voter_id, matric) in enumerate(two_voters):
        _, token_hash = generate_session_token()
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, token_hash))
                assert cur.fetchone()[0]["status"] == "ok"
                cur.execute("SELECT voter_ballot(%s);", (token_hash,))
                unopposed_positions = cur.fetchone()[0]["positions"]
                sole = [p for p in unopposed_positions if len(p["choices"]) == 1]
                assert len(sole) == 1 and str(sole[0]["id"]) == str(sole_position_id), (
                    "voter_ballot must return exactly the one-candidate position with one choice"
                )
                sole_choice_id = sole[0]["choices"][0]["id"]
                full = [
                    {"position_id": p["id"], "choice_id": p["choices"][0]["id"]}
                    for p in unopposed_positions
                ]
                missing = [e for e in full if str(e["position_id"]) != str(sole_position_id)]
                altered = [dict(e) for e in full]
                other = next(p for p in unopposed_positions if len(p["choices"]) > 1)
                for entry in altered:
                    if str(entry["position_id"]) == str(sole_position_id):
                        entry["choice_id"] = other["choices"][0]["id"]
                for bad in (missing, altered):
                    cur.execute("SELECT cast_vote(%s, %s::jsonb);", (token_hash, json.dumps(bad)))
                    assert cur.fetchone()[0] == "invalid_ballot", "Unopposed omission/alteration not rejected"
                cur.execute("SELECT cast_vote(%s, %s::jsonb);", (token_hash, json.dumps(full)))
                assert cur.fetchone()[0] == "ok", "Locked sole-candidate ballot was not accepted"
                accepted += 1
                cur.execute("SELECT cast_vote(%s, %s::jsonb);", (token_hash, json.dumps(full)))
                assert cur.fetchone()[0] in ("invalid_session", "already_voted"), "Second submit accepted"

        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT has_voted FROM voter WHERE id = %s;", (voter_id,))
                assert cur.fetchone()[0] is True
                cur.execute("SELECT count(*) FROM selection;")
                assert cur.fetchone()[0] == (index + 1) * len(unopposed_positions), (
                    "Selections are not exactly one per position per voter"
                )

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM selection WHERE choice_id = %s;", (sole_choice_id,))
            sole_selections = cur.fetchone()[0]
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_tally();")
            tally = cur.fetchone()[0]
    assert tally["status"] == "ok"
    sole_tally = [p for p in tally["positions"] if str(p["position_id"]) == str(sole_position_id)][0]
    assert len(sole_tally["choices"]) == 1
    assert sole_tally["choices"][0]["votes"] == accepted == sole_selections, (
        "Sole candidate's tally does not equal accepted ballots cast"
    )

    return (
        "No Against or Abstain row; true direct/admin/legacy vote values rejected "
        "without writes; complete candidate-only retry succeeded; unopposed sole-candidate "
        "selection required, accepted, one vote, tally equals ballots cast"
    )


# T154 / Probe 39: append-only guards on admin_action and security_event.
_T154_TABLES = {
    "admin_action": ("INSERT INTO admin_action (actor, action, details) VALUES ('chairman', 'probe39_seed', '{\"p\":1}'::jsonb), "
                     "('chairman', 'probe39_seed', '{\"p\":2}'::jsonb);",
                     "trg_admin_action_no_update_delete", "trg_admin_action_no_truncate"),
    "security_event": ("INSERT INTO security_event (event_type, details) VALUES ('probe39_seed', '{\"p\":1}'::jsonb), "
                       "('probe39_seed', '{\"p\":2}'::jsonb);",
                       "trg_security_event_no_update_delete", "trg_security_event_no_truncate"),
}
_T154_PURGE_REFUSALS = {"no_election", "not_closed", "incomplete_snapshots", "dispute_window_not_elapsed"}


def probe_39_append_only_guards(runner: ProbeRunner) -> str:
    """Probe 39: the owner cannot UPDATE, DELETE or TRUNCATE admin_action or security_event; only the retention exception can.

    Everything runs in one owner transaction under savepoints and is rolled back, so no seeded row survives.
    The retention exception is the transaction-local `voting.purge_identifying_data = 'active'` setting that
    purge_identifying_data() sets after its closed / certified-snapshot / dispute-window gates; it permits DELETE and
    TRUNCATE only, never UPDATE, and application roles have no privilege on these tables either way.
    """
    def snapshot(cur, table):
        cur.execute(f"SELECT count(*), md5(COALESCE(string_agg(t::text, '|' ORDER BY t.id), '')) FROM {table} t;")
        return tuple(cur.fetchone())

    def refuse(cur, sql, fragment):
        cur.execute("SAVEPOINT t154")
        try:
            cur.execute(sql)
        except psycopg.errors.RaiseException as exc:
            assert fragment in str(exc), f"{sql!r}: expected {fragment!r}, got {exc}"
        else:
            raise AssertionError(f"owner statement was not refused: {sql}")
        finally:
            cur.execute("ROLLBACK TO SAVEPOINT t154")

    refused = 0
    conn = psycopg.connect(runner.owner_url, autocommit=False)
    try:
        with conn.cursor() as cur:
            # 0. The guards exist, are enabled and cover UPDATE/DELETE and TRUNCATE; the owner cannot bypass them
            #    with session_replication_role (superuser only).
            for table, (_seed, row_trigger, truncate_trigger) in _T154_TABLES.items():
                cur.execute("""
                    SELECT t.tgname, t.tgenabled, pg_get_triggerdef(t.oid) FROM pg_trigger t
                    WHERE t.tgrelid = %s::regclass AND NOT t.tgisinternal ORDER BY 1;
                """, (table,))
                triggers = {name: (enabled, definition) for name, enabled, definition in cur.fetchall()}
                assert set(triggers) >= {row_trigger, truncate_trigger}, f"{table}: guard triggers missing: {sorted(triggers)}"
                row_def = triggers[row_trigger][1]
                assert triggers[row_trigger][0] == "O", triggers[row_trigger]
                assert "BEFORE" in row_def and "UPDATE" in row_def and "DELETE" in row_def and "FOR EACH ROW" in row_def, row_def
                assert triggers[truncate_trigger][0] == "O" and "BEFORE TRUNCATE" in triggers[truncate_trigger][1], triggers[truncate_trigger]
            cur.execute("SAVEPOINT t154")
            try:
                cur.execute("SET LOCAL session_replication_role = replica;")
            except psycopg.errors.InsufficientPrivilege:
                pass
            else:
                raise AssertionError("schema_owner may set session_replication_role and disable the guards")
            finally:
                cur.execute("ROLLBACK TO SAVEPOINT t154")

            before = {}
            for table, (seed, _r, _t) in _T154_TABLES.items():
                cur.execute(seed)
                before[table] = snapshot(cur, table)
                assert before[table][0] >= 2, f"{table}: seed rows missing"

            # 1. Without the retention setting every statement is refused and no row changes.
            for table in _T154_TABLES:
                statements = {
                    "UPDATE": f"UPDATE {table} SET details = '{{\"t154\": true}}'::jsonb;",
                    "DELETE": f"DELETE FROM {table};",
                    "TRUNCATE": f"TRUNCATE {table};",
                }
                for op, sql in statements.items():
                    refuse(cur, sql, f"{table} table is append-only: {op} is forbidden")
                    refused += 1
                refuse(cur, f"DELETE FROM {table} WHERE id IS NOT NULL;", "DELETE is forbidden")
                assert snapshot(cur, table) == before[table], f"{table} changed after a refused statement"

            # 2. The setting is exact: wrong values do not open the exception.
            for table in _T154_TABLES:
                for value in ("ACTIVE", "true", "on", "", "inactive"):
                    cur.execute("SELECT set_config('voting.purge_identifying_data', %s, true);", (value,))
                    refuse(cur, f"DELETE FROM {table};", "DELETE is forbidden")
                    refuse(cur, f"TRUNCATE {table};", "TRUNCATE is forbidden")
                    refused += 2
            cur.execute("SELECT set_config('voting.purge_identifying_data', '', true);")

            # 3. Even the real setting never permits UPDATE.
            cur.execute("SELECT set_config('voting.purge_identifying_data', 'active', true);")
            for table in _T154_TABLES:
                refuse(cur, f"UPDATE {table} SET details = '{{}}'::jsonb;", f"{table} table is append-only: UPDATE is forbidden")
                refused += 1
                assert snapshot(cur, table) == before[table]

            # 4. With the setting, and only then, DELETE and TRUNCATE succeed (undone by the savepoint).
            for table in _T154_TABLES:
                for sql in (f"DELETE FROM {table};", f"TRUNCATE {table};"):
                    cur.execute("SAVEPOINT t154")
                    cur.execute(sql)
                    assert snapshot(cur, table)[0] == 0, f"{table}: retention path did not remove rows ({sql})"
                    cur.execute("ROLLBACK TO SAVEPOINT t154")
                    assert snapshot(cur, table) == before[table], f"{table}: rollback did not restore rows"
            cur.execute("SELECT set_config('voting.purge_identifying_data', '', true);")

            # 5. The authorized path is purge_identifying_data(): schema_owner only, and it refuses (without
            #    deleting) until the election is closed, certified and past the dispute window.
            cur.execute("SELECT id FROM election LIMIT 1;")
            election_id = cur.fetchone()[0]
            cur.execute("SAVEPOINT t154")
            cur.execute("SELECT purge_identifying_data(%s)->>'status';", (election_id,))
            status = cur.fetchone()[0]
            assert status in _T154_PURGE_REFUSALS, f"purge_identifying_data returned {status!r} before its gates were met"
            for table in _T154_TABLES:
                assert snapshot(cur, table) == before[table], f"{table} changed although the purge refused ({status})"
            cur.execute("ROLLBACK TO SAVEPOINT t154")
            cur.execute("""
                SELECT r.rolname, has_function_privilege(r.rolname, 'purge_identifying_data(uuid)', 'EXECUTE')
                FROM pg_roles r WHERE r.rolname IN ('voter_app', 'admin_app', 'close_role', 'reporting') ORDER BY 1;
            """)
            granted = [name for name, ok in cur.fetchall() if ok]
            assert granted == [], f"Application roles can run the retention purge: {granted}"
    finally:
        conn.rollback()
        conn.close()

    # 6. Application roles are refused by privilege on both tables, with or without the retention setting.
    statements = []
    for table in _T154_TABLES:
        statements += [f"UPDATE {table} SET details = '{{}}'::jsonb;", f"DELETE FROM {table};", f"TRUNCATE {table};"]
    app_urls = [runner.voter_url, runner.admin_url] + ([runner.close_url] if runner.close_url else [])
    for url in app_urls:
        _t160_refused(url, statements, error=psycopg.errors.InsufficientPrivilege)
        _t160_refused(url, statements, error=psycopg.errors.InsufficientPrivilege,
                      prelude="SET voting.purge_identifying_data = 'active';")
        _t160_refused(url, ["SELECT purge_identifying_data(NULL::uuid);"], error=psycopg.errors.InsufficientPrivilege)

    # 7. Nothing was committed by the probe.
    with psycopg.connect(runner.owner_url, autocommit=True) as check:
        with check.cursor() as cur:
            for table in _T154_TABLES:
                cur.execute(f"SELECT count(*) FROM {table} WHERE (details ->> 'p') IS NOT NULL AND "
                            + ("action" if table == "admin_action" else "event_type") + " = 'probe39_seed';")
                assert cur.fetchone()[0] == 0, f"{table}: a probe seed row was committed"

    return (
        f"{refused} owner UPDATE/DELETE/TRUNCATE attempts refused on admin_action and security_event with rows unchanged; "
        "UPDATE refused even with the retention setting; DELETE and TRUNCATE succeed only with the exact setting and were rolled back; "
        f"purge_identifying_data refused ({status}) and is unreachable for application roles; application roles denied by privilege; "
        "no seed row committed"
    )


# T183 / Probe 53: the least-privilege role-attribute matrix. Columns follow pg_roles.
# (rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolreplication)
_ROLE_ATTRIBUTES = ("rolcanlogin", "rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls", "rolreplication")
APPLICATION_ROLE_MATRIX = {
    "voter_app": (True, False, False, False, False, False),
    "admin_app": (True, False, False, False, False, False),
    "close_role": (True, False, False, False, False, False),
    # Dormant since constitution v2.0.1: cannot log in and holds nothing.
    "reporting": (False, False, False, False, False, False),
}
# The schema owner runs migrations and is never used by the app. CREATEDB is its one bootstrap attribute
# (db/bootstrap/0001_roles.sql); it must still be no superuser, no role creator, no BYPASSRLS, no REPLICATION.
OWNER_ROLE_MATRIX = {"schema_owner": (True, False, True, False, False, False)}


def probe_53_role_attribute_matrix(runner: ProbeRunner) -> str:
    """Probe 53: application-role pg_roles attributes match the least-privilege matrix (read-only, no migration)."""
    names = ", ".join(_ROLE_ATTRIBUTES)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            # Derive the application roles from the catalog: every non-owner role that holds EXECUTE on an
            # application function or any privilege on a public relation, plus the named dormant reporting role.
            cur.execute("""
                WITH grantees AS (
                    SELECT a.grantee FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    CROSS JOIN LATERAL aclexplode(p.proacl) a
                    WHERE n.nspname = 'public'
                    UNION
                    SELECT a.grantee FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    CROSS JOIN LATERAL aclexplode(c.relacl) a
                    WHERE n.nspname = 'public'
                )
                SELECT r.rolname FROM grantees g
                JOIN pg_roles r ON r.oid = g.grantee
                WHERE r.rolname !~ '^pg_'
                  AND r.rolname <> 'schema_owner'
                  AND NOT r.rolsuper
                ORDER BY 1;
            """)
            derived = {row[0] for row in cur.fetchall()} | {"reporting"}
            unexpected = sorted(derived - set(APPLICATION_ROLE_MATRIX))
            assert not unexpected, f"Role(s) hold application privileges but are not in the matrix: {unexpected}"
            missing = sorted(set(APPLICATION_ROLE_MATRIX) - derived)
            assert not missing, f"Matrix role(s) hold no application privilege and are not derived: {missing}"

            checked = {}
            for matrix in (APPLICATION_ROLE_MATRIX, OWNER_ROLE_MATRIX):
                for role_name, expected in matrix.items():
                    cur.execute(f"SELECT {names} FROM pg_roles WHERE rolname = %s;", (role_name,))
                    row = cur.fetchone()
                    assert row is not None, f"Role {role_name} does not exist"
                    for attribute, want, got in zip(_ROLE_ATTRIBUTES, expected, row):
                        assert got is want, f"Role {role_name}: {attribute} is {got}, matrix requires {want}"
                    checked[role_name] = row

            # No application role is a member of any other role, so it cannot inherit an elevated attribute,
            # and none of them (nor the superuser path) owns a database object.
            cur.execute("""
                SELECT m.rolname, r.rolname FROM pg_auth_members am
                JOIN pg_roles r ON r.oid = am.roleid JOIN pg_roles m ON m.oid = am.member
                WHERE m.rolname = ANY(%s);
            """, (list(APPLICATION_ROLE_MATRIX) + list(OWNER_ROLE_MATRIX),))
            memberships = cur.fetchall()
            assert memberships == [], f"A matrix role is a member of another role: {memberships}"
            cur.execute("""
                SELECT r.rolname, count(*) FROM (
                    SELECT relowner AS o FROM pg_class UNION ALL SELECT proowner FROM pg_proc
                    UNION ALL SELECT nspowner FROM pg_namespace UNION ALL SELECT datdba FROM pg_database
                ) objs JOIN pg_roles r ON r.oid = objs.o
                WHERE r.rolname = ANY(%s) GROUP BY 1;
            """, (list(APPLICATION_ROLE_MATRIX),))
            owned = cur.fetchall()
            assert owned == [], f"An application role owns database objects: {owned}"

    # Real driver: each login connects as exactly its role and the live session reports the same attributes.
    live = 0
    for role_name, url in (("voter_app", runner.voter_url), ("admin_app", runner.admin_url), ("close_role", runner.close_url)):
        if not url:
            continue
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT current_user, session_user, current_setting('is_superuser'), {names} "
                            "FROM pg_roles WHERE rolname = current_user;")
                row = cur.fetchone()
        assert row[0] == row[1] == role_name, f"Connection role mismatch: {row[:2]} (expected {role_name})"
        assert row[2] == "off", f"{role_name} session reports is_superuser={row[2]}"
        assert tuple(row[3:]) == APPLICATION_ROLE_MATRIX[role_name], f"{role_name} live attributes differ from the matrix"
        live += 1

    return (
        f"Derived {len(derived)} application roles ({', '.join(sorted(derived))}); all match the matrix on LOGIN, SUPERUSER, "
        f"CREATEDB, CREATEROLE, BYPASSRLS, REPLICATION; schema_owner has no superuser, createrole, bypassrls or replication; "
        f"no role memberships or owned objects; {live} live sessions confirmed their own attributes (read-only, no migration)"
    )


def probe_43_selection_catalog(runner: ProbeRunner) -> str:
    """Probe 43: selection rows retain UUIDv4 and the secrecy-preserving catalog shape."""
    import uuid

    reset_probe_election(runner)

    with psycopg.connect(runner.owner_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.attname,
                       pg_catalog.format_type(a.atttypid, a.atttypmod),
                       a.attnotnull,
                       pg_get_expr(d.adbin, d.adrelid)
                FROM pg_attribute a
                LEFT JOIN pg_attrdef d
                  ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE a.attrelid = 'selection'::regclass
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                ORDER BY a.attnum;
            """)
            columns = cur.fetchall()
            assert [column[0] for column in columns] == [
                "id", "election_id", "position_id", "choice_id"
            ]
            assert all(column[1] == "uuid" for column in columns)
            assert all(column[2] is True for column in columns)
            assert columns[0][3] in ("gen_random_uuid()", "public.gen_random_uuid()")
            assert all(column[3] is None for column in columns[1:])

            cur.execute("""
                SELECT con.conname,
                       ARRAY(
                           SELECT att.attname
                           FROM unnest(con.conkey) WITH ORDINALITY AS key(attnum, ord)
                           JOIN pg_attribute att
                             ON att.attrelid = con.conrelid
                            AND att.attnum = key.attnum
                           ORDER BY key.ord
                       ) AS source_columns,
                       target.relname AS target_table
                FROM pg_constraint con
                JOIN pg_class target ON target.oid = con.confrelid
                WHERE con.conrelid = 'selection'::regclass
                  AND con.contype = 'f'
                ORDER BY con.conname;
            """)
            foreign_keys = {
                tuple(source_columns): target_table
                for _, source_columns, target_table in cur.fetchall()
            }
            assert foreign_keys == {
                ("election_id",): "election",
                ("position_id",): "position",
            }
            assert ("choice_id",) not in foreign_keys

            cur.execute("""
                SELECT e.id, p.id, c.id
                FROM election e
                JOIN position p ON p.election_id = e.id
                JOIN choice c ON c.position_id = p.id
                ORDER BY p.display_order, c.display_order
                LIMIT 1;
            """)
            election_id, position_id, choice_id = cur.fetchone()
            cur.execute("""
                INSERT INTO selection (election_id, position_id, choice_id)
                SELECT %s, %s, %s FROM generate_series(1, 32)
                RETURNING id::text;
            """, (election_id, position_id, choice_id))
            generated_ids = [row[0] for row in cur.fetchall()]
            assert len(generated_ids) == 32
            assert len(set(generated_ids)) == 32
            for generated_id in generated_ids:
                parsed = uuid.UUID(generated_id)
                assert parsed.version == 4
                assert parsed.variant == uuid.RFC_4122

        conn.rollback()

    return (
        "selection has only approved UUID columns, random UUIDv4 defaults, no voter/session/"
        "timestamp column, and no choice_id foreign key"
    )


def probe_31_sender_close_race(runner: ProbeRunner) -> str:
    """Probe 31: sender start/issue serialize with close; mark-sent/mark-failed survive close."""
    import time
    import threading
    from app.security import compute_code_hmac

    hmac_key = b"probe-hmac-key-0123456789012345"

    def open_election_and_get_voters(count=3):
        reset_probe_election(runner)
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                force_open_election(cur, extra_settings={"daily_send_cap": 10})
                cur.execute("SELECT id FROM voter ORDER BY matric_number LIMIT %s;", (count,))
                return [row[0] for row in cur.fetchall()]

    voters = open_election_and_get_voters(3)

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(2);")
            started = cur.fetchone()[0]
            assert started.get("status") == "ok", f"Pre-close batch start failed: {started}"
            batch_id = started["batch_id"]
            issued_ids = []
            for index, voter_id in enumerate(voters[:2]):
                hmac = compute_code_hmac(f"SENDERCLOSE{index}", hmac_key)
                cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, hmac))
                issued = cur.fetchone()[0]
                assert issued.get("status") == "ok", f"Pre-close issue failed: {issued}"
                issued_ids.append(issued["code_id"])

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            post_close_batch = cur.fetchone()[0]
            assert post_close_batch.get("status") == "election_closed", (
                f"Post-close batch start returned {post_close_batch}, expected election_closed"
            )

            hmac = compute_code_hmac("SENDERCLOSE2", hmac_key)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voters[2], hmac))
            post_close_issue = cur.fetchone()[0]
            assert post_close_issue.get("status") == "election_closed", (
                f"Post-close issue returned {post_close_issue}, expected election_closed"
            )

            cur.execute("SELECT sender_mark_sent(%s, %s);", (batch_id, issued_ids[0]))
            cur.execute("SELECT sender_mark_failed(%s, %s, %s);", (batch_id, issued_ids[1], "post_close"))

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT code_id, status FROM send_record WHERE batch_id = %s ORDER BY code_id;", (batch_id,))
            statuses = {str(row[0]): row[1] for row in cur.fetchall()}
            assert statuses.get(str(issued_ids[0])) == "sent", f"Post-close mark_sent failed: {statuses}"
            assert statuses.get(str(issued_ids[1])) == "failed", f"Post-close mark_failed failed: {statuses}"
            cur.execute("SELECT state FROM voting_code WHERE id = %s;", (issued_ids[1],))
            assert cur.fetchone()[0] == "void", "Post-close mark_failed did not void the code"
            cur.execute("SELECT count(*) FROM voting_code WHERE code_hmac = %s;", (compute_code_hmac("SENDERCLOSE2", hmac_key),))
            assert cur.fetchone()[0] == 0, "Post-close sender_issue_code wrote a code"

    voters = open_election_and_get_voters(1)
    start_outcome = {}

    with psycopg.connect(runner.owner_url) as close_conn:
        with close_conn.cursor() as cur:
            cur.execute("SELECT id FROM election LIMIT 1 FOR UPDATE;")
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")

        def race_start():
            try:
                with psycopg.connect(runner.admin_url, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT sender_start_batch(5);")
                        start_outcome.update(cur.fetchone()[0])
            except Exception as exc:
                start_outcome["exception"] = type(exc).__name__

        thread = threading.Thread(target=race_start)
        thread.start()
        time.sleep(0.2)
        assert thread.is_alive(), "Concurrent sender_start_batch did not wait on close's election lock"
        close_conn.commit()
        thread.join()

    assert start_outcome.get("status") == "election_closed", (
        f"Racing sender_start_batch returned {start_outcome}, expected election_closed"
    )

    voters = open_election_and_get_voters(1)
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(1);")
            started = cur.fetchone()[0]
            assert started.get("status") == "ok", f"Pre-race batch start failed: {started}"
            race_batch_id = started["batch_id"]
            race_voter_id = started["voters"][0]["voter_id"]

    issue_outcome = {}
    race_hmac = compute_code_hmac("SENDERCLOSE3", hmac_key)

    with psycopg.connect(runner.owner_url) as close_conn:
        with close_conn.cursor() as cur:
            cur.execute("SELECT id FROM election LIMIT 1 FOR UPDATE;")
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")

        def race_issue():
            try:
                with psycopg.connect(runner.admin_url, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT sender_issue_code(%s, %s, %s);", (race_batch_id, race_voter_id, race_hmac))
                        issue_outcome.update(cur.fetchone()[0])
            except Exception as exc:
                issue_outcome["exception"] = type(exc).__name__

        thread = threading.Thread(target=race_issue)
        thread.start()
        time.sleep(0.2)
        assert thread.is_alive(), "Concurrent sender_issue_code did not wait on close's election lock"
        close_conn.commit()
        thread.join()

    assert issue_outcome.get("status") == "election_closed", (
        f"Racing sender_issue_code returned {issue_outcome}, expected election_closed"
    )

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voting_code WHERE code_hmac = %s;", (race_hmac,))
            assert cur.fetchone()[0] == 0, "Racing sender_issue_code wrote a code after close"

    return (
        "Start and issue wait for close and refuse after commit; mark-sent and mark-failed "
        "still record their outcomes after close"
    )


def _assert_no_sensitive_values(content: str, sensitive_values, source: str) -> None:
    for sens in sensitive_values:
        assert sens not in content, f"Sensitive value exposed in {source}: {sens}"


def _assert_scanner_detects_seeded_leak(sensitive_values, source: str) -> None:
    seeded_value = next(iter(sensitive_values))
    seeded_content = f"synthetic seeded evidence {seeded_value}"
    try:
        _assert_no_sensitive_values(seeded_content, sensitive_values, source)
    except AssertionError:
        return
    raise AssertionError(f"{source} scanner failed to detect a seeded leak")


def probe_10_log_secrecy(runner: ProbeRunner) -> str:
    """Probe 10: matric login, invalid ballot, duplicate and after-close submits stay out of logs."""
    import json
    import threading
    import time
    import uuid
    from urllib.parse import quote, quote_plus, urlencode
    from app.security import generate_session_token

    env_log = os.environ.get("PROBE_PG_LOG")
    if env_log:
        log_candidates = [Path(env_log)]
    else:
        log_candidates = [
            REPO_ROOT / ".pgdata" / "logfile",
            Path("/var/log/postgresql/postgresql-18-main.log"),
        ]

    logfile = None
    for cand in log_candidates:
        if cand.exists() and cand.is_file():
            logfile = cand
            break

    assert logfile is not None, (
        f"PostgreSQL log evidence is unavailable! None of {log_candidates} exist."
    )

    expected_settings = {
        "log_statement": "none",
        "log_min_error_statement": "panic",
        "log_parameter_max_length": "0",
        "log_parameter_max_length_on_error": "0",
        "log_min_duration_statement": "-1",
        "track_commit_timestamp": "off",
        "log_connections": "on",
    }
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for param, expected_val in expected_settings.items():
                cur.execute(f"SHOW {param};")
                actual_val = str(cur.fetchone()[0]).lower()
                assert actual_val == expected_val, (
                    f"Live PostgreSQL setting {param} is '{actual_val}', expected '{expected_val}'"
                )

    pre_run_offset = logfile.stat().st_size
    canary_id = f"canary_probe10_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(runner.owner_url, autocommit=True, application_name=canary_id) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")

    canary_found = False
    deadline = time.time() + 3.0
    while time.time() < deadline:
        with open(logfile, "r", errors="ignore") as f:
            f.seek(pre_run_offset)
            if canary_id in f.read():
                canary_found = True
                break
        time.sleep(0.05)

    assert canary_found, (
        f"Canary '{canary_id}' not found in {logfile} starting from offset {pre_run_offset}. "
        "Log source is not current or does not belong to the target cluster."
    )

    reset_probe_election(runner)
    secret_code = "SECRETLOG999"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        target_db = conn.info.dbname
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT id, matric_number FROM voter LIMIT 1;")
            voter_id, matric = cur.fetchone()

    raw_tok, tok_hash = generate_session_token()
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            positions = cur.fetchone()[0]["positions"]

    secret_choice_id = positions[0]["choices"][0]["id"]
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps([{"position_id": positions[0]["id"], "choice_id": secret_choice_id}])))
            assert cur.fetchone()[0] == "invalid_ballot"

    valid_ballot = [
        {"position_id": pos["id"], "choice_id": pos["choices"][0]["id"]}
        for pos in positions
    ]
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(valid_ballot)))
            assert cur.fetchone()[0] == "ok"
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(valid_ballot)))
            assert cur.fetchone()[0] == "already_voted"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")

    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(valid_ballot)))
            assert cur.fetchone()[0] == "polls_closed"

    observed_in_flight = []
    stop_in_flight = threading.Event()

    def run_in_flight():
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                while not stop_in_flight.is_set():
                    cur.execute("SELECT pg_sleep(0.05), %s::text;", (secret_code,))

    t_in_flight = threading.Thread(target=run_in_flight)
    t_in_flight.daemon = True
    t_in_flight.start()

    time.sleep(0.02)
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT query FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid();", (target_db,))
            observed_in_flight = [row[0] for row in cur.fetchall() if row[0]]

    stop_in_flight.set()
    t_in_flight.join(timeout=1.0)

    assert any("pg_sleep" in q for q in observed_in_flight), (
        "Failed to observe in-flight bound query in pg_stat_activity"
    )

    sensitive_raw = [matric, secret_code, secret_choice_id, raw_tok, str(voter_id)]
    sensitive_encoded = []
    for value in sensitive_raw:
        sensitive_encoded.extend([quote(value), quote_plus(value), json.dumps(value).strip('"')])
    all_sensitive = set(sensitive_raw + sensitive_encoded)

    _assert_scanner_detects_seeded_leak(all_sensitive, "pg_stat_activity")
    for query in observed_in_flight:
        _assert_no_sensitive_values(query, all_sensitive, "pg_stat_activity")

    with open(logfile, "r", errors="ignore") as f:
        f.seek(pre_run_offset)
        log_content = f.read()

    _assert_scanner_detects_seeded_leak(all_sensitive, "PostgreSQL server logfile")
    _assert_no_sensitive_values(log_content, all_sensitive, "PostgreSQL server logfile")

    is_deployed = os.environ.get("PROBE_DEPLOYED", "0").lower() in ("1", "true", "yes")
    caddy_journal_enabled = os.environ.get("PROBE_CADDY_JOURNAL", "0" if not is_deployed else "1").lower() in ("1", "true", "yes")
    app_journal_enabled = os.environ.get("PROBE_APP_JOURNAL", "0" if not is_deployed else "1").lower() in ("1", "true", "yes")

    if is_deployed or caddy_journal_enabled or app_journal_enabled:
        import shutil
        import subprocess
        import urllib.error
        import urllib.request
        import ssl

        assert shutil.which("journalctl"), (
            "systemd journalctl is required for deployed probe secrecy scan, but not found!"
        )

        caddy_cursor_cmd = subprocess.run(
            ["journalctl", "-u", "caddy", "-n", "1", "--show-cursor", "-q"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert caddy_cursor_cmd.returncode == 0, (
            f"Failed to access Caddy journal evidence! Caddy service or journal unavailable: {caddy_cursor_cmd.stderr}"
        )
        caddy_cursor = ""
        for line in caddy_cursor_cmd.stdout.splitlines():
            if line.startswith("-- cursor:"):
                caddy_cursor = line.split(":", 1)[1].strip()

        app_cursor_cmd = subprocess.run(
            ["journalctl", "-u", "voting.service", "-n", "1", "--show-cursor", "-q"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert app_cursor_cmd.returncode == 0, (
            f"Failed to access voting.service journal evidence! Service or journal unavailable: {app_cursor_cmd.stderr}"
        )
        app_cursor = ""
        for line in app_cursor_cmd.stdout.splitlines():
            if line.startswith("-- cursor:"):
                app_cursor = line.split(":", 1)[1].strip()

        deployed_base_url = os.environ.get(
            "PROBE_BASE_URL",
            "https://127.0.0.1" if is_deployed else "http://127.0.0.1:8000",
        ).rstrip("/")
        deployed_canary_secret = f"CANARY_SECRET_{uuid.uuid4().hex[:12]}"
        deployed_all_sensitive = all_sensitive | {deployed_canary_secret}

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        def deployed_request(path, expected_statuses, data=None, headers=None):
            request_headers = {"User-Agent": "Probe10-Scanner"}
            request_headers.update(headers or {})
            body = None
            if data is not None:
                body = urlencode(data).encode("ascii")
                request_headers["Content-Type"] = "application/x-www-form-urlencoded"
            req = urllib.request.Request(
                f"{deployed_base_url}{path}",
                data=body,
                headers=request_headers,
            )
            try:
                with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
                    status = resp.status
            except urllib.error.HTTPError as exc:
                status = exc.code
            except Exception as exc:
                raise AssertionError("Failed to exercise the deployed Caddy/Gunicorn path") from exc
            assert status in expected_statuses, (
                f"Unexpected response from deployed path: {status}"
            )

        query = urlencode({
            "matric": matric,
            "choice": secret_choice_id,
            "token": raw_tok,
            "code_canary": secret_code,
            "probe_canary": deployed_canary_secret,
        })
        deployed_request(f"/health?{query}", {200, 404})
        deployed_request(
            "/login",
            {400},
            data={
                "csrf_token": "invalid-probe-token",
                "matric_number": matric,
                "code_canary": secret_code,
            },
        )
        deployed_request(
            "/vote",
            {400},
            data={
                "csrf_token": "invalid-probe-token",
                f"choice_{positions[0]['id']}": secret_choice_id,
            },
            headers={"Cookie": f"v_session={raw_tok}"},
        )

        caddy_journal_args = ["journalctl", "-u", "caddy", "--no-pager"]
        if caddy_cursor:
            caddy_journal_args.extend(["--after-cursor", caddy_cursor])
        else:
            caddy_journal_args.extend(["-n", "50"])

        caddy_logs = subprocess.check_output(caddy_journal_args, text=True, errors="ignore")

        for line in caddy_logs.splitlines():
            if '"logger":"http.log.access"' in line:
                assert False, f"Caddy access logging is enabled in journal! Found: {line}"

        _assert_scanner_detects_seeded_leak(deployed_all_sensitive, "Caddy journal")
        _assert_no_sensitive_values(caddy_logs, deployed_all_sensitive, "Caddy journal")

        app_journal_args = ["journalctl", "-u", "voting.service", "--no-pager"]
        if app_cursor:
            app_journal_args.extend(["--after-cursor", app_cursor])
        else:
            app_journal_args.extend(["-n", "50"])

        app_logs = subprocess.check_output(app_journal_args, text=True, errors="ignore")
        _assert_scanner_detects_seeded_leak(deployed_all_sensitive, "voting.service journal")
        _assert_no_sensitive_values(app_logs, deployed_all_sensitive, "voting.service journal")

    return "No matric, choice ID, synthetic code canary, or session token in server logfile, pg_stat_activity, or deployed proxy/app logs"


def probe_sender_daily_cap(runner: ProbeRunner) -> str:
    """Probe for sequential and concurrent daily send cap enforcement using real roles."""
    import threading
    from app.security import compute_code_hmac

    reset_probe_election(runner)
    hmac_key = b"probe-hmac-key-0123456789012345"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET roster_frozen = true, daily_send_cap = 2;")
            cur.execute("SELECT id FROM voter LIMIT 4;")
            voter_ids = [row[0] for row in cur.fetchall()]

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(5);")
            batch_id = cur.fetchone()[0]["batch_id"]

            # Sequential issuance: 1st code
            hmac1 = compute_code_hmac("PROBECAP0001", hmac_key)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[0], hmac1))
            res1 = cur.fetchone()[0]
            assert res1["status"] == "ok", f"Expected ok for 1st issue, got {res1}"

            # Sequential issuance: 2nd code
            hmac2 = compute_code_hmac("PROBECAP0002", hmac_key)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[1], hmac2))
            res2 = cur.fetchone()[0]
            assert res2["status"] == "ok", f"Expected ok for 2nd issue, got {res2}"

            # Sequential issuance: 3rd code exceeds daily_send_cap (2)
            hmac3 = compute_code_hmac("PROBECAP0003", hmac_key)
            cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_ids[2], hmac3))
            res3 = cur.fetchone()[0]
            assert res3["status"] == "quota_exceeded", f"Expected quota_exceeded for 3rd issue, got {res3}"

    # Concurrent test: reset cap to 1 and race two callers
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("TRUNCATE send_record, send_batch, voting_code CASCADE;")
            cur.execute("UPDATE election SET daily_send_cap = 1;")

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sender_start_batch(5);")
            batch_id = cur.fetchone()[0]["batch_id"]

    concurrent_results = []
    barrier = threading.Barrier(2)

    def conc_issue(voter_id, code_str):
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                barrier.wait()
                h = compute_code_hmac(code_str, hmac_key)
                cur.execute("SELECT sender_issue_code(%s, %s, %s);", (batch_id, voter_id, h))
                concurrent_results.append(cur.fetchone()[0]["status"])

    t1 = threading.Thread(target=conc_issue, args=(voter_ids[0], "CONCCAP0001"))
    t2 = threading.Thread(target=conc_issue, args=(voter_ids[1], "CONCCAP0002"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(concurrent_results) == ["ok", "quota_exceeded"], (
        f"Expected ['ok', 'quota_exceeded'], got {concurrent_results}"
    )

    return "Daily cap strictly enforced sequentially and concurrently"


def probe_voter_login_invalid_credentials(runner: ProbeRunner) -> str:
    """Probe 16: unknown, ineligible and malformed matric failures are byte-identical."""
    import json
    from app.security import generate_session_token

    reset_probe_election(runner)

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    responses = []
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for submitted in (
                "UNKNOWN/MATRIC/9999",
                "",
                "not a matric !!!",
                "NONROSTER/2026/9999",
            ):
                _, token_hash = generate_session_token()
                cur.execute("SELECT voter_login(%s, NULL, %s);", (submitted, token_hash))
                responses.append(json.dumps(cur.fetchone()[0], sort_keys=True))

            _, token_hash = generate_session_token()
            cur.execute("SELECT voter_login('UNKNOWN/MATRIC/9999', %s, %s);", (b"x" * 32, token_hash))
            responses.append(json.dumps(cur.fetchone()[0], sort_keys=True))

    assert all(r == '{"status": "invalid_credentials"}' for r in responses), responses
    assert len(set(responses)) == 1, f"Failure responses are not byte-identical: {responses}"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voter_session;")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM security_event;")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM voting_code;")
            assert cur.fetchone()[0] == 0

    return "Unknown, malformed and non-roster failures return one identical invalid_credentials response"



# T159: allowlists are keyed by full identity signature, "name(type,type,...)" with the catalog's own
# type names, so an overload or a new argument list is a different function that is not allowed by default.
# T203 revoked every application grant on public_turnout() and get_turnout_for_session().
VOTER_APP_ALLOWED = {
    "public_election_info()",
    "voter_login(text,bytea,bytea)",
    "voter_ballot(bytea)",
    "cast_vote(bytea,jsonb)",
    "voter_confirmation(bytea)",
    "voter_results(bytea)",
    "voter_logout(bytea)",
}

ADMIN_APP_ALLOWED = {
    "public_election_info()",
    "admin_start_session(bytea)",
    "admin_touch(bytea)",
    "admin_step_up(bytea)",
    "admin_end_session(bytea)",
    "admin_import_roster(bytea,jsonb)",
    "admin_upsert_ballot(bytea,jsonb)",
    "admin_record_picture_upload(bytea,text,integer)",
    "admin_record_picture_delete(bytea,text)",
    "admin_freeze_roster(bytea)",
    "admin_freeze_ballot(bytea)",
    "admin_freeze(bytea)",
    "admin_add_voter(bytea,text,text,text)",
    "admin_set_settings(bytea,jsonb)",
    "admin_set_schedule(bytea,timestamp with time zone,integer)",
    "admin_open_election(bytea)",
    "admin_extend_election(bytea,timestamp with time zone,text)",
    "admin_close_election(bytea,text)",
    "admin_status(bytea)",
    "admin_turnout(bytea)",
    "admin_live_tally(bytea)",
    "admin_list_actions(bytea,integer)",
    "admin_get_ballot(bytea)",
    "admin_get_settings(bytea)",
    "certify_results(bytea)",
    "get_tally()",
    "get_reconciliation()",
    "get_reconciliation_addendum(bytea)",
}

# T218: reporting is dormant; it holds no active application-function grant.
REPORTING_ALLOWED: set = set()

CLOSE_ROLE_ALLOWED = {
    "close_election(text)",
}

# Domain statuses a bogus call may return. A void function returns no status. Anything outside the set,
# or an exception, fails the probe: expected rejections return a status and never raise (hard rule 6).
_T159_ELECTION_STATUSES = {"draft", "open", "closed", "no_election"}
_T159_NO_SESSION = {"invalid_session"}
_T159_EXPECTED_STATUSES = {
    "public_election_info()": _T159_ELECTION_STATUSES,
    "voter_login(text,bytea,bytea)": {"invalid_credentials", "polls_not_open", "polls_closed"},
    "voter_ballot(bytea)": _T159_NO_SESSION,
    "cast_vote(bytea,jsonb)": {"invalid_session", "polls_closed"},
    "voter_confirmation(bytea)": _T159_NO_SESSION,
    "voter_results(bytea)": _T159_NO_SESSION,
    "voter_logout(bytea)": None,
    "admin_start_session(bytea)": {"ok"},
    "admin_end_session(bytea)": None,
    "get_tally()": {"not_closed", "no_election", "audience_refused", "ok"},
    "get_reconciliation()": {"not_closed", "no_election", "ok"},
    "close_election(text)": {"not_open", "already_closed", "too_early", "no_election", "ok"},
}


def _t159_expected_statuses(signature: str):
    """Expected statuses for an allowed signature; every other admin function needs a session."""
    if signature in _T159_EXPECTED_STATUSES:
        return _T159_EXPECTED_STATUSES[signature]
    assert signature.startswith(("admin_", "certify_results", "get_reconciliation_addendum")), (
        f"No expected-status entry for allowed function {signature}"
    )
    return _T159_NO_SESSION


def _t159_result_status(value):
    """Status of a function result: jsonb with a status, a bare status text, a success payload, or void."""
    if isinstance(value, dict):
        return value.get("status", "ok")
    if value is None or value == "":
        return None
    return value


def _t159_argument(type_name: str):
    """A harmless typed value for one argument, never a real session, matric or secret."""
    from psycopg.types.json import Jsonb

    if type_name == "bytea":
        return os.urandom(32)
    if type_name == "text":
        return "PROBE/NONE/0"
    if type_name == "jsonb":
        return Jsonb({})
    if type_name == "integer":
        return 5
    if type_name == "timestamp with time zone":
        return datetime.now().astimezone()
    return None


def _t159_invoke(url: str, name: str, arg_types: list):
    """Call one function as the connected role with typed bogus arguments; always roll back."""
    from psycopg import sql

    call = sql.SQL("SELECT {}({})").format(
        sql.Identifier(name),
        sql.SQL(", ").join(sql.SQL("%s::") + sql.SQL(t) for t in arg_types),
    )
    with psycopg.connect(url, autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(call, [_t159_argument(t) for t in arg_types])
                return _t159_result_status(cur.fetchone()[0])
        finally:
            conn.rollback()


def probe_27_role_allowlist(runner: ProbeRunner) -> str:
    """Probe 27: Explicit role allowlist - each role can execute only its named functions, zero table privileges.

    Functions are keyed by full identity signature. Besides the catalog privilege check, each login role
    really calls every allowed signature (expecting only its domain statuses, rolled back) and every other
    non-trigger application signature (expecting InsufficientPrivilege and nothing else).
    """
    roles = [
        ("voter_app", VOTER_APP_ALLOWED, runner.voter_url),
        ("admin_app", ADMIN_APP_ALLOWED, runner.admin_url),
        ("reporting", REPORTING_ALLOWED, None),
        ("close_role", CLOSE_ROLE_ALLOWED, runner.close_url),
    ]

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            # 1. Fetch all application functions (non-extension) in public schema by identity signature.
            cur.execute("""
                SELECT p.oid, p.proname,
                       COALESCE((SELECT array_agg(t::regtype::text ORDER BY o)
                                 FROM unnest(p.proargtypes::oid[]) WITH ORDINALITY AS u(t, o)), '{}'),
                       p.prokind, p.prorettype::regtype::text
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                LEFT JOIN pg_depend d ON d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname = 'public'
                  AND d.objid IS NULL
                ORDER BY p.proname, 3;
            """)
            app_functions = [
                (oid, name, f"{name}({','.join(types)})", list(types), kind, ret)
                for oid, name, types, kind, ret in cur.fetchall()
            ]
            signatures = [f[2] for f in app_functions]
            assert len(signatures) == len(set(signatures)), "Two application functions share an identity signature"

            # Every allowlist entry must name a function that exists, so a rename cannot silently shrink coverage.
            for role_name, allowed, _url in roles:
                unknown = sorted(set(allowed) - set(signatures))
                assert not unknown, f"Allowlist for {role_name} names no existing function: {unknown}"

            relations, sequences = _t159_public_relations(cur)
            invoked_allowed = invoked_denied = 0
            for role_name, allowed, url in roles:
                for oid, name, signature, types, kind, ret in app_functions:
                    cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (role_name, oid))
                    has_priv = cur.fetchone()[0]
                    if signature in allowed:
                        assert has_priv is True, f"Role '{role_name}' lacks EXECUTE on allowed function '{signature}'"
                    else:
                        assert has_priv is False, f"Role '{role_name}' has unauthorized EXECUTE on function '{signature}'"

                    # Real invocation for login roles. Trigger and non-plain functions cannot be called from SELECT.
                    if url is None or kind != "f" or ret in ("trigger", "event_trigger"):
                        continue
                    if signature in allowed:
                        expected = _t159_expected_statuses(signature)
                        try:
                            got = _t159_invoke(url, name, types)
                        except psycopg.Error as exc:
                            raise AssertionError(
                                f"Allowed call {role_name}.{signature} raised {type(exc).__name__} instead of a status"
                            ) from None
                        if expected is None:
                            assert got is None, f"{role_name}.{signature} should return nothing, got {got!r}"
                        else:
                            assert got in expected, (
                                f"{role_name}.{signature} returned unexpected status {got!r}; expected one of {sorted(expected)}"
                            )
                        invoked_allowed += 1
                    else:
                        try:
                            _t159_invoke(url, name, types)
                        except psycopg.errors.InsufficientPrivilege:
                            invoked_denied += 1
                        except psycopg.Error as exc:
                            raise AssertionError(
                                f"Denied call {role_name}.{signature} failed with {type(exc).__name__}, not InsufficientPrivilege"
                            ) from None
                        else:
                            raise AssertionError(f"Role '{role_name}' executed denied function '{signature}'")

                # 2. Verify the role holds zero table, column and sequence privileges in schema public.
                _t159_assert_no_relation_privileges(cur, role_name, relations, sequences)

                # 2b. Schema: USAGE to resolve functions, never CREATE.
                cur.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE'), has_schema_privilege(%s, 'public', 'CREATE');",
                            (role_name, role_name))
                usage, create = cur.fetchone()
                assert create is False, f"Role '{role_name}' can CREATE in schema public"
                if allowed:
                    assert usage is True, f"Role '{role_name}' cannot resolve its functions (no USAGE on schema public)"

            # 3. reporting is dormant: NOLOGIN, owns nothing, and holds no table, sequence or
            #    function privilege (the allowlist loop above already proved the function side).
            assert_reporting_dormant(cur, relations)

            # 4. PUBLIC: no EXECUTE on any application function, no relation privilege, no schema CREATE.
            for oid, _name, signature, *_rest in app_functions:
                cur.execute("SELECT has_function_privilege('public', %s, 'EXECUTE');", (oid,))
                assert cur.fetchone()[0] is False, f"PUBLIC has unauthorized EXECUTE on application function '{signature}'"
            _t159_assert_no_relation_privileges(cur, "PUBLIC", relations, sequences)
            cur.execute("SELECT has_schema_privilege('public', 'public', 'CREATE');")
            assert cur.fetchone()[0] is False, "PUBLIC can CREATE in schema public"

    return (
        f"{len(app_functions)} application signatures checked; voter_app, admin_app and close_role conform to their "
        f"explicit signature allowlists ({invoked_allowed} allowed calls returned domain statuses, {invoked_denied} denied calls "
        "raised InsufficientPrivilege, all rolled back); reporting is NOLOGIN with zero active function grants; "
        "zero table, column and sequence privileges; PUBLIC executes nothing"
    )


def probe_55_picture_audit_function_admin_only(runner: ProbeRunner) -> str:
    """Probe 55 (T284, T288): the candidate-picture audit functions are callable by admin_app only.

    For both the upload audit function and the delete audit function (migration 0056): catalog: PUBLIC has no
    EXECUTE; admin_app has it; voter_app, close_role and reporting do not. Real calls: voter_app is refused by
    the database; admin_app with an invalid session gets a refusal status and writes no audit row. Part 2 (T297,
    `_p55_delete_refusals`): with a valid session the delete function refuses step_up_required, picture_in_use,
    invalid_image and ballot_frozen (after the freeze and once the election is open), writing nothing each time.
    """
    checks = (
        ("admin_record_picture_upload(bytea,text,integer)", "upload_candidate_picture",
         "SELECT admin_record_picture_upload(%s, %s, 5000);"),
        ("admin_record_picture_delete(bytea,text)", "delete_candidate_picture",
         "SELECT admin_record_picture_delete(%s, %s);"),
    )
    for signature, action, call in checks:
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT oid FROM pg_proc WHERE oid = to_regprocedure(%s);", (signature,))
                row = cur.fetchone()
                assert row, f"{signature} is missing"
                oid = row[0]
                cur.execute("SELECT count(*) FROM pg_proc p, aclexplode(p.proacl) a WHERE p.oid = %s AND a.grantee = 0;", (oid,))
                assert cur.fetchone()[0] == 0, f"PUBLIC can execute {signature}"
                for role, expected in (("admin_app", True), ("voter_app", False), ("close_role", False), ("reporting", False)):
                    cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (role, oid))
                    assert cur.fetchone()[0] is expected, f"{role} EXECUTE on {signature} should be {expected}"
                cur.execute("SELECT prosecdef, proconfig FROM pg_proc WHERE oid = %s;", (oid,))
                secdef, config = cur.fetchone()
                assert secdef and config and any(c.startswith("search_path=") and c.endswith("pg_temp") for c in config), \
                    f"{signature} must be SECURITY DEFINER with a pinned search_path ending in pg_temp"
                cur.execute("SELECT count(*) FROM admin_action WHERE action = %s;", (action,))
                before = cur.fetchone()[0]

        if runner.voter_url:
            with psycopg.connect(runner.voter_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    try:
                        cur.execute(call, (b"z" * 32, "a" * 64))
                    except psycopg.errors.InsufficientPrivilege:
                        pass
                    else:
                        raise AssertionError(f"voter_app was able to call {signature}")
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(call, (b"z" * 32, "a" * 64))
                status = cur.fetchone()[0].get("status")
                assert status in ("invalid_session", "no_election", "step_up_required"), f"unexpected status {status!r}"
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM admin_action WHERE action = %s;", (action,))
                assert cur.fetchone()[0] == before, f"a refused call to {signature} wrote an audit row"
    _p55_delete_refusals(runner)
    return ("PUBLIC, voter_app, close_role and reporting cannot execute the upload or delete audit function; admin_app can; "
            "both pin search_path; a call without a valid session writes nothing; with a valid admin session the delete function "
            "refuses step_up_required, picture_in_use, invalid_image and ballot_frozen (after the ballot freeze and once the "
            "election is open) and each refusal writes no admin_action row, while a legitimate delete writes exactly one")


def _p55_delete_refusals(runner: ProbeRunner) -> None:
    """Probe 55 part 2 (T297): on a real admin_app connection with a VALID session, admin_record_picture_delete
    refuses every case it must refuse and writes nothing; a legitimate call writes exactly one audit row.

    Each refusal is compared against the whole admin_action table, not only its own action name, so no other row
    can appear either. A positive control first proves the probe can tell a written row from a refused call."""
    unused = "d" * 64
    in_use = "e" * 64

    def call(token, digest):
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_record_picture_delete(%s, %s);", (token, digest))
                return cur.fetchone()[0]["status"]

    def rows():
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*), count(*) FILTER (WHERE action = 'delete_candidate_picture') FROM admin_action;")
                return cur.fetchone()

    def refuses(token, digest, expected):
        before = rows()
        status = call(token, digest)
        assert status == expected, f"expected {expected!r}, got {status!r}"
        assert rows() == before, f"the {expected} refusal wrote an admin_action row"

    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE choice SET image_path = %s, image_sha256 = %s "
                        "WHERE id = (SELECT id FROM choice ORDER BY display_order, id LIMIT 1);",
                        (f"candidates/{in_use}.webp", in_use))
            assert cur.rowcount == 1, "the probe needs a saved choice to hold a picture"

    # Positive control: a stepped-up session in a draft election may delete an unused picture, once, with one row.
    token = start_probe_admin(runner, step_up=True)
    before = rows()
    assert call(token, unused) == "ok"
    assert rows() == (before[0] + 1, before[1] + 1), "a legitimate delete must write exactly one admin_action row"

    # step_up_required: a valid session that has not entered a fresh code.
    refuses(start_probe_admin(runner, step_up=False), unused, "step_up_required")
    # picture_in_use: a saved choice references the picture.
    refuses(token, in_use, "picture_in_use")
    # invalid_image: a malformed digest (wrong length, upper case, not hex, empty, NULL).
    for bad in ("not-a-digest", "D" * 64, "g" * 64, "d" * 63, "", None):
        refuses(token, bad, "invalid_image")
    # ballot_frozen: after the ballot freeze ...
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
    refuses(token, unused, "ballot_frozen")
    # ... and once the election has left draft.
    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur, 480)
            cur.execute("SELECT status FROM election;")
            assert cur.fetchone()[0] == "open"
    refuses(token, unused, "ballot_frozen")
    reset_probe_election(runner)


def probe_54_no_unnamed_function_execute(runner: ProbeRunner) -> str:
    """Probe 54 (T272): PUBLIC executes no function and each app role executes only its named application functions.

    Unlike Probes 9 and 27 this sweep includes extension members (pgcrypto), which they exclude. It also proves
    by real calls that voter_app, admin_app and close_role are refused digest(), hmac() and gen_random_bytes(),
    that schema_owner still runs the SECURITY DEFINER code that needs pgcrypto, and that future functions made
    by the extension-owning superuser start without PUBLIC EXECUTE (default privileges).
    """
    allowed = {
        "voter_app": VOTER_APP_ALLOWED,
        "admin_app": ADMIN_APP_ALLOWED,
        "close_role": CLOSE_ROLE_ALLOWED,
        "reporting": REPORTING_ALLOWED,
    }
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            leaks = unauthorized_function_privileges(cur, allowed)
            assert not leaks, f"{len(leaks)} unauthorized function EXECUTE grant(s): {leaks[:8]}"

            cur.execute("""
                SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema');
            """)
            extension_functions = cur.fetchone()[0]

            # Default privileges: each owner of extension functions must have a function default ACL without PUBLIC.
            cur.execute("""
                SELECT DISTINCT p.proowner FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema');
            """)
            for (owner_oid,) in cur.fetchall():
                cur.execute("""
                    SELECT defaclacl FROM pg_default_acl
                    WHERE defaclrole = %s AND defaclnamespace = 0 AND defaclobjtype = 'f';
                """, (owner_oid,))
                rows = cur.fetchall()
                assert rows, "no default privileges for the role that owns the extension functions"
                cur.execute("SELECT count(*) FROM aclexplode(%s::aclitem[]) WHERE grantee = 0;", (rows[0][0],))
                assert cur.fetchone()[0] == 0, "default privileges still grant EXECUTE on new functions to PUBLIC"

            # schema_owner keeps pgcrypto for its SECURITY DEFINER functions.
            cur.execute("SELECT length(gen_random_bytes(8)), length(generate_voting_code());")
            assert cur.fetchone() == (8, 12), "schema_owner lost pgcrypto access"

    denied = 0
    for role, url in (("voter_app", runner.voter_url), ("admin_app", runner.admin_url), ("close_role", runner.close_url)):
        if url is None:
            continue
        for call in ("SELECT digest('x'::text, 'sha256'::text)",
                     "SELECT hmac('x'::text, 'k'::text, 'sha256'::text)",
                     "SELECT gen_random_bytes(8)"):
            with psycopg.connect(url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    try:
                        cur.execute(call)
                    except psycopg.errors.InsufficientPrivilege:
                        denied += 1
                    except psycopg.Error as exc:
                        raise AssertionError(f"{role}: {call} failed with {type(exc).__name__}, not InsufficientPrivilege") from None
                    else:
                        raise AssertionError(f"{role} executed {call}")

    return (
        f"PUBLIC and every application role execute only named application functions "
        f"({extension_functions} extension functions swept, none executable); {denied} real pgcrypto calls refused with "
        "InsufficientPrivilege; schema_owner still runs generate_voting_code(); default privileges give new functions no PUBLIC EXECUTE"
    )


# ---------------------------------------------------------------------------------------------
# T160 helpers (completes T121 for Probes 18, 25 and 26). Synthetic matric numbers and names only.
# Every statement that must be refused runs in a transaction that is rolled back, so a refusal that
# fails to hold cannot leave a changed row behind and no permanent snapshot row is ever committed.
# ---------------------------------------------------------------------------------------------

_T160_HEX_A = "a" * 64
_T160_HEX_B = "b" * 64


def _t160_race(first, second):
    """Run two zero-argument callables on threads released together by a barrier; return both results."""
    import threading

    barrier = threading.Barrier(2)
    out, errors = {}, []

    def wrap(key, fn):
        def go():
            try:
                barrier.wait()
                out[key] = fn()
            except BaseException as exc:  # reported on the main thread, never swallowed
                errors.append(exc)
        return go

    threads = [threading.Thread(target=wrap(0, first)), threading.Thread(target=wrap(1, second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return out[0], out[1]


def _t160_admin_call(runner, sql, params):
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()[0]


def _t160_owner_row(runner, sql, params=None):
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()


def _t160_refused(url, statements, *, error, fragment=None, prelude=None):
    """Every statement must raise `error` (and contain `fragment`) and is rolled back."""
    for sql in statements:
        with psycopg.connect(url, autocommit=False) as conn:
            with conn.cursor() as cur:
                if prelude:
                    cur.execute(prelude)
                try:
                    cur.execute(sql)
                except error as exc:
                    if fragment is not None:
                        assert fragment in str(exc), f"{sql!r}: expected {fragment!r}, got {exc}"
                else:
                    raise AssertionError(f"statement was not refused: {sql}")
            conn.rollback()


def _t160_combined_freeze_ordering(runner) -> None:
    """Combined admin_freeze: both freezes commit together with one timestamp and both hashes
    recomputable; any earlier independent freeze makes the combined call refuse; both locks stay shut."""
    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)
    assert _t160_admin_call(runner, "SELECT admin_freeze(%s);", (token,))["status"] == "ok"
    row = _t160_owner_row(runner, """
        SELECT roster_frozen, ballot_frozen, frozen_at = frozen_ballot_at,
               roster_hash = internal_roster_hash(), ballot_hash = internal_ballot_hash(id),
               initial_voter_count = (SELECT count(*) FROM voter), voter_count = initial_voter_count
        FROM election;""")
    assert tuple(row) == (True,) * 7, f"combined freeze left an inconsistent election row: {row}"
    assert _t160_admin_call(runner, "SELECT admin_freeze(%s);", (token,))["status"] == "already_frozen"
    assert _t160_admin_call(
        runner, "SELECT admin_import_roster(%s, %s::jsonb);",
        (token, '[{"matric_number": "COMB/001", "name": "Synthetic Combined"}]'),
    )["status"] == "roster_frozen"
    assert _t160_admin_call(
        runner, "SELECT admin_upsert_ballot(%s, %s::jsonb);",
        (token, '[{"title": "President", "display_order": 1, "choices": '
                '[{"label": "Late A", "display_order": 1}, {"label": "Late B", "display_order": 2}]}]'),
    )["status"] == "ballot_frozen"

    # An independent roster freeze, or an independent ballot freeze, each make the combined call refuse.
    for first in ("admin_freeze_roster", "admin_freeze_ballot"):
        reset_probe_election(runner)
        token = start_probe_admin(runner, step_up=True)
        assert _t160_admin_call(runner, f"SELECT {first}(%s);", (token,))["status"] == "ok"
        assert _t160_admin_call(runner, "SELECT admin_freeze(%s);", (token,))["status"] == "already_frozen"


def _t160_freeze_open_races(runner, rounds: int = 3) -> None:
    """Import/freeze, combined-freeze ordering and ballot-update/open races. The election row lock
    serializes each pair, so whichever order wins, the published hash covers exactly the committed rows."""
    one_voter = '[{"matric_number": "RACE/IMP/001", "name": "Synthetic Race Import"}]'
    ballot = ('[{"title": "President", "display_order": 1, "choices": '
              '[{"label": "Race Candidate A", "display_order": 1}, {"label": "Race Candidate B", "display_order": 2}]}]')

    def roster_invariants(imported_ok: bool, combined: bool) -> None:
        row = _t160_owner_row(runner, """
            SELECT roster_frozen, roster_hash = internal_roster_hash(),
                   initial_voter_count = (SELECT count(*) FROM voter),
                   EXISTS (SELECT 1 FROM voter WHERE matric_number = 'RACE/IMP/001'),
                   ballot_frozen, ballot_hash IS NOT DISTINCT FROM
                       CASE WHEN ballot_frozen THEN internal_ballot_hash(id) END,
                   frozen_at IS NOT DISTINCT FROM frozen_ballot_at
            FROM election;""")
        assert row[0] and row[1] and row[2], f"roster hash or initial count disagrees with committed rows: {row}"
        assert row[3] is imported_ok, f"import status and committed row disagree: {row}"
        if combined:
            assert row[4] and row[5] and row[6], f"combined freeze left an inconsistent ballot side: {row}"
        else:
            assert not row[4], "a roster-only freeze froze the ballot"

    for _ in range(rounds):
        for freezer, combined in (("admin_freeze_roster", False), ("admin_freeze", True)):
            reset_probe_election(runner)
            token = start_probe_admin(runner, step_up=True)
            imported, frozen = _t160_race(
                lambda: _t160_admin_call(runner, "SELECT admin_import_roster(%s, %s::jsonb);", (token, one_voter)),
                lambda: _t160_admin_call(runner, f"SELECT {freezer}(%s);", (token,)),
            )
            assert frozen["status"] == "ok", frozen
            assert imported["status"] in ("ok", "roster_frozen"), imported
            roster_invariants(imported["status"] == "ok", combined)

        reset_probe_election(runner)
        token = start_probe_admin(runner, step_up=True)
        upserted, frozen = _t160_race(
            lambda: _t160_admin_call(runner, "SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, ballot)),
            lambda: _t160_admin_call(runner, "SELECT admin_freeze_ballot(%s);", (token,)),
        )
        assert frozen["status"] == "ok", frozen
        assert upserted["status"] in ("ok", "ballot_frozen"), upserted
        ok_hash, has_label = _t160_owner_row(runner, """
            SELECT ballot_frozen AND ballot_hash = internal_ballot_hash(id),
                   EXISTS (SELECT 1 FROM choice WHERE label = 'Race Candidate A')
            FROM election;""")
        assert ok_hash, "frozen ballot hash does not match the committed ballot"
        assert has_label is (upserted["status"] == "ok"), "ballot update status and committed ballot disagree"

        reset_probe_election(runner)
        token = start_probe_admin(runner, step_up=True)
        assert _t160_admin_call(runner, "SELECT admin_freeze_roster(%s);", (token,))["status"] == "ok"
        _t160_owner_row(runner, "UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '60 minutes' RETURNING 1;")
        upserted, opened = _t160_race(
            lambda: _t160_admin_call(runner, "SELECT admin_upsert_ballot(%s, %s::jsonb);", (token, ballot)),
            lambda: _t160_admin_call(runner, "SELECT admin_open_election(%s);", (token,)),
        )
        assert opened["status"] == "ok", opened
        assert upserted["status"] in ("ok", "ballot_frozen"), upserted
        status, published, has_label = _t160_owner_row(runner, """
            SELECT status, ballot_frozen AND ballot_hash = internal_ballot_hash(id),
                   EXISTS (SELECT 1 FROM choice WHERE label = 'Race Candidate A')
            FROM election;""")
        assert status == "open" and published, "published ballot hash does not match the committed ballot"
        assert has_label is (upserted["status"] == "ok"), "ballot update status and published ballot disagree"
        assert opened["hashes"]["ballot_hash"] == _t160_owner_row(runner, "SELECT ballot_hash FROM election;")[0]


def _t160_frozen_state_attempts(runner, token: bytes) -> None:
    """After roster and ballot freeze: the owner and every application role fail to alter freeze flags,
    timestamps, hashes, voter identity or counts; only the owner retention path deletes the temporary
    addendum; the owner cannot update, delete or truncate a permanent snapshot."""
    assert _t160_admin_call(runner, "SELECT admin_freeze_ballot(%s);", (token,))["status"] == "ok"

    # Owner: the database guard names each field. A row that did change would be rolled back.
    guard = [
        ("UPDATE election SET roster_frozen = false;", "roster_frozen cannot be cleared"),
        ("UPDATE election SET ballot_frozen = false;", "ballot_frozen cannot be cleared"),
        (f"UPDATE election SET roster_hash = '{_T160_HEX_B}';", "roster_hash is immutable"),
        (f"UPDATE election SET ballot_hash = '{_T160_HEX_B}';", "ballot_hash is immutable"),
        ("UPDATE election SET frozen_at = clock_timestamp();", "frozen_at is immutable"),
        ("UPDATE election SET frozen_ballot_at = clock_timestamp();", "frozen_ballot_at is immutable"),
        ("UPDATE election SET initial_voter_count = initial_voter_count + 1;", "initial_voter_count is immutable"),
        ("UPDATE election SET voter_count = voter_count + 1;", "voter_count can only change through admin_add_voter"),
        (f"UPDATE election SET roster_additions_hash = '{_T160_HEX_A}';", "can only be set by close"),
    ]
    for sql, fragment in guard:
        _t160_refused(runner.owner_url, [sql], error=psycopg.errors.RaiseException, fragment=fragment)
    # Even with the addition flag set, the count moves by exactly one and never down.
    _t160_refused(
        runner.owner_url,
        ["UPDATE election SET voter_count = voter_count - 1;", "UPDATE election SET voter_count = voter_count + 2;"],
        error=psycopg.errors.RaiseException, fragment="increase by exactly one",
        prelude="SET LOCAL voting.voter_addition = 'active';",
    )
    voter_guard = [
        ("UPDATE voter SET matric_number = 'T160/CHANGED';", "immutable"),
        ("UPDATE voter SET name = 'Synthetic Renamed';", "voter.name is immutable"),
        ("UPDATE voter SET email = 'synthetic@example.invalid';", "voter.email is immutable"),
        ("DELETE FROM voter;", "owner retention path"),
        ("INSERT INTO voter (matric_number, name) VALUES ('T160/NEW', 'Synthetic New');", "added individually"),
    ]
    for sql, fragment in voter_guard:
        _t160_refused(runner.owner_url, [sql], error=psycopg.errors.RaiseException, fragment=fragment)

    # Application roles: refused by privilege, not by a constraint, on the same fields and on the
    # addendum and snapshots, with or without the retention setting.
    roles = [runner.voter_url, runner.admin_url] + ([runner.close_url] if runner.close_url else [])
    denied = (
        [sql for sql, _ in guard]
        + [sql for sql, _ in voter_guard]
        + ["UPDATE voter SET has_voted = false;", "DELETE FROM reconciliation_addendum;",
           "UPDATE reconciliation_addendum SET payload = '{}'::jsonb;", "TRUNCATE reconciliation_addendum;"]
        + [f"{verb} {table};" if verb == "TRUNCATE" else
           (f"DELETE FROM {table};" if verb == "DELETE" else f"UPDATE {table} SET certified_by = 'x';")
           for table in ("tally_snapshot", "reconciliation_snapshot")
           for verb in ("UPDATE", "DELETE", "TRUNCATE")]
    )
    for url in roles:
        _t160_refused(url, denied, error=psycopg.errors.InsufficientPrivilege)
        _t160_refused(url, denied, error=psycopg.errors.InsufficientPrivilege,
                      prelude="SET voting.purge_identifying_data = 'active';")
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            assert_reporting_dormant(cur, ["election", "voter", "reconciliation_addendum",
                                           "tally_snapshot", "reconciliation_snapshot"])

    # Owner on the temporary addendum and the permanent snapshots, all inside one rolled-back
    # transaction: the addendum yields only to the owner retention path; snapshots yield to nobody.
    tables = ("tally_snapshot", "reconciliation_snapshot", "reconciliation_addendum")
    with psycopg.connect(runner.owner_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            before = []
            for table in tables:
                cur.execute(f"SELECT count(*) FROM {table};")
                before.append(cur.fetchone()[0])
            cur.execute("SELECT id FROM election;")
            election_id = cur.fetchone()[0]
            cur.execute("INSERT INTO reconciliation_addendum (election_id, payload, payload_hash) "
                        "VALUES (%s, '{}'::jsonb, %s);", (election_id, _T160_HEX_A))
            for table in ("tally_snapshot", "reconciliation_snapshot"):
                cur.execute(f"INSERT INTO {table} (election_id, payload, payload_hash, certified_by) "
                            "VALUES (%s, '{}'::jsonb, %s, 'chairman');", (election_id, _T160_HEX_A))

            def refuse(sql, fragment):
                cur.execute("SAVEPOINT t160")
                try:
                    cur.execute(sql)
                except psycopg.errors.RaiseException as exc:
                    assert fragment in str(exc), f"{sql!r}: {exc}"
                else:
                    raise AssertionError(f"owner statement was not refused: {sql}")
                cur.execute("ROLLBACK TO SAVEPOINT t160")

            refuse("UPDATE reconciliation_addendum SET payload = '{}'::jsonb;", "UPDATE is forbidden")
            refuse("TRUNCATE reconciliation_addendum;", "TRUNCATE is forbidden")
            refuse("DELETE FROM reconciliation_addendum;", "owner retention path")
            cur.execute("SET LOCAL voting.purge_identifying_data = 'active';")
            for table in ("tally_snapshot", "reconciliation_snapshot"):
                for sql in (f"UPDATE {table} SET certified_by = 'owner';", f"DELETE FROM {table};", f"TRUNCATE {table};"):
                    refuse(sql, "append-only")  # the retention setting does not help a snapshot
            cur.execute("DELETE FROM reconciliation_addendum;")  # owner + setting: the one permitted delete
            cur.execute("SELECT count(*) FROM reconciliation_addendum;")
            assert cur.fetchone()[0] == before[2]
        conn.rollback()
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            after = []
            for table in tables:
                cur.execute(f"SELECT count(*) FROM {table};")
                after.append(cur.fetchone()[0])
    assert after == before, f"a probe row was committed: {before} -> {after}"


def probe_18_independent_freezes(runner: ProbeRunner) -> str:
    """Probe 18: Independent freezes - roster freeze locks bulk import while allowing ballot edits and authorized additions; ballot freeze locks ballot edits; neither freeze can be unset."""
    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)

    # 1. In draft before freeze: verify bulk import and ballot upsert work
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Upsert ballot works
            cur.execute("""
                SELECT admin_upsert_ballot(%s, '[
                    {
                        "title": "President",
                        "display_order": 1,
                        "choices": [
                            {"label": "Candidate A", "display_order": 1},
                            {"label": "Candidate B", "display_order": 2}
                        ]
                    }
                ]'::jsonb);
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"

            # 2. Freeze roster independently
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert res["roster_hash"] is not None

            # Bulk import is now refused
            cur.execute("""
                SELECT admin_import_roster(%s, '[{"matric_number": "BULK999", "name": "Synthetic Bulk"}]'::jsonb);
            """, (token,))
            assert cur.fetchone()[0]["status"] == "roster_frozen"

            # Ballot edits still allowed after roster freeze
            cur.execute("""
                SELECT admin_upsert_ballot(%s, '[
                    {
                        "title": "President",
                        "display_order": 1,
                        "choices": [
                            {"label": "Candidate A Updated", "display_order": 1},
                            {"label": "Candidate B Updated", "display_order": 2}
                        ]
                    }
                ]'::jsonb);
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"

            # Authorized post-freeze addition succeeds
            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD/P18/01', 'add_p18_01@example.edu', 'Reg/P18/01');
            """, (token,))
            res_add = cur.fetchone()[0]
            assert res_add["status"] == "ok"
            assert res_add["voter_count"] == 51

            # Duplicate matric rejected
            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD/P18/01', 'other@example.edu', 'Reg/P18/02');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "duplicate_matric"

            # Empty authorization reference rejected
            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD/P18/02', 'add2@example.edu', '   ');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "invalid_authorization_reference"

            # 3. Freeze ballot independently
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            res_b = cur.fetchone()[0]
            assert res_b["status"] == "ok"
            assert res_b["ballot_hash"] is not None

            # Ballot edits are now refused
            cur.execute("""
                SELECT admin_upsert_ballot(%s, '[
                    {
                        "title": "President",
                        "display_order": 1,
                        "choices": [
                            {"label": "Candidate A Denied", "display_order": 1},
                            {"label": "Candidate B Denied", "display_order": 2}
                        ]
                    }
                ]'::jsonb);
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ballot_frozen"

            # Post-freeze additions still succeed after ballot freeze
            cur.execute("""
                SELECT admin_add_voter(%s, 'ADD/P18/02', 'add_p18_02@example.edu', 'Reg/P18/02');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    # 4. Attempt to unset freezes directly on election
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            try:
                cur.execute("UPDATE election SET roster_frozen = false;")
                raise AssertionError("Able to unset roster_frozen")
            except psycopg.errors.RaiseException as e:
                assert "roster_frozen cannot be cleared" in str(e)

            try:
                cur.execute("UPDATE election SET ballot_frozen = false;")
                raise AssertionError("Able to unset ballot_frozen")
            except psycopg.errors.RaiseException as e:
                assert "ballot_frozen cannot be cleared" in str(e)

    # 5. T160: combined admin_freeze ordering and its refusals.
    _t160_combined_freeze_ordering(runner)

    return "Every transition matches FR-002A/FR-002B, including combined admin_freeze ordering"


def probe_25_lifecycle_concurrency_races(runner: ProbeRunner) -> str:
    """Probe 25: Concurrent lifecycle races - add_voter vs add_voter and add_voter vs close serialize via election lock."""
    import threading

    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    # 1. Race: Concurrent admin_add_voter and admin_add_voter
    barrier = threading.Barrier(2)
    results = {}

    def do_add(idx: int, matric: str, name: str, ref: str):
        barrier.wait()
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT admin_add_voter(%s, %s, %s, %s);",
                    (token, matric, name, ref),
                )
                results[idx] = cur.fetchone()[0]

    t1 = threading.Thread(target=do_add, args=(1, "CONC/P25/01", "Synthetic Conc One", "Ref/P25/01"))
    t2 = threading.Thread(target=do_add, args=(2, "CONC/P25/02", "Synthetic Conc Two", "Ref/P25/02"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert results[1]["status"] == "ok", f"Thread 1 failed: {results[1]}"
    assert results[2]["status"] == "ok", f"Thread 2 failed: {results[2]}"
    counts = {results[1]["voter_count"], results[2]["voter_count"]}
    assert counts == {51, 52}, f"Expected sequential increments 51 and 52, got {counts}"

    # 2. Race: Concurrent admin_add_voter and close_election. Seed a complete
    # historical actual-open window so the close is due without a sleep.
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '61 minutes', "
                "window_minutes = 1;"
            )
            cur.execute(
                """
                WITH t AS (
                    SELECT scheduled_opens_at + interval '1 minute' AS opened_at
                    FROM election
                )
                UPDATE election
                SET status = 'open',
                    opens_at = t.opened_at,
                    closes_at = t.opened_at + interval '1 minute',
                    published_at = t.opened_at,
                    published_closes_at = t.opened_at + interval '1 minute',
                    published_window_minutes = 1
                FROM t;
                """
            )

    close_barrier = threading.Barrier(2)
    race_outcomes = {}

    def race_add():
        close_barrier.wait()
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT admin_add_voter(%s, 'RACE/CLOSE/01', 'race_close@example.edu', 'Ref/Race/01');",
                    (token,),
                )
                race_outcomes["add"] = cur.fetchone()[0]

    def race_close():
        close_barrier.wait()
        with psycopg.connect(runner.close_url or runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT close_election('scheduler');")
                race_outcomes["close"] = cur.fetchone()[0]

    t_add = threading.Thread(target=race_add)
    t_close = threading.Thread(target=race_close)
    t_add.start()
    t_close.start()
    t_add.join()
    t_close.join()

    assert race_outcomes["close"]["status"] in ("ok", "already_closed")
    add_status = race_outcomes["add"]["status"]
    assert add_status in ("ok", "election_closed"), f"Unexpected add outcome: {add_status}"

    # If add committed before close, it MUST be bound in reconciliation_addendum and additions hash
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT get_reconciliation_addendum(%s);", (token,))
            addendum = cur.fetchone()[0]
            assert addendum["status"] == "ok"
            additions = addendum["payload"]["additions"]
            matrics_in_addendum = [a["matric_number"] for a in additions]

            if add_status == "ok":
                assert "RACE/CLOSE/01" in matrics_in_addendum, (
                    "Committed voter addition was missing from close addendum!"
                )
            else:
                assert "RACE/CLOSE/01" not in matrics_in_addendum, (
                    "Rejected voter addition appeared in close addendum!"
                )

    # 3. T160: import/freeze, combined-freeze ordering and ballot-update/open races.
    _t160_freeze_open_races(runner)

    return "Election-row-first lock protocol serializes each race; no committed row falls outside its published hash or close addendum"


def probe_26_additions_hash_and_frozen_state_integrity(runner: ProbeRunner) -> str:
    """Probe 26: Additions hash known-answer vectors, insertion-order independence, Unicode, and state immutability."""
    import hashlib

    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)

    # --- Part 1: Public output progression ---
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["status"] == "draft"
            assert "roster_hash" not in info
            assert "voter_count" not in info
            assert "ballot_hash" not in info
            assert "closes_at" not in info
            assert "roster_additions_hash" not in info
            assert "turnout" not in info and "voted" not in info

    # Freeze roster
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT public_election_info();")
            info = cur.fetchone()[0]
            assert info["roster_frozen"] is True
            assert info["roster_hash"] is not None
            assert info["initial_voter_count"] == 50
            assert info["voter_count"] == 50
            assert info["post_freeze_additions_count"] == 0
            assert "ballot_hash" not in info
            assert "closes_at" not in info
            assert "roster_additions_hash" not in info

    # --- Part 2: Additions hash vectors ---
    def field_enc(s: str) -> str:
        b = s.encode("utf-8")
        return f"{len(b)}:{s}"

    # Vector 1: Zero additions hashes zero bytes -> empty SHA-256
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_roster_additions_hash();")
            zero_hash = cur.fetchone()[0]
            expected_empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
            assert zero_hash == expected_empty, f"Expected {expected_empty}, got {zero_hash}"

    # Vector 2: Single addition
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT admin_add_voter(%s, 'VEC/001', 'Synthetic Vec One', 'Auth/Vec/01');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id::text FROM admin_action WHERE action = 'add_voter' ORDER BY created_at DESC LIMIT 1;")
            action_id = cur.fetchone()[0]
            expected_payload = (
                field_enc("VEC/001") +
                field_enc("Synthetic Vec One") +
                field_enc("Auth/Vec/01") +
                field_enc(action_id)
            )
            expected_hash = hashlib.sha256(expected_payload.encode("utf-8")).hexdigest()
            cur.execute("SELECT internal_roster_additions_hash();")
            assert cur.fetchone()[0] == expected_hash

    # Vector 3: Multiple additions added in reverse order (Z then A) -> sorted by matric
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Add Z first
            cur.execute("""
                SELECT admin_add_voter(%s, 'ZZZ/001', 'Synthetic Zed', 'Auth/Z');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            # Add AAA second
            cur.execute("""
                SELECT admin_add_voter(%s, 'AAA/001', 'Synthetic Aye', 'Auth/A');
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.id::text, v.matric_number, v.name, a.details->>'authorization_reference'
                FROM admin_action a
                JOIN voter v ON v.id = a.subject_id
                WHERE a.action = 'add_voter'
                ORDER BY v.matric_number;
            """)
            rows = cur.fetchall()
            # Rows are ordered by matric: AAA/001, VEC/001, ZZZ/001
            assert [r[1] for r in rows] == ["AAA/001", "VEC/001", "ZZZ/001"]
            multi_payload = "".join(
                field_enc(r[1]) + field_enc(r[2]) + field_enc(r[3]) + field_enc(r[0])
                for r in rows
            )
            expected_multi_hash = hashlib.sha256(multi_payload.encode("utf-8")).hexdigest()
            cur.execute("SELECT internal_roster_additions_hash();")
            assert cur.fetchone()[0] == expected_multi_hash

    # Vector 4: Unicode, accents, whitespace collapsing and length-prefixed bytes
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT admin_add_voter(%s, %s, %s, %s);",
                (token, "  élève/01  ", "\u3000Ele\u0301ve  Nu\u0301ria \u00a0", "  Décision   №  42   "),
            )
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT a.id::text, v.matric_number, v.name, a.details->>'authorization_reference'
                FROM admin_action a
                JOIN voter v ON v.id = a.subject_id
                WHERE a.action = 'add_voter'
                ORDER BY convert_to(v.matric_number, 'UTF8'), convert_to(a.id::text, 'UTF8');
            """)
            all_rows = cur.fetchall()
            unicode_payload = "".join(
                field_enc(r[1]) + field_enc(r[2]) + field_enc(r[3]) + field_enc(r[0])
                for r in all_rows
            )
            expected_unicode_hash = hashlib.sha256(unicode_payload.encode("utf-8")).hexdigest()
            # T238: independent of the database, the stored name is NFC after the trim.
            cur.execute("SELECT name FROM voter WHERE matric_number = %s;", ("ÉLÈVE/01",))
            assert cur.fetchone()[0] == "El\u00e9ve  N\u00faria"
            cur.execute("SELECT internal_roster_additions_hash();")
            assert cur.fetchone()[0] == expected_unicode_hash

    # --- Part 3: Immutability guards and snapshot protections ---
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            # initial_voter_count is immutable once set
            try:
                cur.execute("UPDATE election SET initial_voter_count = 99;")
                raise AssertionError("Able to modify initial_voter_count")
            except psycopg.errors.RaiseException as e:
                assert "initial_voter_count is immutable" in str(e)

            # voter_count cannot change directly without addition flag
            try:
                cur.execute("UPDATE election SET voter_count = voter_count + 1;")
                raise AssertionError("Able to modify voter_count directly")
            except psycopg.errors.RaiseException as e:
                assert "voter_count can only change through admin_add_voter" in str(e)

            # voter identity and email are immutable after roster freeze
            try:
                cur.execute("UPDATE voter SET matric_number = 'CHANGED' WHERE matric_number = 'VEC/001';")
                raise AssertionError("Able to modify voter matric after freeze")
            except psycopg.errors.RaiseException as e:
                assert "voter identifier and matric_number are immutable" in str(e)

            try:
                cur.execute("UPDATE voter SET email = 'changed@example.edu' WHERE matric_number = 'VEC/001';")
                raise AssertionError("Able to modify voter email after freeze")
            except psycopg.errors.RaiseException as e:
                assert "voter.email is immutable after roster freeze" in str(e)

            try:
                cur.execute("UPDATE voter SET name = 'Renamed' WHERE matric_number = 'VEC/001';")
                raise AssertionError("Able to modify voter name after freeze")
            except psycopg.errors.RaiseException as e:
                assert "voter.name is immutable after roster freeze" in str(e)

            # Malformed hash opening refused
            try:
                cur.execute("UPDATE election SET status = 'open', ballot_frozen = true, ballot_hash = 'invalid-not-64-hex';")
                raise AssertionError("Able to open with malformed ballot hash")
            except psycopg.errors.RaiseException as e:
                assert "canonical ballot hash" in str(e)

    # --- Part 3b (T240): the presentation group is not part of the ballot hash ---
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            ungrouped_hash = cur.fetchone()[0]
            cur.execute("UPDATE position SET screen_group = 1;")
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            assert cur.fetchone()[0] == ungrouped_hash, "group-only change altered the ballot hash"
            cur.execute("UPDATE position SET screen_group = display_order * 3 WHERE display_order <> 2;")
            cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
            assert cur.fetchone()[0] == ungrouped_hash, "mixed group assignment altered the ballot hash"

    # --- Part 4 (T160): owner and application-role attempts on frozen state, addendum and snapshots ---
    _t160_frozen_state_attempts(runner, token)

    # --- Part 4b (T240): after ballot freeze the group is frozen with its position ---
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ballot_hash FROM election;")
            frozen_hash = cur.fetchone()[0]
            assert frozen_hash == ungrouped_hash, "frozen ballot hash differs from the group-free hash"
            for stmt in ("UPDATE position SET screen_group = 77;", "UPDATE position SET screen_group = NULL;"):
                try:
                    cur.execute(stmt)
                    raise AssertionError("Able to change a position group after ballot freeze")
                except psycopg.errors.RaiseException as e:
                    assert "position changes are forbidden" in str(e)

    return "Canonical hash matches, empty set is SHA-256 of zero bytes; roster hash/counts appear at roster-freeze commit, ballot hash only at open, additions hash only at close; initial_voter_count is immutable while voter_count increases only through additions; only the addendum permits owner retention deletion and permanent snapshots cannot be deleted by any role"


def probe_32_two_admin_sessions(runner: ProbeRunner) -> str:
    """Probe 32: two chairman sessions coexist; third/concurrent starts enforce the cap."""
    import threading

    def start_session(token):
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_start_session(%s);", (token,))
                result = cur.fetchone()[0]
                assert result["status"] == "ok"
                return result

    # Sequential starts preserve independent state and evict only the oldest.
    reset_probe_election(runner)
    first_token, second_token, third_token = (os.urandom(32) for _ in range(3))
    first = start_session(first_token)
    second = start_session(second_token)

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_step_up(%s);", (second_token,))
            assert cur.fetchone()[0] == "ok"

    third = start_session(third_token)
    assert third["evicted_session_id"] == first["session_id"]

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT token_hash, state, actor, step_up_at IS NOT NULL
                FROM admin_session
                WHERE token_hash IN (%s, %s, %s);
                """,
                (first_token, second_token, third_token),
            )
            sessions = {row[0]: row[1:] for row in cur.fetchall()}
            cur.execute("SELECT count(*) FROM admin_session WHERE state = 'active';")
            assert cur.fetchone()[0] == 2
            cur.execute(
                """
                SELECT actor, details->>'evicted_session_id'
                FROM admin_action
                WHERE action = 'login'
                  AND details->>'session_id' = %s;
                """,
                (third["session_id"],),
            )
            action_actor, evicted_id = cur.fetchone()

    assert sessions[first_token] == ("ended", "chairman", False)
    assert sessions[second_token] == ("active", "chairman", True)
    assert sessions[third_token] == ("active", "chairman", False)
    assert action_actor == "chairman"
    assert evicted_id == first["session_id"]
    assert second["session_id"] != third["session_id"]

    # Equal creation times use id as the deterministic oldest-session tie-break.
    reset_probe_election(runner)
    tied_first = start_session(os.urandom(32))
    tied_second = start_session(os.urandom(32))
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE admin_session
                SET created_at = clock_timestamp() - interval '1 minute'
                WHERE id IN (%s, %s);
                """,
                (tied_first["session_id"], tied_second["session_id"]),
            )
            cur.execute(
                """
                SELECT id::text
                FROM admin_session
                WHERE state = 'active'
                ORDER BY created_at, id
                LIMIT 1;
                """
            )
            expected_eviction = cur.fetchone()[0]

    tied_third = start_session(os.urandom(32))
    assert tied_third["evicted_session_id"] == expected_eviction

    # Two simultaneous starts serialize and never commit more than two active rows.
    reset_probe_election(runner)
    initial_token = os.urandom(32)
    initial = start_session(initial_token)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE admin_session
                SET created_at = clock_timestamp() - interval '1 minute'
                WHERE id = %s;
                """,
                (initial["session_id"],),
            )

    barrier = threading.Barrier(2)
    results = []
    errors = []

    def concurrent_start():
        try:
            barrier.wait()
            results.append(start_session(os.urandom(32)))
        except Exception as exc:
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=concurrent_start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads), "Concurrent starts did not finish"
    assert errors == [], f"Concurrent starts failed: {errors}"
    assert len(results) == 2

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM admin_session WHERE state = 'active';")
            assert cur.fetchone()[0] == 2
            cur.execute("SELECT state FROM admin_session WHERE token_hash = %s;", (initial_token,))
            assert cur.fetchone()[0] == "ended"
            cur.execute("SELECT count(*) FROM admin_session WHERE actor <> 'chairman';")
            assert cur.fetchone()[0] == 0

    return "First two sessions coexist; third evicts only (created_at,id) oldest; concurrent starts leave exactly two chairman sessions"


def probe_28_mutation_to_audit_matrix(runner: ProbeRunner) -> str:
    """Probe 28: Administrative mutation audit matrix.
    Every successful mutation writes exactly its required append-only action;
    rejected mutations write no success action.
    """
    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)

    def count_actions(action_name: str) -> int:
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM admin_action WHERE action = %s;", (action_name,))
                return cur.fetchone()[0]

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            # 1. settings: admin_set_settings
            c0 = count_actions("settings")
            # Rejection: independent grace is not a setting -> invalid_settings, no action
            cur.execute("SELECT admin_set_settings(%s, '{\"grace_minutes\": 5}'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_settings"
            assert count_actions("settings") == c0
            # Success: the session window (grace follows it)
            cur.execute("SELECT admin_set_settings(%s, '{\"session_minutes\": 15}'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("settings") == c0 + 1

            # 2. schedule: admin_set_schedule
            c0 = count_actions("schedule")
            # Rejection: invalid window -> invalid_schedule, no action
            cur.execute("SELECT admin_set_schedule(%s, clock_timestamp() + interval '1 hour', 0);", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_schedule"
            assert count_actions("schedule") == c0
            # Success:
            cur.execute("SELECT admin_set_schedule(%s, clock_timestamp() + interval '2 hours', 480);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("schedule") == c0 + 1

            # 3. update_ballot: admin_upsert_ballot
            c0 = count_actions("update_ballot")
            # Rejection: empty positions -> invalid_ballot, no action
            cur.execute("SELECT admin_upsert_ballot(%s, '[]'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_ballot"
            assert count_actions("update_ballot") == c0
            # Success:
            cur.execute("""
                SELECT admin_upsert_ballot(%s, '[
                    {
                        "title": "Faculty President",
                        "display_order": 1,
                        "choices": [
                            {"label": "Candidate 1", "display_order": 1},
                            {"label": "Candidate 2", "display_order": 2}
                        ]
                    }
                ]'::jsonb);
            """, (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("update_ballot") == c0 + 1

            # 4. import_roster: admin_import_roster
            c0 = count_actions("import_roster")
            # Rejection: empty matric -> invalid_rows, no action
            cur.execute("SELECT admin_import_roster(%s, '[{\"matric_number\": \"\", \"name\": \"Synthetic X\"}]'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_rows"
            assert count_actions("import_roster") == c0
            # Success:
            cur.execute("SELECT admin_import_roster(%s, '[{\"matric_number\": \"VEC/AUDIT/01\", \"name\": \"Synthetic Audit One\"}]'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("import_roster") == c0 + 1

            # 5. freeze_ballot: admin_freeze_ballot
            c0 = count_actions("freeze_ballot")
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("freeze_ballot") == c0 + 1
            # Rejection: already frozen -> no duplicate action
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_frozen"
            assert count_actions("freeze_ballot") == c0 + 1

            # 6. freeze_roster: admin_freeze_roster
            c0 = count_actions("freeze_roster")
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("freeze_roster") == c0 + 1
            # Rejection: already frozen -> no duplicate action
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_frozen"
            assert count_actions("freeze_roster") == c0 + 1

            # 7. add_voter: admin_add_voter
            c0 = count_actions("add_voter")
            # Rejection: duplicate matric -> no action
            cur.execute("SELECT admin_add_voter(%s, 'VEC/AUDIT/01', 'aud1@example.edu', 'Senate Approval 1');", (token,))
            assert cur.fetchone()[0]["status"] == "duplicate_matric"
            assert count_actions("add_voter") == c0
            # Success:
            cur.execute("SELECT admin_add_voter(%s, 'VEC/AUDIT/02', 'aud2@example.edu', 'Senate Approval 2');", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("add_voter") == c0 + 1

            # 12. open: admin_open_election
            # Set opens_at in the past so opening gate passes
            with psycopg.connect(runner.owner_url, autocommit=True) as o_conn:
                with o_conn.cursor() as o_cur:
                    o_cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")

            c0 = count_actions("open")
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("open") == c0 + 1
            # Rejection: already open -> not_draft, no duplicate action
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"
            assert count_actions("open") == c0 + 1

            # 13. extend: admin_extend_election
            c0 = count_actions("extend")
            # Rejection: new close before current close -> invalid_new_closes_at, no action
            cur.execute("SELECT admin_extend_election(%s, clock_timestamp() - interval '1 hour', 'Invalid');", (token,))
            assert cur.fetchone()[0]["status"] == "invalid_new_closes_at"
            assert count_actions("extend") == c0
            # Success:
            cur.execute("SELECT admin_extend_election(%s, clock_timestamp() + interval '12 hours', 'Power outage extension');", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            assert count_actions("extend") == c0 + 1

    # 14. close: close_election via close_role (or admin_close_election via admin_app)
    # Certification before close is rejected (not_closed) and writes no action.
    certify_before_close = count_actions("certify_results")
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "not_closed"
    assert count_actions("certify_results") == certify_before_close == 0

    c0 = count_actions("close")
    # First test rejection: closing before published_closes_at + grace
    close_conn_url = runner.close_url or runner.admin_url
    with psycopg.connect(close_conn_url, autocommit=True) as c_conn:
        with c_conn.cursor() as c_cur:
            c_cur.execute("SELECT close_election('scheduler');")
            assert c_cur.fetchone()[0]["status"] == "too_early"
            assert count_actions("close") == c0

    # Advance time to allow close: set voting.setting_write = 'extend' locally
    with psycopg.connect(runner.owner_url, autocommit=True) as o_conn:
        with o_conn.cursor() as o_cur:
            o_cur.execute("SET voting.setting_write = 'extend';")
            o_cur.execute("UPDATE election SET closes_at = clock_timestamp() - interval '25 minutes', published_closes_at = clock_timestamp() - interval '25 minutes';")

    with psycopg.connect(close_conn_url, autocommit=True) as c_conn:
        with c_conn.cursor() as c_cur:
            c_cur.execute("SELECT close_election('scheduler');")
            assert c_cur.fetchone()[0]["status"] == "ok"
            assert count_actions("close") == c0 + 1

    # 15. certify_results: exactly one action on success, none on rejection.
    # Certification runs inside uncommitted transactions so permanent snapshots (append-only,
    # deletable by no role) do not lock the fixture. The admin_app call proves the real role
    # may certify; the schema_owner transaction can read admin_action to count the action.
    with psycopg.connect(runner.admin_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT certify_results(%s);", (token,))
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            conn.rollback()

    with psycopg.connect(runner.owner_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'certify_results';")
            before = cur.fetchone()[0]
            assert before == certify_before_close, (before, certify_before_close)
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'certify_results';")
            assert cur.fetchone()[0] == before + 1
            # A second certification is rejected and writes no further action.
            cur.execute("SELECT certify_results(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "already_certified"
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'certify_results';")
            assert cur.fetchone()[0] == before + 1
            conn.rollback()

    # 16. logout: admin_end_session
    c0 = count_actions("logout")
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_end_session(%s);", (token,))
            assert count_actions("logout") == c0 + 1

    return "Every successful active mutation writes exactly its required append-only action; rejected mutations write no success action"


def probe_35_draft_timing_and_close(runner: ProbeRunner) -> str:
    """Probe 35: draft timing configuration, T and T plus session boundaries, extension-only live changes,
    database-clock authority, and a close that waits for an in-flight vote.

    Time is never supplied by the caller. Boundary scenarios move T relative to the database clock
    (owner fixture through the extend write path, with voter sessions back-dated so they were issued before T)
    and then call the real functions, which read clock_timestamp() themselves.
    """
    import threading
    import time

    total_window, session_window = 47, 11  # deliberately not the 480/20 defaults
    session_seconds = session_window * 60

    def parse(value):
        return datetime.fromisoformat(value)

    def pos_choice_payload(ballot):
        return [{"position_id": p["id"], "choice_id": p["choices"][0]["id"]} for p in ballot["positions"]]

    # At the scheduled boundary, the election remains draft until the real Open call
    # and that call starts the full configured duration.
    reset_probe_election(runner)
    boundary_token = start_probe_admin(runner, step_up=True)
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (boundary_token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (boundary_token,))
            assert cur.fetchone()[0]["status"] == "ok"
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE election SET scheduled_opens_at = clock_timestamp(), window_minutes = %s "
                "RETURNING scheduled_opens_at;",
                (total_window,),
            )
            boundary_scheduled = cur.fetchone()[0]
            cur.execute("SELECT status FROM election;")
            assert cur.fetchone()[0] == "draft", "nothing may open the election automatically"
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (boundary_token,))
            boundary_opened = cur.fetchone()[0]
    assert boundary_opened["status"] == "ok"
    boundary_actual = parse(boundary_opened["opens_at"])
    assert boundary_actual >= boundary_scheduled
    assert boundary_actual - boundary_scheduled < timedelta(seconds=5)
    assert parse(boundary_opened["closes_at"]) == boundary_actual + timedelta(minutes=total_window)

    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)

    # ---- 1. Non-default configuration by the stepped-up chairman while draft; grace derived -------------
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '2 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, %s);", (token, opens, total_window))
            scheduled_result = cur.fetchone()[0]
            assert scheduled_result["status"] == "ok"
            assert "scheduled_closes_at" not in scheduled_result
            assert "automatic_close_at" not in scheduled_result
            cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token, json.dumps({"session_minutes": session_window})))
            configured = cur.fetchone()[0]
            assert configured["status"] == "ok" and configured["settings"]["grace_minutes"] == session_window

            cur.execute("SELECT admin_get_settings(%s);", (token,))
            settings = cur.fetchone()[0]
            cur.execute("SELECT admin_status(%s);", (token,))
            status = cur.fetchone()[0]
            cur.execute("SELECT public_election_info();")
            public = cur.fetchone()[0]
            for label, info in (("admin_get_settings", settings), ("admin_status", status), ("public_election_info", public)):
                assert info["window_minutes"] == total_window, label
                assert info["session_minutes"] == session_window and info["grace_minutes"] == session_window, label
                assert "scheduled_closes_at" not in info, label
                assert info.get("closes_at") is None, label
                assert info.get("automatic_close_at") is None, label

    # ---- 2. Database-clock authority: no caller-supplied time, no transaction-start clock ---------------
    timing_functions = (
        "voter_login", "voter_ballot", "cast_vote", "internal_close_election",
        "close_election", "admin_close_election", "admin_open_election", "admin_extend_election",
    )
    clock_deciders = (
        "voter_login", "voter_ballot", "cast_vote", "internal_close_election",
        "admin_open_election", "admin_extend_election",
    )
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.proname, p.prosrc, pg_get_function_arguments(p.oid)
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = 'public' AND p.proname = ANY(%s);
                """,
                (list(timing_functions),),
            )
            found = {name: (src, args) for name, src, args in cur.fetchall()}
    assert set(found) == set(timing_functions), set(timing_functions) - set(found)
    for name, (src, args) in found.items():
        assert not re.search(r"\b(now\s*\(|current_timestamp|transaction_timestamp|statement_timestamp|localtimestamp)", src, re.I), (
            f"{name} reads a transaction-start clock"
        )
        assert not re.search(r"\bp_(now|time|clock|current)\w*", args), f"{name} accepts a caller-supplied time: {args}"
        if name != "admin_extend_election":  # the extension argument is the requested new T, not the current time
            assert "timestamp" not in args, f"{name} takes a timestamp argument: {args}"
    for name in clock_deciders:
        assert "clock_timestamp()" in found[name][0], f"{name} does not read the database clock"

    timing_acl = {
        "trg_election_state_guard()": set(),
        "admin_set_schedule(bytea,timestamp with time zone,integer)": {"admin_app"},
        "admin_open_election(bytea)": {"admin_app"},
        "admin_extend_election(bytea,timestamp with time zone,text)": {"admin_app"},
        "public_election_info()": {"voter_app", "admin_app"},
        "admin_status(bytea)": {"admin_app"},
        "admin_get_settings(bytea)": {"admin_app"},
        "internal_compute_reconciliation(uuid)": set(),
    }
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for signature, allowed in timing_acl.items():
                cur.execute(
                    "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = to_regprocedure(%s);",
                    (signature,),
                )
                assert cur.fetchone() == (True, ["search_path=pg_catalog, public, pg_temp"]), signature
                for role in ("public", "voter_app", "admin_app", "reporting", "close_role"):
                    cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (role, signature))
                    assert cur.fetchone()[0] is (role in allowed), (signature, role)

    # ---- 3. Freeze, open through the real function, and check the published values ---------------------
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '30 minutes';")
            cur.execute(
                "SELECT scheduled_opens_at, status, ballot_hash, internal_ballot_hash(id), "
                "(SELECT count(*) FROM position), (SELECT count(*) FROM choice), "
                "(SELECT count(*) FROM selection), "
                "(SELECT jsonb_agg(jsonb_build_array(version, sha256) ORDER BY version) FROM schema_migrations) "
                "FROM election;"
            )
            scheduled, state_before_open, *integrity_before = cur.fetchone()
            assert state_before_open == "draft", "a past schedule opened without the admin action"
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            opened = cur.fetchone()[0]
    assert opened["status"] == "ok"
    actual_opens = parse(opened["opens_at"])
    t_closes = parse(opened["closes_at"])
    assert actual_opens - scheduled >= timedelta(minutes=30)
    assert t_closes == actual_opens + timedelta(minutes=total_window)
    assert t_closes != scheduled + timedelta(minutes=total_window)
    assert parse(opened["automatic_close_at"]) == t_closes + timedelta(minutes=session_window)

    # ---- 4. After open only the authenticated extension path changes the live values -------------------
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for statement in (
                "UPDATE election SET session_minutes = 5;",
                "UPDATE election SET window_minutes = 90;",
                "UPDATE election SET scheduled_opens_at = scheduled_opens_at + interval '1 hour';",
                "UPDATE election SET closes_at = closes_at + interval '1 hour';",
                "UPDATE election SET published_closes_at = published_closes_at + interval '1 hour';",
            ):
                try:
                    cur.execute(statement)
                except psycopg.errors.RaiseException:
                    pass
                else:
                    raise AssertionError(f"Live timing value changed outside the extension path: {statement}")
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_schedule(%s, clock_timestamp() + interval '3 hours', 60);", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"
            cur.execute("SELECT admin_set_settings(%s, '{\"session_minutes\": 5}'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"
            # Extension: only later, only with a reason.
            cur.execute("SELECT admin_extend_election(%s, %s, 'same');", (token, t_closes))
            assert cur.fetchone()[0]["status"] == "invalid_new_closes_at"
            cur.execute("SELECT admin_extend_election(%s, %s, 'earlier');", (token, t_closes - timedelta(minutes=1)))
            assert cur.fetchone()[0]["status"] == "invalid_new_closes_at"
            new_closes = t_closes + timedelta(minutes=5)
            cur.execute("SELECT admin_extend_election(%s, %s, '   ');", (token, new_closes))
            assert cur.fetchone()[0]["status"] == "reason_required"
            cur.execute("SELECT admin_extend_election(%s, %s, 'probe 35 extension');", (token, new_closes))
            extended = cur.fetchone()[0]
    assert extended["status"] == "ok" and parse(extended["closes_at"]) == new_closes
    assert extended["window_minutes"] == total_window + 5
    assert parse(extended["automatic_close_at"]) == new_closes + timedelta(minutes=session_window)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT closes_at, published_closes_at, window_minutes, published_window_minutes, "
                "session_minutes, grace_minutes FROM election;"
            )
            assert cur.fetchone() == (
                new_closes, new_closes, total_window + 5, total_window + 5, session_window, session_window,
            )
            cur.execute("SELECT actor, details FROM admin_action WHERE action = 'extend';")
            actor, details = cur.fetchone()
            assert actor == "chairman" and details["reason"] == "probe 35 extension"
            assert details["timing_rule"] == "actual_open"
            assert parse(details["new_automatic_close_at"]) == new_closes + timedelta(minutes=session_window)
            cur.execute(
                "SELECT ballot_hash, internal_ballot_hash(id), "
                "(SELECT count(*) FROM position), (SELECT count(*) FROM choice), "
                "(SELECT count(*) FROM selection), "
                "(SELECT jsonb_agg(jsonb_build_array(version, sha256) ORDER BY version) FROM schema_migrations) "
                "FROM election;"
            )
            assert list(cur.fetchone()) == integrity_before, "timing changed ballot or migration fingerprints"
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 7;")
            matrics = [row[0] for row in cur.fetchall()]
    v1, v2, v3, v4, v5, v6, v7 = matrics

    # An extension that starts before T but waits on the election row until after
    # T must be refused. Ordering is proved by the observed lock wait.
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.setting_write = 'extend';")
            cur.execute(
                "WITH t AS (SELECT clock_timestamp() + interval '5 seconds' AS c) "
                "UPDATE election SET closes_at = t.c, published_closes_at = t.c FROM t;"
            )

    extension_outcome = {}
    extension_started = threading.Event()

    def blocked_extension():
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid();")
                extension_outcome["pid"] = cur.fetchone()[0]
                extension_started.set()
                cur.execute(
                    "SELECT admin_extend_election(%s, clock_timestamp() + interval '1 hour', "
                    "'blocked past T');",
                    (token,),
                )
                extension_outcome["result"] = cur.fetchone()[0]

    extension_thread = threading.Thread(target=blocked_extension)
    with psycopg.connect(runner.owner_url) as holder:
        with psycopg.connect(runner.owner_url, autocommit=True) as watcher:
            with holder.cursor() as cur:
                cur.execute("SELECT pg_backend_pid();")
                holder_pid = cur.fetchone()[0]
                cur.execute("SELECT id FROM election FOR UPDATE;")
            extension_thread.start()
            assert extension_started.wait(15), "blocked extension did not connect"
            _race_wait_blocked(watcher, extension_outcome["pid"], holder_pid)
            with watcher.cursor() as cur:
                cur.execute("SELECT clock_timestamp() < closes_at FROM election;")
                assert cur.fetchone()[0], "extension was not observed blocked before T"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with watcher.cursor() as cur:
                    cur.execute("SELECT clock_timestamp() >= closes_at FROM election;")
                    if cur.fetchone()[0]:
                        break
                threading.Event().wait(0.02)
            else:
                raise AssertionError("database clock did not reach T while extension was blocked")
            holder.commit()
    extension_thread.join(timeout=15)
    assert not extension_thread.is_alive(), "blocked extension did not finish"
    assert extension_outcome["result"]["status"] == "too_late", extension_outcome
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM admin_action "
                "WHERE action = 'extend' AND details->>'reason' = 'blocked past T';"
            )
            assert cur.fetchone()[0] == 0, "a post-T extension wrote an action"
            cur.execute("SET voting.setting_write = 'extend';")
            cur.execute(
                "WITH t AS (SELECT clock_timestamp() + interval '30 seconds' AS c) "
                "UPDATE election SET closes_at = t.c, published_closes_at = t.c FROM t;"
            )

    # ---- 5. Boundaries around T and T plus the session window, on the database clock -----------------
    def move_t(seconds_from_now):
        """Fixture: place T relative to the database clock (the extend write path), as the clock itself cannot be run."""
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.setting_write = 'extend';")
                cur.execute(
                    """
                    WITH t AS (SELECT clock_timestamp() + make_interval(secs => %s) AS c)
                    UPDATE election SET closes_at = t.c, published_closes_at = t.c FROM t;
                    """,
                    (seconds_from_now,),
                )

    def login(matric):
        session_hash = os.urandom(32)
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, session_hash))
                return cur.fetchone()[0]["status"], session_hash

    def ballot_status(session_hash):
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_ballot(%s);", (session_hash,))
                return cur.fetchone()[0]

    def cast(session_hash, payload):
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT cast_vote(%s, %s::jsonb);", (session_hash, json.dumps(payload)))
                return cur.fetchone()[0]

    def counts():
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM selection;")
                rows = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM voter WHERE has_voted;")
                return rows, cur.fetchone()[0]

    # Sessions issued before T for the voters who will act after T, then back-dated to before every moved T.
    sessions = {}
    for matric in (v1, v2, v3, v4, v7):
        status_, sessions[matric] = login(matric)
        assert status_ == "ok"
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE voter_session SET issued_at = clock_timestamp() - interval '90 minutes';")
    positions = len(ballot_status(sessions[v1])["positions"])
    assert positions == 3
    payload = pos_choice_payload(ballot_status(sessions[v1]))

    # Just before T: login, ballot and vote all work.
    move_t(+30)
    status_, _ = login(v5)
    assert status_ == "ok"
    assert cast(sessions[v1], payload) == "ok"
    assert counts() == (positions, 1)

    # Just after T: no new login and no extension, but a session issued before T still votes.
    move_t(-1)
    status_, _ = login(v6)
    assert status_ == "polls_closed"
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_extend_election(%s, clock_timestamp() + interval '1 hour', 'too late');", (token,))
            assert cur.fetchone()[0]["status"] == "too_late"
    assert ballot_status(sessions[v2])["status"] == "ok"
    assert cast(sessions[v2], payload) == "ok"
    assert counts() == (2 * positions, 2)

    # Three seconds inside T plus the session window: the vote still lands, but the close is not yet due.
    move_t(-session_seconds + 3)
    assert ballot_status(sessions[v3])["status"] == "ok"
    assert cast(sessions[v3], payload) == "ok"
    with psycopg.connect(runner.close_url or runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "too_early"
    assert counts() == (3 * positions, 3)

    # Three seconds past T plus the session window: ballot and vote are refused and nothing is written.
    move_t(-session_seconds - 3)
    assert ballot_status(sessions[v4])["status"] == "polls_closed"
    assert cast(sessions[v4], payload) == "polls_closed"
    assert counts() == (3 * positions, 3)

    # ---- 6. The close waits for an in-flight vote, and no ballot lands after it ----------------------
    move_t(-session_seconds + 6)
    holder = {}
    results = {}

    def run_call(key, url, sql, args):
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_backend_pid();")
                results[key + "_pid"] = cur.fetchone()[0]
                results[key + "_started"].set()
                cur.execute(sql, args)
                results[key] = cur.fetchone()[0]
                results[key + "_done"] = time.monotonic()

    def wait_until(condition, what, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for {what}")

    def is_blocked(pid):
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted;", (pid,))
                return cur.fetchone()[0] > 0

    holder_conn = psycopg.connect(runner.owner_url, autocommit=False)
    threads = []
    try:
        with holder_conn.cursor() as hold:
            hold.execute("SELECT id FROM voter WHERE matric_number = %s FOR UPDATE;", (v7,))

        results["cast_started"] = threading.Event()
        cast_thread = threading.Thread(
            target=run_call,
            args=("cast", runner.voter_url, "SELECT cast_vote(%s, %s::jsonb);", (sessions[v7], json.dumps(payload))),
        )
        threads.append(cast_thread)
        cast_thread.start()
        assert results["cast_started"].wait(10)
        wait_until(lambda: is_blocked(results["cast_pid"]), "the in-flight vote to block on its voter row")

        def clock_past_close_due():
            with psycopg.connect(runner.owner_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT clock_timestamp() >= closes_at + make_interval(mins => session_minutes) FROM election;")
                    return cur.fetchone()[0]

        wait_until(clock_past_close_due, "the database clock to pass T plus the session window")

        results["close_started"] = threading.Event()
        close_thread = threading.Thread(
            target=run_call,
            args=("close", runner.close_url or runner.admin_url, "SELECT close_election('scheduler');", ()),
        )
        threads.append(close_thread)
        close_thread.start()
        assert results["close_started"].wait(10)
        wait_until(lambda: is_blocked(results["close_pid"]), "the close to block behind the in-flight vote")

        # Both are blocked: nothing has committed and the election is still open.
        assert counts() == (3 * positions, 3)
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM election;")
                assert cur.fetchone()[0] == "open"
        with holder_conn.cursor() as hold:
            hold.execute("SELECT clock_timestamp();")
            released_at = hold.fetchone()[0]
        holder_conn.commit()
    finally:
        holder_conn.close()
        for thread in threads:
            thread.join(timeout=20)

    assert results["cast"] == "ok", results.get("cast")
    assert results["close"]["status"] == "ok", results.get("close")
    assert results["cast_done"] <= results["close_done"] + 0.5
    assert parse(results["close"]["closed_at"]) >= released_at, "the close completed before the in-flight vote was released"
    assert counts() == (4 * positions, 4), "the in-flight vote did not land before the close"

    # No ballot lands after the close.
    assert cast(sessions[v4], payload) == "polls_closed"
    assert counts() == (4 * positions, 4)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == ("closed", session_window, session_window)
            cur.execute("SELECT actor FROM admin_action WHERE action = 'close';")
            assert cur.fetchall() == [("scheduler",)]

    return (
        "On-time and 30-minute-late manual opens each received the full configured window; draft read models "
        "published no close estimate; extension used actual opens_at; exact function ACL/search_path and ballot/"
        "migration fingerprints held; a lock-blocked extension was refused after T; T and T plus session boundaries "
        "used the database clock; close waited for an in-flight vote"
    )


def probe_56_actual_open_reconciliation_cutover(runner: ProbeRunner) -> str:
    """Probe 56: reconciliation applies the timing rule in force when Open committed."""
    migration = "0057_actual_open_window.sql"
    assert runner.close_url, (
        "Probe 56 requires a close_role connection (runner.close_url / PROBE_CLOSE_URL); "
        "admin_app cannot execute close_election"
    )

    # Historical fixture: Open happened 30 minutes late while the old function
    # still stored schedule + window. Close runs through the current real role.
    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT applied_at FROM schema_migrations WHERE version = %s;", (migration,))
            cutover = cur.fetchone()[0]
            assert cutover is not None
            cur.execute("ALTER TABLE election DISABLE TRIGGER trg_election_state;")
            cur.execute(
                """
                WITH timing AS (
                    SELECT %s::timestamptz - interval '3 hours' AS scheduled_opens_at
                )
                UPDATE election e
                SET status = 'open',
                    scheduled_opens_at = t.scheduled_opens_at,
                    opens_at = t.scheduled_opens_at + interval '30 minutes',
                    window_minutes = 120,
                    closes_at = t.scheduled_opens_at + interval '120 minutes',
                    published_at = t.scheduled_opens_at + interval '30 minutes',
                    published_closes_at = t.scheduled_opens_at + interval '120 minutes',
                    published_window_minutes = 120,
                    roster_frozen = true,
                    frozen_at = t.scheduled_opens_at - interval '1 minute',
                    initial_voter_count = (SELECT count(*) FROM voter),
                    voter_count = (SELECT count(*) FROM voter),
                    roster_hash = internal_roster_hash(),
                    ballot_frozen = true,
                    frozen_ballot_at = t.scheduled_opens_at + interval '29 minutes',
                    ballot_hash = internal_ballot_hash(e.id)
                FROM timing t;
                """,
                (cutover,),
            )
            cur.execute(
                """
                INSERT INTO admin_action (actor, action, details, created_at)
                SELECT 'chairman', 'open', jsonb_build_object(
                           'opens_at', opens_at,
                           'closes_at', closes_at,
                           'window_minutes', window_minutes
                       ), opens_at
                FROM election;
                """
            )
            cur.execute("ALTER TABLE election ENABLE TRIGGER trg_election_state;")

    with psycopg.connect(runner.close_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT close_election('scheduler');")
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT to_jsonb(e),
                       opens_at - scheduled_opens_at,
                       closes_at = scheduled_opens_at + make_interval(mins => window_minutes),
                       closes_at = opens_at + make_interval(mins => window_minutes),
                       closed_at >= %s
                FROM election e;
                """,
                (cutover,),
            )
            legacy_before, opened_late_by, old_rule, new_rule, closed_after_cutover = cur.fetchone()
            assert opened_late_by == timedelta(minutes=30)
            assert (old_rule, new_rule, closed_after_cutover) == (True, False, True)
            cur.execute("SELECT internal_compute_reconciliation(id) FROM election;")
            legacy_reconciliation = cur.fetchone()[0]
            assert legacy_reconciliation["published_window_equals_close"] is True
            assert legacy_reconciliation["discrepancy_count"] == 0
            assert legacy_reconciliation["discrepancies"] == []
            cur.execute("SELECT details ? 'timing_rule' FROM admin_action WHERE action = 'open';")
            assert cur.fetchone()[0] is False
            cur.execute("SELECT to_jsonb(election) FROM election;")
            assert cur.fetchone()[0] == legacy_before, "reconciliation rewrote the legacy election row"
            cur.execute(
                """
                INSERT INTO admin_action (actor, action, details)
                VALUES ('chairman', 'extend', '{"timing_rule":"actual_open"}'::jsonb);
                """
            )
            cur.execute("SELECT internal_compute_reconciliation(id) FROM election;")
            marked_extension = cur.fetchone()[0]
            assert marked_extension["published_window_equals_close"] is False
            assert marked_extension["discrepancies"] == ["published_window_equals_close"]

    # A real late Open after 0057 cannot fall back to the scheduled-opening rule.
    # Give it the old scheduled-based close while keeping the configured window intact.
    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '30 minutes';")
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (token,))
            assert cur.fetchone()[0]["status"] == "ok"
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.opens_at >= m.applied_at
                FROM election e JOIN schema_migrations m ON m.version = %s;
                """,
                (migration,),
            )
            assert cur.fetchone()[0] is True
            cur.execute("SELECT details->>'timing_rule' FROM admin_action WHERE action = 'open';")
            assert cur.fetchone()[0] == "actual_open"
            cur.execute("SET voting.setting_write = 'extend';")
            cur.execute(
                """
                UPDATE election
                SET closes_at = scheduled_opens_at + make_interval(mins => window_minutes),
                    published_closes_at = scheduled_opens_at + make_interval(mins => window_minutes);
                """
            )
            cur.execute(
                """
                SELECT opens_at - scheduled_opens_at,
                       closes_at = scheduled_opens_at + make_interval(mins => window_minutes),
                       closes_at = opens_at + make_interval(mins => window_minutes)
                FROM election;
                """
            )
            opened_late_by, scheduled_rule, actual_rule = cur.fetchone()
            assert opened_late_by >= timedelta(minutes=30)
            assert (scheduled_rule, actual_rule) == (True, False)
            cur.execute(
                """
                UPDATE election
                SET status = 'closed',
                    closed_at = closes_at + make_interval(mins => session_minutes),
                    roster_additions_hash = internal_roster_additions_hash();
                """
            )
            cur.execute("SELECT to_jsonb(election) FROM election;")
            new_rule_before = cur.fetchone()[0]
            cur.execute("SELECT internal_compute_reconciliation(id) FROM election;")
            new_rule_reconciliation = cur.fetchone()[0]
            assert new_rule_reconciliation["published_window_equals_close"] is False, (
                "marked post-0057 scheduled-based close was accepted"
            )
            assert new_rule_reconciliation["discrepancy_count"] == 1
            assert new_rule_reconciliation["discrepancies"] == ["published_window_equals_close"]
            cur.execute("SELECT to_jsonb(election) FROM election;")
            assert cur.fetchone()[0] == new_rule_before, "reconciliation rewrote the post-0057 election row"

    return (
        "An unmarked 30-minute-late pre-0057 Open action closed after the cutover with no discrepancy and no "
        "stored-value change; marking a new extension made scheduled arithmetic fail; a marked post-0057 opening "
        "with a scheduled-based close reported published_window_equals_close"
    )


def probe_57_open_gate_and_concurrency(runner: ProbeRunner) -> str:
    """Probe 57: early Open is write-free and concurrent Open calls serialize once."""
    import threading

    reset_probe_election(runner)
    first_token = start_probe_admin(runner, step_up=True)
    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_freeze_roster(%s);", (first_token,))
            assert cur.fetchone()[0]["status"] == "ok"
            cur.execute("SELECT admin_freeze_ballot(%s);", (first_token,))
            assert cur.fetchone()[0]["status"] == "ok"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT to_jsonb(e),
                       (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM admin_action WHERE action = 'open'),
                       (SELECT count(*) FROM security_event)
                FROM election e;
                """
            )
            before_early = cur.fetchone()
            cur.execute("SELECT scheduled_opens_at > clock_timestamp() FROM election;")
            assert cur.fetchone()[0] is True

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_open_election(%s);", (first_token,))
            early = cur.fetchone()[0]
    assert early["status"] == "not_open_yet"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT to_jsonb(e),
                       (SELECT count(*) FROM admin_action),
                       (SELECT count(*) FROM admin_action WHERE action = 'open'),
                       (SELECT count(*) FROM security_event)
                FROM election e;
                """
            )
            assert cur.fetchone() == before_early, "early Open changed election or audit state"

    second_token = start_probe_admin(runner, step_up=True)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")

    barrier = threading.Barrier(3)
    outcomes = {}
    pids = {}

    def press_open(label, token):
        try:
            with psycopg.connect(runner.admin_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid();")
                    pids[label] = cur.fetchone()[0]
                    barrier.wait(timeout=15)
                    cur.execute("SELECT admin_open_election(%s);", (token,))
                    outcomes[label] = cur.fetchone()[0]
        except BaseException as exc:  # surfaced in the main probe thread
            outcomes[label] = exc

    threads = [
        threading.Thread(target=press_open, args=("first", first_token)),
        threading.Thread(target=press_open, args=("second", second_token)),
    ]
    try:
        with psycopg.connect(runner.owner_url) as holder:
            with holder.cursor() as cur:
                cur.execute("SELECT pg_backend_pid();")
                holder_pid = cur.fetchone()[0]
                cur.execute("SELECT id FROM election FOR UPDATE;")
            for thread in threads:
                thread.start()
            barrier.wait(timeout=15)
            assert len(set(pids.values())) == 2, pids
            with psycopg.connect(runner.owner_url, autocommit=True) as watcher:
                blocking_pids = set()
                for pid in pids.values():
                    blockers = _race_wait_blocked(watcher, pid)
                    blocking_pids.update(blockers)
                    assert set(blockers) <= {holder_pid, *pids.values()}, (pid, blockers)
                assert holder_pid in blocking_pids, (holder_pid, blocking_pids)
            holder.commit()
    finally:
        for thread in threads:
            thread.join(timeout=15)

    assert all(not thread.is_alive() for thread in threads), "an Open call did not finish"
    assert all(not isinstance(result, BaseException) for result in outcomes.values()), outcomes
    assert sorted(result["status"] for result in outcomes.values()) == ["not_draft", "ok"], outcomes
    success = next(result for result in outcomes.values() if result["status"] == "ok")

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT status, opens_at, closes_at, published_at, published_closes_at,
                       window_minutes, published_window_minutes
                FROM election;
                """
            )
            status, opens_at, closes_at, published_at, published_closes, window, published_window = cur.fetchone()
            assert status == "open"
            assert opens_at == datetime.fromisoformat(success["opens_at"])
            assert closes_at == datetime.fromisoformat(success["closes_at"])
            assert published_at == opens_at and published_closes == closes_at
            assert published_window == window == success["window_minutes"]
            cur.execute("SELECT count(*) FROM admin_action WHERE action = 'open';")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT details FROM admin_action WHERE action = 'open';")
            details = cur.fetchone()[0]
            assert datetime.fromisoformat(details["opens_at"]) == opens_at
            assert datetime.fromisoformat(details["closes_at"]) == closes_at
            assert details["timing_rule"] == "actual_open"
            assert details["window_minutes"] == window
            cur.execute("SELECT count(*) FROM election WHERE status = 'open' AND opens_at IS NOT NULL;")
            assert cur.fetchone()[0] == 1

    return (
        "Open before the scheduled time returned not_open_yet with identical election and audit state; two "
        "independent simultaneous Open calls were observed lock-blocked, then produced one ok, one not_draft "
        "and exactly one matching stored opening and audit action"
    )


def probe_58_voter_timeout_and_stale_login(runner: ProbeRunner) -> str:
    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number DESC LIMIT 1;")
            matric = cur.fetchone()[0]

    app = _probe_app(runner)
    client = app.test_client()
    login, token = _probe_voter_login(app, client, matric)
    assert login.status_code == 303 and token, (login.status_code, token)
    with client.session_transaction() as sess:
        expiry = sess.get("voter_expires_at")
    assert expiry, "login did not keep the server-provided session expiry"

    ballot = client.get("/ballot")
    assert ballot.status_code == 200
    assert f'data-expires-at="{expiry}"' in ballot.text
    assert "About 2 minutes left. Send your vote." in ballot.text
    assert "/static/ballot-timer.js" in ballot.text
    assert "<script>" not in ballot.text

    script = client.get("/static/ballot-timer.js")
    assert script.status_code == 200
    assert b'window.location.replace("/?reason=expired")' in script.data
    assert b"warningSeconds = 120" in script.data

    stale_client = app.test_client()
    stale = stale_client.post("/login", data={"csrf_token": "stale-token", "matric_number": matric})
    assert stale.status_code == 400
    assert "This page was out of date. Enter your matric number again." in stale.text
    assert "Voter Login" in stale.text and 'name="csrf_token"' in stale.text
    assert matric not in stale.text

    with client.session_transaction() as sess:
        sess["voter_expires_at"] = "2000-01-01T00:00:00+00:00"
    client.set_cookie("v_session", "not-a-real-session-token")
    expired = client.get("/ballot", follow_redirects=True)
    assert expired.status_code == 200
    assert "Your time ran out. Log in again." in expired.text
    assert "Voter Login" in expired.text and matric not in expired.text
    again = client.get("/")
    assert "Your time ran out. Log in again." not in again.text

    return (
        "Login kept the absolute server expiry; the ballot rendered the timer and two-minute warning from it; "
        "a stale login form returned a plain message with a usable form; an expired session returned the "
        "timeout notice once"
    )


def probe_36_candidate_picture_validation_serving_and_hash(runner: ProbeRunner) -> str:
    """Probe 36: picture validation, same-origin serving, served-byte digest and ballot-hash binding.

    Drives the real admin and voter routes against an isolated temporary static folder. The
    operator-preloaded files here are real WebPs; refused cases are missing, oversized, non-WebP,
    remote or traversal paths, a symlink out of the static root and a digest mismatch.
    """
    from urllib.parse import urlparse
    from app import candidate_images
    from app.security import hash_token

    reset_probe_election(runner)
    digest_a = hashlib.sha256(_PROBE_WEBP_A).hexdigest()
    digest_b = hashlib.sha256(_PROBE_WEBP_B).hexdigest()
    assert digest_a != digest_b
    path_a = f"candidates/{digest_a}.webp"
    path_b = f"candidates/{digest_b}.webp"

    work = tempfile.mkdtemp(prefix="probe36_")
    try:
        static = Path(work) / "static"
        (static / "candidates").mkdir(parents=True)

        def place(data: bytes, name: str = None) -> str:
            name = name or hashlib.sha256(data).hexdigest()
            (static / "candidates" / f"{name}.webp").write_bytes(data)
            return f"candidates/{name}.webp"

        cfg = Config(
            secret_key=b"01234567890123456789012345678901",
            database_url_voter=runner.voter_url,
            database_url_admin=runner.admin_url,
            election_timezone="Africa/Lagos",
            max_pool_conn=2,
            min_pool_conn=1,
        )
        app = create_app(cfg)
        app.static_folder = str(static)
        client = app.test_client()

        raw_admin = os.urandom(16).hex()
        admin_hash = hash_token(raw_admin)
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_start_session(%s);", (admin_hash,))
                assert cur.fetchone()[0]["status"] == "ok"
                cur.execute("SELECT admin_step_up(%s);", (admin_hash,))
                assert cur.fetchone()[0] == "ok"
        client.set_cookie("a_session", raw_admin, path="/admin")

        def post_ballot(image_path, image_sha):
            ballot = [{"title": "Chair", "display_order": 1, "choices": [
                {"label": "Candidate A", "display_order": 1, "image_path": image_path, "image_sha256": image_sha},
                {"label": "Candidate B", "display_order": 2},
            ]}]
            csrf = app.csrf_manager.generate_token(f"admin_ballot_{admin_hash.hex()}")
            return client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": json.dumps(ballot)})

        def owner_scalar(sql, params=()):
            with psycopg.connect(runner.owner_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    return cur.fetchone()[0]

        # 1. Refused references: the route rejects them and the database stores no picture.
        outside = Path(work) / "outside.webp"
        outside.write_bytes(_PROBE_WEBP_A)
        escape_name = "e" * 64
        (static / "candidates" / f"{escape_name}.webp").symlink_to(outside)
        oversized = _padded_webp(_PROBE_WEBP_A, 100 * 1024 + 2)
        png_like = b"\x89PNG\r\n\x1a\n" + b"\x00" * 120
        refused = {
            "missing": ((f"candidates/{'a' * 64}.webp", "a" * 64), "missing_file"),
            "oversized": ((place(oversized), hashlib.sha256(oversized).hexdigest()), "too_large"),
            "non_webp": ((place(png_like), hashlib.sha256(png_like).hexdigest()), "not_webp"),
            "remote": ((f"https://cdn.example.com/{digest_a}.webp", digest_a), "bad_path"),
            "protocol_relative": ((f"//cdn.example.com/{digest_a}.webp", digest_a), "bad_path"),
            "traversal": ((f"../{digest_a}.webp", digest_a), "bad_path"),
            "wrong_extension": ((f"candidates/{digest_a}.png", digest_a), "bad_path"),
            "outside_root": ((f"candidates/{escape_name}.webp", escape_name), "outside_static_root"),
            "digest_mismatch": ((place(_PROBE_WEBP_B, name=digest_a), digest_a), "digest_mismatch"),
        }
        for label, ((image_path, image_sha), reason) in refused.items():
            res = post_ballot(image_path, image_sha)
            body = res.get_data(as_text=True)
            assert res.status_code == 200 and "Not saved: Picture check failed" in body, (
                f"{label}: not rejected ({res.status_code})"
            )
            assert f"Chair / Candidate A: {candidate_images.plain_reason(reason)}" in body, f"{label}: expected {reason}"
            assert owner_scalar("SELECT count(*) FROM choice WHERE image_path IS NOT NULL;") == 0, (
                f"{label}: a picture reference was stored"
            )

        # The database independently refuses malformed metadata if the app check were bypassed.
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                for bad in (
                    {"image_path": f"https://cdn.example.com/{digest_a}.webp", "image_sha256": digest_a},
                    {"image_path": path_a, "image_sha256": digest_b},
                    {"image_path": path_a},
                    {"image_sha256": digest_a},
                ):
                    ballot = [{"title": "Chair", "display_order": 1, "choices": [
                        {"label": "Candidate A", "display_order": 1, **bad}]}]
                    cur.execute("SELECT admin_upsert_ballot(%s, %s::jsonb);", (admin_hash, json.dumps(ballot)))
                    assert cur.fetchone()[0]["status"] == "invalid_ballot", bad
        assert owner_scalar("SELECT count(*) FROM choice WHERE image_path IS NOT NULL;") == 0

        # 2. A vetted picture is accepted through the route. With the position and choice IDs held
        #    fixed (re-saving a ballot regenerates them), only the image columns then change: each
        #    change must change the ballot hash, and the database hash must equal the recomputation.
        place(_PROBE_WEBP_A)
        place(_PROBE_WEBP_B)
        res = post_ballot(path_a, digest_a)
        assert res.status_code == 303, f"vetted picture not accepted ({res.status_code})"
        hashes = {}
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                for label, (image_path, image_sha) in {
                    "a": (path_a, digest_a), "b": (path_b, digest_b), "none": (None, None),
                    "a_again": (path_a, digest_a),
                }.items():
                    cur.execute(
                        "UPDATE choice SET image_path = %s, image_sha256 = %s WHERE label = 'Candidate A';",
                        (image_path, image_sha),
                    )
                    cur.execute("SELECT internal_ballot_hash((SELECT id FROM election));")
                    stored = cur.fetchone()[0]
                    assert stored == _canonical_ballot_hash(cur), (
                        f"{label}: database hash differs from canonical recomputation"
                    )
                    hashes[label] = stored
        assert hashes["a"] == hashes["a_again"], "same ids and digest must give the same hash"
        assert len({hashes["a"], hashes["b"], hashes["none"]}) == 3, "digest does not change the ballot hash"

        # 3. Freeze and open through the real routes; the recorded hash binds the digest.
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT admin_freeze_roster(%s);", (admin_hash,))
                assert cur.fetchone()[0]["status"] == "ok"
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE election SET scheduled_opens_at = clock_timestamp() - interval '1 minute';")
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{admin_hash.hex()}")
        frozen = client.post("/admin/ballot/freeze", data={"csrf_token": csrf, "confirm_freeze": "yes"})
        assert frozen.status_code == 303, f"freeze failed ({frozen.status_code})"
        # A file changed after the save blocks opening, and restoring it clears the block.
        (static / path_a).write_bytes(_PROBE_WEBP_B)
        csrf = app.csrf_manager.generate_token(f"admin_election_{admin_hash.hex()}")
        blocked = client.post("/admin/election/open", data={"csrf_token": csrf, "confirm_open": "yes"})
        assert "Not opened: Picture check failed" in blocked.get_data(as_text=True)
        assert owner_scalar("SELECT status FROM election;") == "draft"
        (static / path_a).write_bytes(_PROBE_WEBP_A)
        csrf = app.csrf_manager.generate_token(f"admin_election_{admin_hash.hex()}")
        opened = client.post("/admin/election/open", data={"csrf_token": csrf, "confirm_open": "yes"})
        assert "Election opened " in opened.get_data(as_text=True)
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT ballot_hash FROM election;")
                recorded = cur.fetchone()[0]
                assert recorded == _canonical_ballot_hash(cur) == hashes["a"]
                cur.execute("SELECT image_path, image_sha256 FROM choice WHERE image_path IS NOT NULL;")
                assert cur.fetchall() == [(path_a, digest_a)]
                cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
                matric = cur.fetchone()[0]

        # 4. The voter ballot shows exactly the one vetted picture, same origin, and the served
        #    bytes hash to the database digest.
        first = client.get("/")
        login_cookie = [c for c in first.headers.getlist("Set-Cookie") if "login_csrf=" in c][0] \
            .split(";")[0].split("=")[1]
        login = client.post("/login", data={
            "csrf_token": app.csrf_manager.generate_token(f"login_form_{login_cookie}"),
            "matric_number": matric,
        })
        assert login.status_code == 303
        session_cookie = [c for c in login.headers.getlist("Set-Cookie") if c.startswith("v_session=")][0] \
            .split(";")[0].split("=", 1)[1]
        client.set_cookie("v_session", session_cookie)

        page = client.get("/ballot")
        assert page.status_code == 200
        assert "no-store" in page.headers.get("Cache-Control", "")
        assert _parse_csp(page.headers.get("Content-Security-Policy", "")).get("img-src") == ["'self'"]
        sources = _HTMLImgFinder.find(page.get_data(as_text=True))
        assert sources == [f"/static/{path_a}"], f"unexpected pictures on the ballot: {sources}"
        parsed = urlparse(sources[0])
        assert not parsed.scheme and not parsed.netloc, "picture is not same-origin"

        served = client.get(sources[0])
        assert served.status_code == 200
        assert served.headers.get("Content-Type", "").startswith("image/webp")
        served_digest = hashlib.sha256(served.data).hexdigest()
        db_digest = owner_scalar("SELECT image_sha256 FROM choice WHERE image_path IS NOT NULL;")
        assert served_digest == db_digest == digest_a, "served bytes do not match the database digest"
        assert db_digest in json.dumps(
            candidate_images.validate_image(path_a, db_digest, static).__dict__
        )
        assert len(served.data) <= candidate_images.MAX_IMAGE_BYTES
        dims = candidate_images.webp_dimensions(served.data)
        assert dims is not None, "served bytes are not a WebP"

        # 5. A file replaced or removed after open is simply not shown: no broken or remote image.
        (static / path_a).write_bytes(_PROBE_WEBP_B)
        assert _HTMLImgFinder.find(client.get("/ballot").get_data(as_text=True)) == []
        (static / path_a).unlink()
        assert _HTMLImgFinder.find(client.get("/ballot").get_data(as_text=True)) == []
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return (
        f"{len(refused)} bad references refused with no stored picture; vetted picture served same-origin "
        f"with bytes matching digest {digest_a[:12]}... and bound into the ballot hash; "
        f"dimensions {dims[0]}x{dims[1]} px recorded for operator confirmation"
    )


def probe_41_draft_admin_window_audit_and_freeze(runner: ProbeRunner) -> str:
    """Probe 41: draft-admin timing configuration is audited, derives grace, and freezes at open."""
    reset_probe_election(runner)
    token = start_probe_admin(runner, step_up=True)
    no_step_up_token = start_probe_admin(runner, step_up=False)

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT window_minutes, session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (480, 20, 20)
            # No owner official-window function remains, and grace cannot be written at all.
            cur.execute("SELECT to_regprocedure('owner_configure_official_window(timestamptz,integer,integer)');")
            assert cur.fetchone()[0] is None
            cur.execute(
                "SELECT is_generated FROM information_schema.columns "
                "WHERE table_name = 'election' AND column_name = 'grace_minutes';"
            )
            assert cur.fetchone()[0] == "ALWAYS"
            try:
                cur.execute("UPDATE election SET grace_minutes = 5;")
            except psycopg.errors.GeneratedAlways:
                pass
            else:
                raise AssertionError("grace_minutes was written independently by the owner")

    # Configuration needs the admin role and a stepped-up session.
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            for fn in ("admin_set_schedule(bytea, timestamptz, integer)", "admin_set_settings(bytea, jsonb)"):
                cur.execute("SELECT has_function_privilege('reporting', %s, 'EXECUTE');", (fn,))
                assert cur.fetchone()[0] is False, f"reporting can execute {fn}"
    for url in (runner.voter_url,):
        with psycopg.connect(url, autocommit=True) as conn:
            with conn.cursor() as cur:
                for call in (
                    "SELECT admin_set_schedule('\\x00'::bytea, clock_timestamp() + interval '2 hours', 120);",
                    "SELECT admin_set_settings('\\x00'::bytea, '{\"session_minutes\": 10}'::jsonb);",
                ):
                    try:
                        cur.execute(call)
                    except psycopg.errors.InsufficientPrivilege:
                        pass
                    else:
                        raise AssertionError(f"Role at {url} could execute {call}")

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp() + interval '2 hours';")
            opens = cur.fetchone()[0]
            cur.execute("SELECT admin_set_schedule(%s, %s, 120);", (no_step_up_token, opens))
            assert cur.fetchone()[0]["status"] == "step_up_required"
            cur.execute("SELECT admin_set_settings(%s, '{\"session_minutes\": 10}'::jsonb);", (no_step_up_token,))
            assert cur.fetchone()[0]["status"] == "step_up_required"

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM admin_action WHERE action IN ('schedule', 'settings');")
            assert cur.fetchone()[0] == 0, "a refused call wrote an action"

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_schedule(%s, %s, 120);", (token, opens))
            scheduled = cur.fetchone()[0]
            assert scheduled["status"] == "ok"
            assert "scheduled_closes_at" not in scheduled
            assert "automatic_close_at" not in scheduled
            cur.execute("SELECT admin_set_settings(%s, '{\"session_minutes\": 10}'::jsonb);", (token,))
            settings = cur.fetchone()[0]
            assert settings["status"] == "ok"
            assert settings["settings"]["session_minutes"] == 10 and settings["settings"]["grace_minutes"] == 10

            # An independent grace is refused, whatever its name.
            for key in ("grace_minutes", "official_grace_minutes"):
                cur.execute("SELECT admin_set_settings(%s, %s::jsonb);", (token, json.dumps({key: 15})))
                assert cur.fetchone()[0]["status"] == "invalid_settings"

            cur.execute("SELECT public_election_info();")
            public_info = cur.fetchone()[0]
            assert public_info["window_minutes"] == 120 and public_info["grace_minutes"] == 10
            cur.execute("SELECT admin_status(%s);", (token,))
            status_info = cur.fetchone()[0]
            assert status_info["window_minutes"] == 120 and status_info["grace_minutes"] == 10
            cur.execute("SELECT admin_get_settings(%s);", (token,))
            settings_info = cur.fetchone()[0]
            for label, info in (("public", public_info), ("status", status_info), ("settings", settings_info)):
                assert "scheduled_closes_at" not in info, label
                assert info.get("closes_at") is None, label
                assert info.get("automatic_close_at") is None, label

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT actor, action, details FROM admin_action WHERE action IN ('schedule', 'settings') ORDER BY action;")
            rows = cur.fetchall()
            assert [(r[0], r[1]) for r in rows] == [("chairman", "schedule"), ("chairman", "settings")]
            assert rows[0][2]["old"]["window_minutes"] == 480 and rows[0][2]["new"]["window_minutes"] == 120
            assert rows[1][2]["old"]["session_minutes"] == 20 and rows[1][2]["new"]["session_minutes"] == 10
            assert rows[1][2]["new"]["grace_minutes"] == 10

    # Opening freezes the values: the chairman paths refuse and direct writes raise.
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur, window_minutes=120)
            for statement in (
                "UPDATE election SET session_minutes = 5;",
                "UPDATE election SET window_minutes = 90;",
                "UPDATE election SET scheduled_opens_at = scheduled_opens_at + interval '1 hour';",
            ):
                try:
                    cur.execute(statement)
                except psycopg.errors.RaiseException:
                    pass
                else:
                    raise AssertionError(f"Frozen timing value changed after open: {statement}")
            cur.execute("SELECT session_minutes, grace_minutes FROM election;")
            assert cur.fetchone() == (10, 10)

    with psycopg.connect(runner.admin_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT admin_set_schedule(%s, clock_timestamp() + interval '3 hours', 60);", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"
            cur.execute("SELECT admin_set_settings(%s, '{\"session_minutes\": 5}'::jsonb);", (token,))
            assert cur.fetchone()[0]["status"] == "not_draft"

    return "Draft-admin configuration audited as chairman, grace derived and unwritable, values frozen at open"

# ---------------------------------------------------------------------------
# T205: voter/public page count scanning (Probe 19) and /vote hardening (Probe 38)
# ---------------------------------------------------------------------------

# The three roster-verification rows on GET /verify are the sole count exception (FR-024/FR-025).
VERIFY_ROSTER_COUNT_LABELS = (
    "Registered voters at freeze:",
    "Registered voters now:",
    "Additions authorised after freeze:",
)

# A count is a number tied to voters, ballots, votes, candidates, positions, a percentage, or an "x of y".
_COUNT_PATTERNS = (
    re.compile(r"\b(?:registered|voters?|ballots?|votes?|turnout|voted|candidates?|positions?|additions?)\b"
               r"[^:=<>\d]{0,40}[:=]\s*\d+\b(?!\.?[0-9a-f])", re.I),  # whole numbers only: a hex hash is not a count
    re.compile(r"\d+(?:\.\d+)?\s*(?:%|percent\b)", re.I),
    # (?!20\d\d\b) skips calendar years such as the "Student Election 2026" page header.
    re.compile(r"\b(?!20\d\d\b)\d+\s+(?:votes?|voters?|ballots?|candidates?|positions?|registered|cast)\b", re.I),
    re.compile(r"\b(?!20\d\d\b)\d+\s+of\s+\d+\b", re.I),
)
# Raw-markup leaks that are not visible text (hidden fields, inline JSON, attributes).
_RAW_COUNT_PATTERN = re.compile(r"turnout_percent|\"(?:registered|voted)\"\s*:\s*\d|data-(?:registered|voted|turnout)", re.I)


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _visible_text(html: str) -> str:
    parser = _VisibleText()
    parser.feed(html)
    return " ".join(" ".join(parser.parts).split())


def _strip_verify_roster_rows(html: str) -> str:
    for label in VERIFY_ROSTER_COUNT_LABELS:
        row = re.compile(
            r"<tr>\s*<th[^>]*>\s*" + re.escape(label) + r"\s*</th>\s*<td>.*?</td>\s*</tr>",
            re.S,
        )
        html = row.sub("", html)
    return html


def find_count_leaks(html: str, *, verify_page: bool = False) -> list:
    """Return every count-like token found in a voter/public page; /verify keeps only its roster rows."""
    if verify_page:
        html = _strip_verify_roster_rows(html)
    leaks = []
    text = _visible_text(html)
    for pattern in _COUNT_PATTERNS:
        leaks.extend(m.group(0) for m in pattern.finditer(text))
    leaks.extend(m.group(0) for m in _RAW_COUNT_PATTERN.finditer(html))
    return leaks


def find_choice_leaks(html: str, labels, ids) -> list:
    """Return seeded choice labels, choice IDs or choice form fields found in a page."""
    found = [f"label:{label}" for label in labels if label in html]
    found.extend(f"id:{cid}" for cid in ids if cid in html)
    if re.search(r"name=[\"']choice_", html):
        found.append("choice form field")
    return found


def _probe_app(runner: ProbeRunner):
    cfg = Config(
        secret_key=b"01234567890123456789012345678901",
        database_url_voter=runner.voter_url,
        database_url_admin=runner.admin_url,
        election_timezone="Africa/Lagos",
        max_pool_conn=2,
        min_pool_conn=1,
    )
    return create_app(cfg)


def _probe_voter_login(app, client, matric: str):
    """Log a voter in through the real routes; return (response, raw session token or None)."""
    first = client.get("/")
    cookies = [c for c in first.headers.getlist("Set-Cookie") if "login_csrf=" in c]
    csrf_cookie = cookies[0].split(";")[0].split("=")[1] if cookies else client.get_cookie("login_csrf").value
    csrf = app.csrf_manager.generate_token(f"login_form_{csrf_cookie}")
    client.set_cookie("login_csrf", csrf_cookie)
    resp = client.post("/login", data={"csrf_token": csrf, "matric_number": matric})
    session_cookies = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("v_session=")]
    token = None
    if session_cookies and "Max-Age=0" not in session_cookies[0] and "Expires=Thu, 01 Jan 1970" not in session_cookies[0]:
        token = session_cookies[0].split(";")[0].split("=", 1)[1]
        if token:
            client.set_cookie("v_session", token)
    return resp, token


def _probe_valid_form(app, runner: ProbeRunner, token: str) -> dict:
    from app.security import hash_token

    token_hash = hash_token(token)
    with psycopg.connect(runner.voter_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_ballot(%s);", (token_hash,))
            ballot = cur.fetchone()[0]
    assert ballot["status"] == "ok", ballot["status"]
    form = {"csrf_token": app.csrf_manager.generate_token(token_hash.hex())}
    for pos in ballot["positions"]:
        form[f"choice_{pos['id']}"] = pos["choices"][0]["id"]
    return form


def probe_19_voter_public_pages_count_free(runner: ProbeRunner) -> str:
    """Probe 19: while the election is open, no voter/public page shows a voted, turnout, position or candidate count."""
    from app.security import hash_token

    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 2;")
            matric_one, matric_two = [r[0] for r in cur.fetchall()]

    # The scanner must flag every seeded count form, spare clean pages and spare only the /verify roster rows.
    seeded_leaks = (
        "<p>Registered Voters: 50</p>", "<p>Ballots Cast: 2</p>", "<p>Turnout: 4.0%</p>",
        "<p>4 percent turnout</p>", "<p>2 votes recorded</p>", "<p>3 candidates</p>", "<p>1 of 3</p>",
        "<p>6 positions</p>", "<p>Student Election 2026 Vote Recorded 2 votes</p>", "<div data-voted=\"2\"></div>", "<script>var t={\"turnout_percent\": 4.0};</script>",
    )
    for markup in seeded_leaks:
        assert find_count_leaks(f"<html><body>{markup}</body></html>"), f"Scanner missed seeded leak {markup}"
    assert not find_count_leaks("<html><body><h1>Student Election 2026</h1><h2>Vote Recorded</h2><script>var n = 5 votes;</script></body></html>")
    assert not find_count_leaks("<p>Ballot hash: <code>0a1b2c3d</code></p><p>Roster hash: 9f8e7d</p>")
    roster_row = "<table><tr><th scope=\"row\">Registered voters now:</th><td>50</td></tr></table>"
    assert not find_count_leaks(roster_row, verify_page=True), "Roster row must be the /verify exception"
    assert find_count_leaks(roster_row), "Roster row must be flagged on every other page"
    other_row = "<table><tr><th scope=\"row\">Ballots cast now:</th><td>2</td></tr></table>"
    assert find_count_leaks(other_row, verify_page=True), "Only the three roster rows may be exempt on /verify"

    app = _probe_app(runner)
    pages = []  # (label, path, html, is_verify)

    def inspect(label, resp, path, verify_page=False):
        pages.append((label, path, resp.get_data(as_text=True), verify_page))

    anon = app.test_client()
    inspect("login form", anon.get("/"), "/")
    bad, _ = _probe_voter_login(app, anon, "UNKNOWN/0000")
    assert bad.status_code == 200
    inspect("failed login", bad, "/login")
    for path in ("/closed", "/not-open", "/verify"):
        resp = anon.get(path)
        assert resp.status_code == 200, (path, resp.status_code)
        inspect(f"anonymous {path}", resp, path, verify_page=(path == "/verify"))
    inspect("anonymous /already-voted", anon.get("/already-voted"), "/already-voted")
    health = anon.get("/health")
    inspect("health", health, "/health")
    # T064: /healthz is a voter-blueprint route, so the coverage guard below requires it to be inspected.
    healthz = anon.get("/healthz")
    assert healthz.status_code == 200 and healthz.get_data(as_text=True) == "ok", healthz.status_code
    inspect("healthz", healthz, "/healthz")

    # First voter: ballot, an invalid submission that re-renders the ballot, a valid vote and confirmation.
    voter_one = app.test_client()
    login, token_one = _probe_voter_login(app, voter_one, matric_one)
    assert login.status_code == 303 and token_one, "Voter one could not log in"
    ballot = voter_one.get("/ballot")
    assert ballot.status_code == 200
    inspect("ballot", ballot, "/ballot")
    form = _probe_valid_form(app, runner, token_one)
    # T171: the server-rendered review step is a voter page and must be count-free too.
    review = voter_one.post("/review", data=form)
    assert review.status_code == 200 and b"review-item" in review.data
    inspect("review", review, "/review")
    partial = dict(form)
    partial.pop(next(k for k in partial if k.startswith("choice_")))
    invalid = voter_one.post("/vote", data=partial)
    assert invalid.status_code == 200 and b"Each position needs one candidate" in invalid.data
    inspect("invalid ballot re-render", invalid, "/vote")
    cast = voter_one.post("/vote", data=form)
    assert cast.status_code == 303, cast.status_code
    done_one = voter_one.get("/done")
    assert done_one.status_code == 200
    inspect("confirmation", done_one, "/done")

    # Second voter votes so the stored voted count is 2 and the stored turnout is not zero.
    voter_two = app.test_client()
    login_two, token_two = _probe_voter_login(app, voter_two, matric_two)
    assert login_two.status_code == 303 and token_two
    assert voter_two.post("/vote", data=_probe_valid_form(app, runner, token_two)).status_code == 303

    inspect("confirmation after second vote", voter_one.get("/done"), "/done")
    logout_form = {"csrf_token": app.csrf_manager.generate_token(hash_token(token_two).hex())}
    logout = voter_two.post("/logout", data=logout_form)
    assert logout.status_code == 303, logout.status_code
    inspect("logout", logout, "/logout")
    relogin, _ = _probe_voter_login(app, app.test_client(), matric_one)
    assert relogin.status_code == 200 and b"Your vote is already recorded" in relogin.data
    inspect("already-voted login", relogin, "/login")
    retry = voter_one.post("/vote", data=form)
    assert retry.status_code == 200 and b"Vote Already Recorded" in retry.data
    inspect("already-voted resubmit", retry, "/vote")
    inspect("verify while open", anon.get("/verify"), "/verify", verify_page=True)
    # T223/T224: /results is a voter route. While polls are open a voting session gets the
    # redirect to login, with no count; the authenticated results page is Probe 34's subject.
    results_open = voter_one.get("/results")
    assert results_open.status_code == 303, results_open.status_code
    inspect("results while open (redirect)", results_open, "/results")

    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FILTER (WHERE has_voted), count(*) FROM voter;")
            voted, registered = cur.fetchone()
            cur.execute("SELECT status, initial_voter_count, voter_count FROM election;")
            status, initial_count, current_count = cur.fetchone()
    assert status == "open", status
    assert (voted, registered) == (2, 50), (voted, registered)  # The counts exist, so their absence is meaningful.

    # Every voter-facing GET route must have been inspected, so a new page cannot slip past this probe.
    voter_rules = {r.rule for r in app.url_map.iter_rules() if r.endpoint.startswith("voter.")}
    inspected = {path for _, path, _, _ in pages}
    assert voter_rules <= inspected, f"Voter routes never inspected: {sorted(voter_rules - inspected)}"
    assert len(pages) >= 12, len(pages)

    for label, path, html, verify_page in pages:
        leaks = find_count_leaks(html, verify_page=verify_page)
        assert not leaks, f"{label} ({path}) exposes counts: {leaks}"

    # The roster rows on /verify are the exception and carry only the roster-freeze figures.
    verify_html = next(h for l, p, h, v in pages if l == "verify while open")
    visible = _visible_text(verify_html)
    for label, expected in zip(
        VERIFY_ROSTER_COUNT_LABELS,
        (initial_count, current_count, current_count - initial_count),
    ):
        assert re.search(re.escape(label) + r"\s*" + str(expected) + r"\b", visible), (label, expected)

    return f"{len(pages)} voter/public pages inspected while open with {voted} of {registered} voted: no voted, turnout, position or candidate count; /verify roster rows are the only counts"


def probe_38_vote_post_only_csrf_and_secrecy(runner: ProbeRunner) -> str:
    """Probe 38: /vote is POST-only, missing/invalid CSRF writes nothing, confirmation pages omit choices and IDs."""
    reset_probe_election(runner)
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 1;")
            matric = cur.fetchone()[0]
            cur.execute("SELECT id::text, label FROM choice ORDER BY label;")
            choices = cur.fetchall()
    choice_ids = [c[0] for c in choices]
    choice_labels = [c[1] for c in choices]
    assert len(choices) >= 6 and all(choice_labels), choices

    def snapshot():
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM selection;")
                selections = cur.fetchone()[0]
                cur.execute("SELECT count(*) FILTER (WHERE has_voted) FROM voter;")
                voted = cur.fetchone()[0]
                cur.execute("SELECT state, count(*) FROM voter_session GROUP BY state ORDER BY state;")
                states = cur.fetchall()
        return selections, voted, states

    # The choice-leak scanner must flag a seeded label, a seeded ID and a choice form field.
    assert find_choice_leaks(f"<p>{choice_labels[0]}</p>", choice_labels, choice_ids)
    assert find_choice_leaks(f"<p>{choice_ids[0]}</p>", choice_labels, choice_ids)
    assert find_choice_leaks('<input name="choice_1">', choice_labels, choice_ids)
    assert not find_choice_leaks("<p>Vote Recorded</p>", choice_labels, choice_ids)

    # T239: the voter's registry name is shown only on their own ballot, review and confirmation
    # pages. A distinctive synthetic name makes any other appearance unmistakable.
    with psycopg.connect(runner.owner_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM voter WHERE matric_number = %s;", (matric,))
            seeded_name = cur.fetchone()[0]
    log_path = Path(os.environ["PROBE_PG_LOG"]) if os.environ.get("PROBE_PG_LOG") else None
    log_offset = log_path.stat().st_size if log_path and log_path.is_file() else None
    name_pages = []

    def assert_name_absent(label, resp):
        blob = resp.get_data(as_text=True) + " ".join(f"{k}: {v}" for k, v in resp.headers.items()) \
            + str(resp.location or "")
        for needle in (seeded_name, "Voting as"):
            assert needle not in blob, f"{label} exposes {needle!r}"
        name_pages.append(label)

    app = _probe_app(runner)
    client = app.test_client()
    login, token = _probe_voter_login(app, client, matric)
    assert login.status_code == 303 and token
    assert_name_absent("login redirect", login)
    from app.security import hash_token

    form = _probe_valid_form(app, runner, token)
    # Own pages show the exact name once: ballot and the server-rendered review.
    ballot_html = client.get("/ballot").get_data(as_text=True)
    assert ballot_html.count(f"Voting as <strong>{seeded_name}</strong>") == 1, "ballot banner"
    review_html = client.post("/review", data=form).get_data(as_text=True)
    assert review_html.count(f"Voting as <strong>{seeded_name}</strong>") == 1, "review banner"
    # Pages outside the voting path stay nameless for this signed-in voter.
    for path in ("/verify", "/closed", "/not-open", "/no-such-page"):
        assert_name_absent(f"GET {path}", client.get(path))
    assert_name_absent("login failure", _probe_voter_login(app, app.test_client(), "NOPE/0000/0000")[0])
    before = snapshot()
    assert before[0] == 0 and before[1] == 0, before

    # POST-only: every other method is refused and nothing is written.
    for method in ("get", "put", "patch", "delete"):
        resp = getattr(client, method)("/vote")
        # FR-013 requires POST-only submission; Flask refuses other methods on a POST-only
        # route with 405 and the catch-all handler (T247) must keep that status.
        assert resp.status_code == 405, (method, resp.status_code)
        assert "POST" in resp.headers.get("Allow", ""), (method, resp.headers.get("Allow"))
        assert b"csrf_token" not in resp.data, method
    assert snapshot() == before

    # No session: redirected to the login page, nothing written.
    no_session = app.test_client().post("/vote", data=form)
    assert no_session.status_code == 303 and no_session.headers["Location"].endswith("/"), no_session.status_code
    assert snapshot() == before

    # Missing, invalid, wrong-session and wrong-context CSRF tokens are refused with no write.
    choice_fields = {k: v for k, v in form.items() if k != "csrf_token"}
    bad_tokens = {
        "missing": None,
        "empty": "",
        "garbage": "not-a-token",
        "other session": app.csrf_manager.generate_token(hash_token("another-session-token").hex()),
        "login form context": app.csrf_manager.generate_token("login_form_abc"),
    }
    for name, bad in bad_tokens.items():
        data = dict(choice_fields)
        if bad is not None:
            data["csrf_token"] = bad
        resp = client.post("/vote", data=data)
        assert resp.status_code == 400, (name, resp.status_code)
        assert snapshot() == before, f"CSRF case '{name}' changed stored state"
    session_state = dict(before[2])
    assert session_state.get("active") == 1, before

    # A valid submission writes exactly one selection per position and nothing else changes shape.
    cast = client.post("/vote", data=form)
    assert cast.status_code == 303 and cast.headers["Location"].endswith("/done"), cast.status_code
    after = snapshot()
    assert after[0] == len(choice_fields) and after[1] == 1, after

    # Confirmation and already-voted pages: no seeded choice, choice ID, choice field or count.
    # /already-voted clears the session cookie, so it is requested after the cookie-bound pages.
    pages = [
        ("confirmation", client.get("/done"), "/done"),
        ("already-voted resubmit", client.post("/vote", data=form), "/vote"),
        ("already-voted page", client.get("/already-voted"), "/already-voted"),
    ]
    relogin, _ = _probe_voter_login(app, app.test_client(), matric)
    assert relogin.status_code == 200 and b"Your vote is already recorded" in relogin.data
    pages.append(("already-voted login", relogin, "/login"))
    for label, resp, path in pages:
        assert resp.status_code == 200, (label, resp.status_code)
        html = resp.get_data(as_text=True)
        if label == "confirmation":
            assert html.count(f"Voting as <strong>{seeded_name}</strong>") == 1, "confirmation banner"
        else:
            assert_name_absent(label, resp)
        leaks = find_choice_leaks(html, choice_labels, choice_ids)
        assert not leaks, f"{label} ({path}) exposes choices: {leaks}"
        counts = find_count_leaks(html)
        assert not counts, f"{label} ({path}) exposes counts: {counts}"
    assert snapshot() == after, "Reading confirmation pages changed stored state"

    # The PostgreSQL log written during this probe never holds the name (nor the matric number).
    if log_offset is not None:
        with open(log_path, "r", errors="ignore") as f:
            f.seek(log_offset)
            new_log = f.read()
        assert seeded_name not in new_log and matric not in new_log, "server log holds the voter name or matric"
        log_note = "; the PostgreSQL log written meanwhile holds neither name nor matric"
    else:
        log_note = "; PROBE_PG_LOG unset, so the log scan was NOT VERIFIED"

    return "/vote is POST-only; 5 CSRF failure modes and a missing session wrote nothing; confirmation and already-voted pages omit all seeded choices, choice IDs and counts; the voter name appears only in the banner of the own ballot, review and confirmation pages, never on " + ", ".join(name_pages) + log_note



# ---------------------------------------------------------------------------
# Probe 37 (T225, reshaped by T228): closed results come from one committed closed state
# ---------------------------------------------------------------------------

_P37_SCRATCH = "voting_probe_snapshot"


def _p37_flatten(positions) -> dict:
    return {(p["title"], c["label"]): c["votes"] for p in positions for c in p["choices"]}


_P37_VOTE_ROW = re.compile(
    r'<span class="choice-text">([^<]*)</span>\s*<strong class="result-votes">(\d+)</strong>')
_P37_RESULT_FNS = (
    "get_tally()", "get_reconciliation()", "reporting_results()", "voter_results(bytea)",
    "admin_live_tally(bytea)", "certify_results(bytea)", "get_reconciliation_addendum(bytea)",
)


def _p37_vote_rows(html: str) -> list:
    return _P37_VOTE_ROW.findall(html)


def _p37_normalized(html: str) -> str:
    html = re.sub(r'name="csrf_token" value="[^"]*"', 'name="csrf_token" value=""', html)
    return re.sub(r'<th scope="row">Current Time:</th>\s*<td>[^<]*</td>', "", html)


def probe_37_closed_results_source_parity(runner: ProbeRunner) -> str:
    """Probe 37 (T225 snapshot half, reshaped by T228): admin and allowed matric-authenticated voter
    results are computed from the same committed closed state, not from one physical row; reporting
    has no access; only an admin session exposes pre-close candidate counts; every rendered page
    omits raw or identifying fields; and the certified-snapshot branch, the real purge and the
    pre-close refusals behave as specified.

    Permanent snapshots cannot be deleted by any role, so this probe certifies inside a throwaway
    database copied from voting_probe and drops it afterwards; voting_probe is never given a
    committed snapshot. It runs first because CREATE DATABASE ... TEMPLATE needs the template to have
    no other session."""
    from app.db import close_db_pools
    from app.security import hash_token as token_hash_of

    host = os.environ.get("PROBE_PGHOST", "/tmp")
    port = os.environ.get("PROBE_PGPORT", "5432")
    superuser = os.environ.get("PROBE_SUPERUSER", "postgres")
    assert _P37_SCRATCH not in ("voting", "voting_dev", "voting_probe")

    def url(role, database):
        return f"postgresql://{role}@localhost:{port}/{database}?host={host}"

    def run(role, sql, params=None, database=_P37_SCRATCH):
        with psycopg.connect(url(role, database), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall() if cur.description else None

    def one(role, sql, params=None, database=_P37_SCRATCH):
        return run(role, sql, params, database)[0][0]

    def hash_token(raw):
        return hashlib.sha256(raw).digest()

    def login(matric):
        raw = os.urandom(32)
        res = one("voter_app", "SELECT voter_login(%s, NULL, %s);", (matric, hash_token(raw)))
        return res, hash_token(raw)

    def results(token_hash):
        return one("voter_app", "SELECT voter_results(%s);", (token_hash,))

    def drop():
        with psycopg.connect(url(superuser, "postgres"), autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {_P37_SCRATCH} WITH (FORCE)")

    def admin_cookie_client(app):
        """A client with its own valid, stepped-up chairman session (two such are two consoles)."""
        raw = os.urandom(16).hex()
        admin_hash = token_hash_of(raw)
        assert one("admin_app", "SELECT admin_start_session(%s);", (admin_hash,))["status"] == "ok"
        assert one("admin_app", "SELECT admin_step_up(%s);", (admin_hash,)) == "ok"
        client = app.test_client()
        client.set_cookie("a_session", raw, path="/admin")
        return client, admin_hash

    before_snapshots = one("schema_owner", "SELECT count(*) FROM tally_snapshot;", database="voting_probe")
    drop()
    with psycopg.connect(url(superuser, "postgres"), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {_P37_SCRATCH} TEMPLATE voting_probe")
    app = None
    try:
        with psycopg.connect(url("schema_owner", _P37_SCRATCH), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET voting.purge_identifying_data = 'active';")
                cur.execute("""
                    DELETE FROM reconciliation_addendum;
                    TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                             security_event, admin_action, admin_session, choice, position, voter;
                    DELETE FROM election;
                """)
                with open("db/seed/test_election.sql", "r") as f:
                    cur.execute(f.read())
                cur.execute("UPDATE election SET results_audience = 'voters';")
                force_open_election(cur)
                for offset in (0, 1):
                    cur.execute("""
                        INSERT INTO selection (election_id, position_id, choice_id)
                        SELECT p.election_id, p.id,
                               (SELECT c.id FROM choice c WHERE c.position_id = p.id
                                ORDER BY c.display_order OFFSET %s LIMIT 1)
                        FROM position p;
                    """, (offset,))
                cur.execute("UPDATE voter SET has_voted = true "
                            "WHERE matric_number IN ('RUN/2026/0002', 'RUN/2026/0005');")
        roster = run("schema_owner", "SELECT matric_number, email, id::text, name FROM voter;")
        identifying = sorted({v for row in roster for v in row if v})
        # T238: 50 voters x matric, dormant email, id and name: the check below has teeth
        assert len(identifying) >= 200 and any(v.startswith("Synthetic Voter") for v in identifying)

        def assert_page_clean(label, html):
            lowered = html.lower()
            for value in identifying:
                assert value.lower() not in lowered, f"{label} exposes {value!r}"
            for word in ("abstain", "is_abstain", "selection_id", "voter_id", "token_hash"):
                assert word not in lowered, f"{label} exposes {word!r}"

        # --- Pre-close: only an admin session sees candidate counts ---------------------------
        close_db_pools()  # the application pools must target the scratch database
        app = create_app(Config(
            secret_key=b"01234567890123456789012345678901",
            database_url_voter=url("voter_app", _P37_SCRATCH),
            database_url_admin=url("admin_app", _P37_SCRATCH),
            election_timezone="Africa/Lagos", max_pool_conn=2, min_pool_conn=1,
        ))
        console_a, admin_a = admin_cookie_client(app)
        console_b, _ = admin_cookie_client(app)

        live = one("admin_app", "SELECT admin_live_tally(%s);", (admin_a,))
        assert live["status"] == "ok"
        live_votes = sorted(c["votes"] for p in live["positions"] for c in p["choices"])
        assert sum(live_votes) == 6, live_votes
        assert one("admin_app", "SELECT admin_live_tally(%s);", (hash_token(os.urandom(32)),)) == {
            "status": "invalid_session"}
        assert one("admin_app", "SELECT get_tally();")["status"] == "not_closed"
        assert one("admin_app", "SELECT get_reconciliation();")["status"] == "not_closed"
        for page in ("/admin/", "/admin/results"):
            html = console_a.get(page).data.decode()
            assert "Live tally" in html
            assert sum(int(v) for _, v in _p37_vote_rows(html)) == 6, page
            assert_page_clean(f"admin {page} (open)", html)
            assert _p37_normalized(html) == _p37_normalized(console_b.get(page).data.decode()), page

        opened, voting_hash = login("RUN/2026/0003")
        assert opened["mode"] == "voting", opened
        assert results(voting_hash) == {"status": "invalid_session"}
        planted = os.urandom(32)
        run("schema_owner", """
            INSERT INTO voter_session (voter_id, token_hash, state, mode, expires_at)
            SELECT id, %s, 'active', 'results', clock_timestamp() + interval '5 minutes'
            FROM voter WHERE matric_number = 'RUN/2026/0004';
        """, (hash_token(planted),))
        early = results(hash_token(planted))
        assert early == {"status": "not_closed"} and "positions" not in early, early
        voter_client = app.test_client()
        voter_client.set_cookie("v_session", planted.hex())
        early_page = voter_client.get("/results")
        assert early_page.status_code == 303 and not _p37_vote_rows(early_page.data.decode())
        for fn in ("admin_live_tally(bytea)", "get_tally()", "get_reconciliation()", "certify_results(bytea)",
                   "reporting_results()", "get_reconciliation_addendum(bytea)"):
            assert one("schema_owner", "SELECT has_function_privilege('voter_app', %s, 'EXECUTE');",
                       (fn,)) is False, fn

        # --- Close: admin and matric-authenticated voter payloads are identical ----------------
        run("schema_owner", "UPDATE election SET status = 'closed', "
                            "closed_at = clock_timestamp() - interval '15 days';")
        assert one("schema_owner", "SELECT count(*) FROM tally_snapshot;") == 0
        granted, results_hash = login("RUN/2026/0003")
        assert granted["mode"] == "results", granted
        live_voter = results(results_hash)
        assert live_voter["status"] == "ok" and not find_voter_results_violations(live_voter), live_voter
        admin_tally = one("admin_app", "SELECT get_tally();")
        assert admin_tally["status"] == "ok"
        # Same candidate payload from two different functions and roles, with no stored results row
        # that both could be reading (tally_snapshot is empty): both derive it from committed state.
        assert admin_tally["positions"] == live_voter["positions"]
        live_tally = _p37_flatten(live_voter["positions"])
        assert len(live_voter["positions"]) == 3 and sorted(set(live_tally.values())) == [1], live_tally
        assert admin_tally["voted"] == 2 and admin_tally["registered"] == 50

        # Reporting is dormant: it cannot log in and holds no results function.
        assert run("schema_owner", "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'reporting';") == [(False,)]
        for fn in _P37_RESULT_FNS:
            assert one("schema_owner", "SELECT has_function_privilege('reporting', %s, 'EXECUTE');",
                       (fn,)) is False, fn

        # Rendered pages: same candidate rows on the admin and voter pages, nothing identifying.
        login_client = app.test_client()
        # A different eligible matric: a second login for RUN/2026/0003 would void its first session.
        resp, token = _probe_voter_login(app, login_client, "RUN/2026/0006")
        assert resp.status_code == 303 and resp.headers["Location"] == "/results", resp.headers
        voter_html = login_client.get("/results").data.decode()
        admin_html = console_a.get("/admin/results").data.decode()
        assert "Final tally" in admin_html
        assert _p37_vote_rows(voter_html) == _p37_vote_rows(admin_html) != []
        assert [(c["label"], str(c["votes"])) for p in live_voter["positions"] for c in p["choices"]] \
            == _p37_vote_rows(voter_html)
        for label, html in (("voter /results", voter_html), ("admin /admin/", console_a.get("/admin/").data.decode()),
                            ("admin /admin/results", admin_html),
                            ("admin /admin/reconciliation", console_a.get("/admin/reconciliation").data.decode())):
            assert_page_clean(label, html)
        for forbidden in ("registered", "turnout", "percent", "reconcil", "ballots cast"):
            assert forbidden not in voter_html.lower(), forbidden
        # T238/T239: no result, reconciliation or live-tally payload carries a roster name (or any
        # other identifying value from the roster).
        for label, payload in (("get_tally", admin_tally), ("voter_results", live_voter),
                               ("admin_live_tally", one("admin_app", "SELECT admin_live_tally(%s);", (admin_a,))),
                               ("get_reconciliation", one("admin_app", "SELECT get_reconciliation();"))):
            blob = json.dumps(payload).lower()
            for value in identifying:
                assert value.lower() not in blob, f"{label} payload exposes {value!r}"
        for page in ("/admin/", "/admin/results"):
            assert _p37_normalized(console_a.get(page).data.decode()) \
                == _p37_normalized(console_b.get(page).data.decode()), page

        # --- Certify, then the snapshot branch: ballots and voted voters removed ---------------
        assert one("admin_app", "SELECT certify_results(%s);", (admin_a,))["status"] == "ok"
        attestation = one("schema_owner",
                          "SELECT payload->'review_attestation' FROM reconciliation_snapshot;")
        assert attestation["attested_by"] == "chairman" and "discrepancy_count" in attestation, attestation

        run("schema_owner", """
            SET voting.purge_identifying_data = 'active';
            DELETE FROM voter_session WHERE voter_id IN (SELECT id FROM voter WHERE has_voted);
            DELETE FROM selection;
            DELETE FROM voter WHERE has_voted;
        """)
        assert one("schema_owner", "SELECT count(*) FROM selection;") == 0
        after = results(results_hash)
        assert after == live_voter, (after, live_voter)
        assert sum(_p37_flatten(after["positions"]).values()) == 6
        assert not find_voter_results_violations(after), after
        snapshot_admin = one("admin_app", "SELECT get_tally();")
        assert snapshot_admin["positions"] == after["positions"]  # both now read the one certified row
        # T238: the permanent snapshots hold no roster name (or any other identifying value).
        snapshot_text = " ".join(r[0] for r in run(
            "schema_owner", "SELECT payload::text FROM tally_snapshot UNION ALL "
                            "SELECT payload::text FROM reconciliation_snapshot;")).lower()
        assert snapshot_text.strip()
        for value in identifying:
            assert value.lower() not in snapshot_text, f"permanent snapshot exposes {value!r}"

        # --- The real purge removes every voter and session: voter access ends, snapshot stays --
        election_id = one("schema_owner", "SELECT id FROM election;")
        purged = one("schema_owner", "SELECT purge_identifying_data(%s);", (election_id,))
        assert purged["status"] == "ok", purged
        assert results(results_hash) == {"status": "invalid_session"}
        gone, _ = login("RUN/2026/0003")
        assert gone["status"] != "ok" and "positions" not in gone, gone
        final = one("admin_app", "SELECT get_tally();")
        assert final["status"] == "ok" and _p37_flatten(final["positions"]) == live_tally
    finally:
        close_db_pools()
        drop()

    after_snapshots = one("schema_owner", "SELECT count(*) FROM tally_snapshot;", database="voting_probe")
    assert before_snapshots == after_snapshots == 0, (before_snapshots, after_snapshots)
    return ("only an admin session saw the 6 pre-close candidate votes (voters, reporting and unauthenticated callers got none); "
            "after close the admin and matric-authenticated voter payloads were identical with no stored results row; "
            "two admin consoles rendered identical pages; no rendered page carried a matric, email, voter id or Abstain; "
            "the certified snapshot served the exact tallies after ballots and voted voters were removed; the real purge "
            "ended voter access while the snapshot still served the admin tally; voting_probe received no committed snapshot")


# ---------------------------------------------------------------------------
# Probe 34 (T224): post-close, matric-authenticated voter results
# ---------------------------------------------------------------------------

_P34_POSITION_KEYS = {"position_id", "title", "display_order", "choices"}
_P34_CHOICE_KEYS = {"choice_id", "label", "image_path", "image_sha256", "display_order", "votes"}
_P34_FORBIDDEN_WORDS = re.compile(
    r"registered|voted|turnout|percent|abstain|reconcil|matric|email|voter_id|ballot_count", re.I
)
_P34_IMAGE_PATH = re.compile(r"^candidates/([0-9a-f]{64})\.webp$")


def find_voter_results_violations(payload) -> list:
    """Return every way a voter_results payload exceeds candidate counts plus same-origin images."""
    problems = []
    if not isinstance(payload, dict) or set(payload) != {"status", "positions"}:
        return [f"top-level keys {sorted(payload) if isinstance(payload, dict) else type(payload)}"]
    for position in payload["positions"]:
        if set(position) != _P34_POSITION_KEYS:
            problems.append(f"position keys {sorted(position)}")
        for choice in position.get("choices", []):
            if set(choice) != _P34_CHOICE_KEYS:
                problems.append(f"choice keys {sorted(choice)}")
            votes = choice.get("votes")
            if not isinstance(votes, int) or isinstance(votes, bool) or votes < 0:
                problems.append(f"votes {votes!r}")
            path, digest = choice.get("image_path"), choice.get("image_sha256")
            if (path is None) != (digest is None):
                problems.append("half image metadata")
            elif path is not None:
                match = _P34_IMAGE_PATH.match(path)
                if not match or match.group(1) != digest:
                    problems.append(f"image path {path!r}")
    for found in _P34_FORBIDDEN_WORDS.findall(json.dumps(payload)):
        problems.append(f"forbidden word {found!r}")
    if re.search(r"https?:|//", json.dumps(payload)):
        problems.append("remote or protocol-relative URL")
    return problems


def probe_34_voter_results_access(runner: ProbeRunner) -> str:
    """Probe 34: eligible matric + committed close + results_audience='voters' succeeds; every
    missing condition refuses; unknown input stays generic; results sessions cannot vote; the
    payload is candidate counts and same-origin images only."""
    from app.security import hash_token

    # The payload checker must flag each seeded violation and spare a clean payload.
    clean = {"status": "ok", "positions": [{"position_id": "p", "title": "T", "display_order": 1, "choices": [
        {"choice_id": "c", "label": "A", "image_path": None, "image_sha256": None, "display_order": 1, "votes": 2}]}]}
    assert not find_voter_results_violations(clean)
    for seeded in (
        {**clean, "registered": 50}, {**clean, "voted": 2},
        {"status": "ok", "positions": [{**clean["positions"][0], "turnout_percent": 4.0}]},
        {"status": "ok", "positions": [{**clean["positions"][0], "choices": [
            {**clean["positions"][0]["choices"][0], "is_abstain": False}]}]},
        {"status": "ok", "positions": [{**clean["positions"][0], "choices": [
            {**clean["positions"][0]["choices"][0], "image_path": "https://x.example/a.webp",
             "image_sha256": "a" * 64}]}]},
        {"status": "ok", "positions": [{**clean["positions"][0], "choices": [
            {**clean["positions"][0]["choices"][0], "votes": "2"}]}]},
    ):
        assert find_voter_results_violations(seeded), seeded

    digest = hashlib.sha256(_PROBE_WEBP_A).hexdigest()

    def owner(sql, params=()):
        with psycopg.connect(runner.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params or None)
                return cur.fetchall() if cur.description else None

    def db_state():
        return owner("""
            SELECT (SELECT count(*) FROM selection), (SELECT count(*) FROM voter WHERE has_voted),
                   (SELECT count(*) FROM admin_action), (SELECT count(*) FROM security_event),
                   (SELECT count(*) FROM tally_snapshot), (SELECT count(*) FROM voter_session)
        """)[0]

    def voter_call(sql, params):
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchone()[0]

    def results(token_hash):
        return voter_call("SELECT voter_results(%s);", (token_hash,))

    def normalized(resp):
        return re.sub(r'name="csrf_token" value="[^"]*"', "", resp.get_data(as_text=True))

    def plant_results_session(matric):
        raw = os.urandom(16).hex()
        owner("""
            INSERT INTO voter_session (voter_id, token_hash, state, mode, expires_at)
            SELECT id, %s, 'active', 'results', clock_timestamp() + interval '10 minutes'
            FROM voter WHERE matric_number = %s;
        """, (hash_token(raw), matric))
        return raw

    work = tempfile.mkdtemp(prefix="probe34_")
    try:
        static = Path(work) / "static"
        (static / "candidates").mkdir(parents=True)
        (static / "candidates" / f"{digest}.webp").write_bytes(_PROBE_WEBP_A)

        def scenario(audience):
            """Draft election with the audience, picture on one candidate, open, one vote cast."""
            reset_probe_election(runner)
            owner("UPDATE election SET results_audience = %s;", (audience,))
            owner("""
                UPDATE choice SET image_path = %s, image_sha256 = %s
                WHERE id = (SELECT c.id FROM choice c JOIN position p ON p.id = c.position_id
                            WHERE p.title = 'President' ORDER BY c.display_order LIMIT 1);
            """, (f"candidates/{digest}.webp", digest))
            with psycopg.connect(runner.owner_url, autocommit=True) as conn:
                with conn.cursor() as cur:
                    force_open_election(cur)
            matrics = [r[0] for r in owner("SELECT matric_number FROM voter ORDER BY matric_number LIMIT 6;")]
            app = _probe_app(runner)
            app.static_folder = str(static)
            voter_client = app.test_client()
            resp, token = _probe_voter_login(app, voter_client, matrics[0])
            assert resp.status_code == 303 and resp.headers["Location"].endswith("/ballot"), resp.status_code
            assert voter_client.post("/vote", data=_probe_valid_form(app, runner, token)).status_code == 303
            return app, matrics

        # ----- A. results_audience = 'voters' -------------------------------------------------
        app, matrics = scenario("voters")
        positions = owner("SELECT count(*) FROM position;")[0][0]
        assert db_state()[:2] == (positions, 1)

        # While open: a login is a voting session, never a results session; voter_results refuses.
        open_client = app.test_client()
        resp, voting_token = _probe_voter_login(app, open_client, matrics[1])
        assert resp.headers["Location"].endswith("/ballot")
        voting_hash = hash_token(voting_token)
        assert results(voting_hash)["status"] == "invalid_session"
        assert results(hash_token("never-issued"))["status"] == "invalid_session"
        assert voter_call("SELECT voter_results(NULL);", ())["status"] == "invalid_session"
        assert open_client.get("/results").status_code == 303
        with psycopg.connect(runner.voter_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT voter_ballot(%s);", (voting_hash,))
                ballot = cur.fetchone()[0]
        ballot_json = json.dumps([{"position_id": p["id"], "choice_id": p["choices"][0]["id"]}
                                  for p in ballot["positions"]])
        # Voters hold no turnout, voted or tally function while voting is open or later.
        owner_rows = owner("""
            SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND has_function_privilege('voter_app', p.oid, 'EXECUTE')
              AND (p.proname ILIKE '%tally%' OR p.proname ILIKE '%result%'
                   OR p.proname ILIKE '%turnout%' OR p.proname ILIKE '%reconcil%')
        """)
        assert {r[0] for r in owner_rows} == {"voter_results"}, owner_rows
        # A results-mode session planted while polls are open is refused for results, ballot and vote.
        planted_open = plant_results_session(matrics[4])
        planted_hash = hash_token(planted_open)
        before_open = db_state()
        assert results(planted_hash)["status"] == "not_closed"
        assert voter_call("SELECT voter_ballot(%s);", (planted_hash,))["status"] == "invalid_session"
        assert voter_call("SELECT cast_vote(%s, %s::jsonb);", (planted_hash, ballot_json)) == "invalid_session"
        assert db_state() == before_open, "a results-mode session changed stored state while open"
        owner("UPDATE voter_session SET state = 'void' WHERE token_hash = %s;", (planted_hash,))
        # Unknown matric while open: generic failure (reference body for the post-close comparison).
        unknown_open = _probe_voter_login(app, app.test_client(), "NOPE/0000/0000")[0]
        assert unknown_open.status_code == 200 and b"not valid" in unknown_open.data
        generic_body = normalized(unknown_open)

        owner("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")  # committed close
        sessions_after_close = db_state()[5]

        # Eligible matric, committed close, audience 'voters': results session and count-only page.
        client = app.test_client()
        resp, token = _probe_voter_login(app, client, matrics[2])
        assert resp.status_code == 303 and resp.headers["Location"].endswith("/results"), resp.status_code
        results_hash = hash_token(token)
        mode = owner("SELECT mode, state FROM voter_session WHERE token_hash = %s;", (results_hash,))
        assert mode == [("results", "active")], mode
        before_reads = db_state()
        payload = results(results_hash)
        assert payload["status"] == "ok" and not find_voter_results_violations(payload), payload
        assert sum(c["votes"] for p in payload["positions"] for c in p["choices"]) == positions
        pictured = [c for p in payload["positions"] for c in p["choices"] if c["image_path"]]
        assert len(pictured) == 1 and pictured[0]["image_sha256"] == digest
        page = client.get("/results")
        assert page.status_code == 200 and "no-store" in page.headers.get("Cache-Control", "")
        html = page.get_data(as_text=True)
        for word in ("registered", "turnout", "percent", "%", "abstain", "ballots cast", matrics[2].lower()):
            assert word not in html.lower(), word
        image_url = re.search(r'src="(/static/candidates/[0-9a-f]{64}\.webp)"', html)
        assert image_url and html.count("<img") == 2 and 'class="site-logo"' in html, "exactly one same-origin picture expected"
        served = client.get(image_url.group(1))
        assert served.status_code == 200 and hashlib.sha256(served.data).hexdigest() == digest
        assert "http://" not in html and "https://" not in html
        # Reading results writes nothing, and a writing transaction is refused.
        assert db_state() == before_reads, "voter_results or /results changed stored state"
        with psycopg.connect(runner.owner_url, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE p34_write_guard (id integer);")
                cur.execute("INSERT INTO p34_write_guard VALUES (1);")
                cur.execute("SELECT voter_results(%s);", (results_hash,))
                assert cur.fetchone()[0]["status"] == "refused_writing_transaction"
            conn.rollback()

        # A voter who already voted is eligible for results too, and the session is not a voting session.
        voted_client = app.test_client()
        resp, voted_token = _probe_voter_login(app, voted_client, matrics[0])
        assert resp.headers["Location"].endswith("/results")
        assert voted_client.get("/results").status_code == 200

        # A results session cannot fetch a ballot, vote, or reach the confirmation page.
        before_vote = db_state()
        assert voter_call("SELECT voter_ballot(%s);", (results_hash,))["status"] == "invalid_session"
        assert voter_call("SELECT cast_vote(%s, %s::jsonb);", (results_hash, ballot_json)) in (
            "invalid_session", "polls_closed")
        assert voter_call("SELECT voter_confirmation(%s);", (results_hash,))["status"] == "invalid_session"
        assert client.get("/ballot").status_code == 303
        client.set_cookie("v_session", token)
        form = {"csrf_token": app.csrf_manager.generate_token(results_hash.hex())}
        for pos in ballot["positions"]:
            form[f"choice_{pos['id']}"] = pos["choices"][0]["id"]
        vote = client.post("/vote", data=form)
        assert b"Vote Recorded" not in vote.data and vote.status_code in (200, 303)
        client.set_cookie("v_session", token)
        assert client.get("/done").status_code == 303
        assert db_state() == before_vote, "a results session changed ballots or the voted flag"

        # Unknown, malformed and empty input after close: the same generic failure, no session.
        sessions_before_unknown = db_state()[5]
        for bad in ("NOPE/0000/0000", "not a matric", "' OR 1=1 --", "   "):
            bad_resp, bad_token = _probe_voter_login(app, app.test_client(), bad)
            assert bad_resp.status_code == 200 and bad_token is None, bad
            assert normalized(bad_resp) == generic_body, f"{bad!r} differs from the generic failure"
        assert db_state()[5] == sessions_before_unknown

        # Expired, replaced and logged-out results sessions refuse.
        owner("UPDATE voter_session SET expires_at = clock_timestamp() - interval '1 second' "
              "WHERE token_hash = %s;", (results_hash,))
        assert results(results_hash)["status"] == "invalid_session"
        replaced_client = app.test_client()
        _, first_token = _probe_voter_login(app, replaced_client, matrics[3])
        _probe_voter_login(app, app.test_client(), matrics[3])
        assert results(hash_token(first_token))["status"] == "invalid_session"
        _, third = _probe_voter_login(app, app.test_client(), matrics[3])
        assert results(hash_token(third))["status"] == "ok"
        voter_call("SELECT voter_logout(%s);", (hash_token(third),))
        assert results(hash_token(third))["status"] == "invalid_session"

        # ----- B. results_audience = 'admin_only' ---------------------------------------------
        app, matrics = scenario("admin_only")
        planted = plant_results_session(matrics[4])  # a session that exists must still be refused
        owner("UPDATE election SET status = 'closed', closed_at = clock_timestamp();")
        base_sessions = db_state()[5]
        bodies = []
        for who in (matrics[2], "NOPE/0000/0000", ""):
            refused, refused_token = _probe_voter_login(app, app.test_client(), who)
            assert refused.status_code == 200 and refused_token is None, who
            assert b"Polls Are Closed" in refused.data and b"Election Results" not in refused.data
            bodies.append(normalized(refused))
        assert len(set(bodies)) == 1, "known, unknown and empty input must get the same closed page"
        assert db_state()[5] == base_sessions, "an admin_only login created a session"
        assert results(hash_token(planted))["status"] == "audience_refused"
        planted_client = app.test_client()
        planted_client.set_cookie("v_session", planted)
        denied = planted_client.get("/results")
        assert denied.status_code == 200 and b"Polls Are Closed" in denied.data
        assert b"Election Results" not in denied.data and b'class="result-votes"' not in denied.data
        # The chairman always receives post-close results.
        with psycopg.connect(runner.admin_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT get_tally();")
                assert cur.fetchone()[0]["status"] == "ok"
    finally:
        shutil.rmtree(work, ignore_errors=True)

    return (
        "Eligible matric + committed close + audience 'voters' reached count-only results with one same-origin "
        "digest-matching picture; open, not-closed, 'admin_only', bad, expired, replaced and writing-transaction "
        "cases refused; unknown input stayed generic; results sessions could not fetch a ballot or vote; no write"
    )



def main():
    owner_url = os.environ.get(
        "PROBE_DATABASE_URL",
        "postgresql://schema_owner@localhost:5432/voting_probe?host=/tmp",
    )
    voter_url = os.environ.get(
        "PROBE_VOTER_URL",
        os.environ.get(
            "DATABASE_URL_VOTER",
            "postgresql://voter_app@localhost:5432/voting_probe?host=/tmp",
        ),
    )
    admin_url = os.environ.get(
        "PROBE_ADMIN_URL",
        os.environ.get(
            "DATABASE_URL_ADMIN",
            "postgresql://admin_app@localhost:5432/voting_probe?host=/tmp",
        ),
    )
    close_url = os.environ.get(
        "PROBE_CLOSE_URL",
        os.environ.get(
            "DATABASE_URL_CLOSE",
            "postgresql://close_role@localhost:5432/voting_probe?host=/tmp",
        ),
    )

    runner = ProbeRunner(
        owner_url,
        voter_url,
        admin_url,
        close_url=close_url,
        allowed_db_names={"voting_probe"},
    )
    target_db = runner.validate_connections()
    print(f"Running Online Student Election Foundation Probes against approved test database '{target_db}'...")

    # Probe 37 runs first on purpose: it copies voting_probe with CREATE DATABASE ... TEMPLATE, which
    # PostgreSQL refuses while any other session (such as the application pool opened by later
    # probes) is connected to voting_probe.
    runner.run_probe(
        37,
        "Admin and voter closed results share one committed state; only admin pages show pre-close counts; snapshot branch",
        "Pre-close counts only for an admin session; identical admin and voter payloads after close without a shared stored row; "
        "reporting has no access; no rendered page carries identifying or raw fields; snapshot serves exact tallies after "
        "ballots and voted voters are gone; real purge ends voter access while the snapshot still serves the admin tally",
        lambda: probe_37_closed_results_source_parity(runner),
    )

    # Probe 15 also copies voting_probe with CREATE DATABASE ... TEMPLATE, so it runs second, before
    # later probes open the application pool.
    runner.run_probe(
        15,
        "Encrypted backup restores into an approved scratch database with identical tallies, hashes and picture digests",
        "Identical normalized admin tally and certified hashes; every restored picture hashes to its stored digest; "
        "no dump written or kept past closed_at + dispute_window_days",
        lambda: probe_15_backup_restore(runner),
    )

    runner.run_probe(
        1,
        "Table access denied for all app roles on all voting tables",
        "Denied",
        lambda: probe_1_table_access_denied(runner),
    )

    runner.run_probe(
        2,
        "Invalid ballot rejected, flag unchanged, retry succeeds",
        "invalid_ballot; flag unchanged; retry succeeded",
        lambda: probe_2_invalid_ballot(runner),
    )

    runner.run_probe(
        3,
        "Concurrent double submit from two sessions",
        "First vote ok + second login already_voted, or first vote invalid_session + second login ok + second-token vote ok; one selection per position",
        lambda: probe_3_concurrent_double_submit(runner),
    )

    runner.run_probe(
        5,
        "Admin live tally and closed-only final tally gating",
        "Valid admin accepted while open; non-admin roles denied; no writes; both tally functions reject after a prior write",
        lambda: probe_5_tally_gating(runner),
    )

    runner.run_probe(
        8,
        "Temp table shadowing prevention (search_path pinned with pg_temp last)",
        "Real table used; shadow ignored",
        lambda: probe_8_temp_table_shadowing(runner),
    )

    runner.run_probe(
        9,
        "PUBLIC EXECUTE revoked on application functions",
        "None",
        lambda: probe_9_public_execute_revoked(runner),
    )

    runner.run_probe(
        10,
        "Log and activity secrecy after invalid, double, and after-close submits",
        "No secret values in server log or pg_stat_activity",
        lambda: probe_10_log_secrecy(runner),
    )

    runner.run_probe(
        11,
        "Matric-only login, reload and relogin; the new session voids the first and no code or password is accepted",
        "Login without a code, reload, relogin; first session voided and no code or password accepted",
        lambda: probe_11_matric_only_login(runner),
    )

    runner.run_probe(
        14,
        "track_commit_timestamp is off",
        "off",
        lambda: probe_14_track_commit_timestamp_off(runner),
    )

    runner.run_probe(
        16,
        "Unknown, ineligible and malformed matric failures are byte-identical",
        "One identical invalid_credentials response for unknown, malformed and non-roster matrics",
        lambda: probe_voter_login_invalid_credentials(runner),
    )

    runner.run_probe(
        18,
        "Independent freezes: roster locks bulk import, ballot edits and authorized additions allowed",
        "Every transition matches FR-002A/FR-002B",
        lambda: probe_18_independent_freezes(runner),
    )

    runner.run_probe(
        19,
        "Voter and public pages carry no voted, turnout, position or candidate count while open",
        "Every voter/public page is count-free; the three /verify roster-verification rows are the sole count exception",
        lambda: probe_19_voter_public_pages_count_free(runner),
    )

    runner.run_probe(
        20,
        "CSP and cache headers on voter pages",
        "default-src 'self'; no-store",
        lambda: probe_20_csp_and_cache_headers(runner),
    )

    runner.run_probe(
        21,
        "App roles cannot disable guards or drop triggers",
        "Denied",
        lambda: probe_21_roles_cannot_disable_guards(runner),
    )

    runner.run_probe(
        25,
        "Concurrent lifecycle races: add_voter vs add_voter and add_voter vs close",
        "Election-row-first lock protocol serializes each race; no committed row falls outside its published hash or close addendum",
        lambda: probe_25_lifecycle_concurrency_races(runner),
    )

    runner.run_probe(
        26,
        "Additions hash known-answer vectors, insertion-order independence, Unicode, and state immutability",
        "Canonical hash matches, empty set is SHA-256 of zero bytes; roster hash/counts appear at roster-freeze commit, ballot hash only at open, additions hash only at close; initial_voter_count is immutable while voter_count increases only through additions; only the addendum permits owner retention deletion and permanent snapshots cannot be deleted by any role",
        lambda: probe_26_additions_hash_and_frozen_state_integrity(runner),
    )

    runner.run_probe(
        27,
        "Explicit role allowlist and zero table privileges for application roles",
        "All 4 application roles strictly conform to explicit allowlist; zero table privileges",
        lambda: probe_27_role_allowlist(runner),
    )

    runner.run_probe(
        28,
        "Administrative mutation audit matrix",
        "Every successful active mutation writes exactly its required append-only action; rejected mutations write no success action",
        lambda: probe_28_mutation_to_audit_matrix(runner),
    )

    runner.run_probe(
        30,
        "Second login voiding the first session races a first-session vote",
        "No deadlock; no stale-session vote; real second login voids (lock-controlled order proved by pg_locks); one selection per position",
        lambda: probe_30_cast_vote_login_race(runner),
    )

    runner.run_probe(
        32,
        "Two chairman sessions coexist; third and concurrent starts enforce the cap",
        "First two coexist; third evicts only oldest by (created_at,id); concurrent starts leave at most two",
        lambda: probe_32_two_admin_sessions(runner),
    )

    runner.run_probe(
        33,
        "Candidate-only ballot definition and submission",
        "No Against or Abstain row; true direct/admin/legacy vote values rejected without writes; complete candidate-only retry succeeded",
        lambda: probe_33_candidate_only_ballot(runner),
    )

    runner.run_probe(
        34,
        "Post-close voter results: eligible matric, committed close and results_audience 'voters' only",
        "Allowed case returns candidate counts and same-origin pictures only; every missing condition refuses; unknown input stays "
        "generic; results sessions cannot fetch a ballot or vote; reads write nothing",
        lambda: probe_34_voter_results_access(runner),
    )

    runner.run_probe(
        35,
        "Actual-open voting window, T and T plus session boundaries, extension-only live changes, and close waiting",
        "On-time and 30-minute-late manual opens receive the full window; no draft close estimate; extension uses actual "
        "opens_at; ACLs and fingerprints hold; close waits for an in-flight vote",
        lambda: probe_35_draft_timing_and_close(runner),
    )

    runner.run_probe(
        36,
        "Candidate-picture validation, same-origin serving and ballot-hash binding",
        "Missing, oversized, non-WebP, remote, traversal, out-of-root and digest-mismatched files refused; vetted picture "
        "served same-origin with bytes matching the database digest and bound into the ballot hash; dimensions reported",
        lambda: probe_36_candidate_picture_validation_serving_and_hash(runner),
    )

    runner.run_probe(
        38,
        "Vote route is POST-only, CSRF failures write nothing, confirmation pages omit choices and IDs",
        "Non-POST refused; missing/invalid CSRF refused with no write; confirmation and already-voted pages omit seeded choices, choice IDs and counts",
        lambda: probe_38_vote_post_only_csrf_and_secrecy(runner),
    )

    runner.run_probe(
        41,
        "Draft-admin timing configuration is audited, derives grace, and freezes at open",
        "Draft-admin configuration audited as chairman, grace derived and unwritable, values frozen at open",
        lambda: probe_41_draft_admin_window_audit_and_freeze(runner),
    )

    runner.run_probe(
        43,
        "Selection UUIDv4 and secrecy-preserving catalog shape",
        "Only approved UUID columns, UUIDv4 default, no voter/session/timestamp, no choice foreign key",
        lambda: probe_43_selection_catalog(runner),
    )

    runner.run_probe(
        39,
        "Append-only guards on admin_action and security_event",
        "Owner UPDATE/DELETE/TRUNCATE refused with rows unchanged; only the exact retention setting permits DELETE/TRUNCATE (never UPDATE); "
        "application roles denied",
        lambda: probe_39_append_only_guards(runner),
    )

    runner.run_probe(
        53,
        "Application-role attributes match the least-privilege matrix",
        "voter_app, admin_app and close_role LOGIN only; reporting NOLOGIN; none SUPERUSER, CREATEDB, CREATEROLE, BYPASSRLS or REPLICATION; "
        "no memberships or owned objects",
        lambda: probe_53_role_attribute_matrix(runner),
    )

    runner.run_probe(
        54,
        "No function executable by PUBLIC or an application role beyond the named application functions (extension functions included)",
        "PUBLIC executes nothing outside pg_catalog and information_schema; voter_app, admin_app, close_role and reporting match their "
        "allowlists; real pgcrypto calls refused; default privileges closed",
        lambda: probe_54_no_unnamed_function_execute(runner),
    )

    runner.run_probe(
        55,
        "Candidate-picture audit functions are executable by the admin application role only",
        "PUBLIC, voter_app, close_role and reporting cannot execute admin_record_picture_upload or admin_record_picture_delete; admin_app can; "
        "both pin search_path; a call without a valid admin session writes no audit row; with a valid session the delete function refuses "
        "step_up_required, picture_in_use, invalid_image and ballot_frozen and writes no admin_action row",
        lambda: probe_55_picture_audit_function_admin_only(runner),
    )

    runner.run_probe(
        56,
        "Actual-open reconciliation preserves the migration cutover rule",
        "An unmarked pre-0057 late opening closes cleanly; a marked extension or marked post-0057 scheduled-based close is reported",
        lambda: probe_56_actual_open_reconciliation_cutover(runner),
    )

    runner.run_probe(
        57,
        "Manual Open not-before gate and concurrent-call serialization",
        "Early Open changes no election or audit state; two simultaneous independent calls yield one success, one refusal and one opening",
        lambda: probe_57_open_gate_and_concurrency(runner),
    )

    runner.run_probe(
        58,
        "Voter timeout uses the server expiry and stale login stays usable",
        "Login keeps the absolute expiry; ballot shows the timer and two-minute warning; stale login shows a plain message with a usable form; expired session shows the notice once",
        lambda: probe_58_voter_timeout_and_stale_login(runner),
    )

    sys.exit(runner.summary())


if __name__ == "__main__":
    main()
