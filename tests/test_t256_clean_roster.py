"""T256: scripts/clean_roster.py, the operator's roster cleaning helper.

Synthetic data only. Real rosters never go into the repository or a test.
"""

import ast
import importlib.util
import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import psycopg
import pytest

from tests.helpers import OWNER_URL
from tests.test_admin_routes import app, client, login_admin  # noqa: F401  (fixtures)

REPO_ROOT = Path(__file__).parents[1]
SCRIPT = REPO_ROOT / "scripts" / "clean_roster.py"
SPEC = importlib.util.spec_from_file_location("clean_roster", SCRIPT)
cr = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cr
SPEC.loader.exec_module(cr)


def run_cli(*args):
    """Run the helper in a real subprocess; returns (code, stdout, stderr)."""
    p = subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True
    )
    return p.returncode, p.stdout, p.stderr


def read_clean(path):
    return Path(path).read_bytes().decode("utf-8")


# ----------------------------------------------------------------------------- xlsx builder

def make_xlsx(path, rows, shared=True):
    """rows: list of (row_number, {column_letter: value}); str -> text, int/float -> number."""
    strings = []

    def cell(ref, value):
        if isinstance(value, (int, float)):
            return f'<c r="{ref}"><v>{value}</v></c>'
        if shared:
            if value not in strings:
                strings.append(value)
            return f'<c r="{ref}" t="s"><v>{strings.index(value)}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>'

    body = "".join(
        f'<row r="{n}">' + "".join(cell(f"{c}{n}", v) for c, v in cols.items()) + "</row>"
        for n, cols in rows
    )
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml",
                   f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>'
                   '<sheet name="S" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml",
                   f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>')
        if shared:
            z.writestr("xl/sharedStrings.xml",
                       f'<sst xmlns="{ns}">' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>")


# ------------------------------------------------------------------------------ CSV cleaning

def test_messy_csv_is_cleaned_to_exact_upload_format(tmp_path):
    src = tmp_path / "messy.csv"
    raw = (
        "﻿ Matric No ;Full Name;Level\r\n"          # BOM, header variant, semicolons, extra column
        "  syn/2026/0002 ;   Ada  Synthetic　;100\r\n"
        "\r\n"                                            # blank row
        " ; ;\r\n"                                        # blank-ish row
        "syn/2026/0001;\"Bola, \"\"B\"\" Synthetic\";200\r\n"
        "ＳYN/2026/0003;Cýra Synthetic;300\r\n"  # fullwidth S, decomposed accent
    ).encode("utf-8")
    src.write_bytes(raw)
    out = tmp_path / "out.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 0, stdout
    text = read_clean(out)
    lines = text.split("\n")
    assert lines[0] == "matric_number,name"
    assert "\r" not in text and not text.startswith("﻿")
    assert lines[1] == "SYN/2026/0002,Ada Synthetic"
    assert lines[2] == 'SYN/2026/0001,"Bola, ""B"" Synthetic"'
    assert lines[3] == "SYN/2026/0003,Cýra Synthetic".replace("ý", "ý")
    assert "rows written: 3" in stdout
    assert "blank rows skipped: 2" in stdout


@pytest.mark.parametrize("header", [
    "matric_number,name", "Matric Number,Name", "MATRIC NO.,FULL NAME",
    "Matriculation Number,Student Name", "matricno,names",
])
def test_header_variants(tmp_path, header):
    src = tmp_path / "in.csv"
    src.write_text(f"{header}\nsyn/1,Synthetic One\n", encoding="utf-8")
    out = tmp_path / "o.csv"
    assert run_cli(src, "-o", out)[0] == 0
    assert read_clean(out) == "matric_number,name\nSYN/1,Synthetic One\n"


def test_name_before_matric_column_order_is_fixed(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("Name,Matric\nSynthetic One,syn/1\n", encoding="utf-8")
    out = tmp_path / "o.csv"
    assert run_cli(src, "-o", out)[0] == 0
    assert read_clean(out) == "matric_number,name\nSYN/1,Synthetic One\n"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_encodings(tmp_path, encoding):
    src = tmp_path / "in.csv"
    src.write_bytes("matric_number,name\nsyn/1,Synthétic One\n".encode(encoding))
    out = tmp_path / "o.csv"
    assert run_cli(src, "-o", out)[0] == 0
    assert read_clean(out) == "matric_number,name\nSYN/1,Synthétic One\n"


def test_quoted_newline_keeps_physical_line_numbers(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text('matric_number,name\nsyn/1,"Synthetic\nOne"\nsyn/2,\nsyn/3,Synthetic Three\n', encoding="utf-8")
    code, stdout, _ = run_cli(src, "-o", tmp_path / "o.csv")
    # a newline inside a name is a control character the database refuses; line 2 starts the record
    assert code == 2
    assert "line 2: name_invalid" in stdout
    assert "line 4: name_missing" in stdout


def test_problem_rows_are_listed_by_line_and_code(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text(
        "matric_number,name\n"
        "syn/1,Synthetic One\n"
        ",Synthetic NoMatric\n"
        "syn/3,\n"
        " ,\n"
        "syn/5,Bad\x07Name\n"
        "syn/6," + "x" * 201 + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 2
    assert "line 3: matric_missing" in stdout
    assert "line 4: name_missing" in stdout
    assert "line 6: name_invalid" in stdout
    assert "line 7: name_invalid" in stdout
    assert "blank rows skipped: 1" in stdout
    assert read_clean(out) == "matric_number,name\nSYN/1,Synthetic One\n"


def test_identical_duplicates_dropped_conflicts_listed_and_held(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text(
        "matric_number,name\n"
        "syn/1,Synthetic One\n"
        "SYN/1 ,  Synthetic One\n"        # identical after normalization -> dropped
        "syn/2,Synthetic Two\n"
        "syn/2,Synthetic Too\n"           # conflicting
        "syn/3,Synthetic Three\n"
        "syn/3,SYNTHETIC THREE\n",        # case differs: names are case-preserving -> conflict
        encoding="utf-8",
    )
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 2
    assert "identical duplicate rows dropped: 1" in stdout
    assert "group 1: lines 4, 5: conflicting_duplicate" in stdout
    assert "group 2: lines 6, 7: conflicting_duplicate" in stdout
    assert "rows held back (not in output): 4" in stdout
    assert read_clean(out) == "matric_number,name\nSYN/1,Synthetic One\n"


def test_input_never_modified_and_output_never_clobbered(tmp_path):
    src = tmp_path / "in.csv"
    src.write_bytes(b"matric_number,name\r\nsyn/1,Synthetic One\r\n")
    before = (src.read_bytes(), src.stat().st_mtime_ns)
    out = tmp_path / "o.csv"
    assert run_cli(src, "-o", out)[0] == 0
    assert (src.read_bytes(), src.stat().st_mtime_ns) == before
    # second run refuses to overwrite, --force allows it
    code, _, err = run_cli(src, "-o", out)
    assert code == 1 and "output_exists" in err
    assert run_cli(src, "-o", out, "--force")[0] == 0
    # output may not be the input file
    code, _, err = run_cli(src, "-o", src, "--force")
    assert code == 1 and "output_is_input" in err
    assert (src.read_bytes(), src.stat().st_mtime_ns) == before
    # default output name sits beside the input
    assert run_cli(src)[0] == 0
    assert (tmp_path / "in.cleaned.csv").exists()
    assert oct((tmp_path / "in.cleaned.csv").stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("content, code_word", [
    (b"", "file_empty"),
    (b"just,some,words\nsyn/1,Synthetic One,x\n", "header_missing"),
    (b"matric,matric no,name\nsyn/1,syn/1,Synthetic\n", "header_ambiguous"),
    (b"matric_number,name\n,\n", "no_valid_rows"),
    (b"matric_number,name\nsyn/1,Syn\x81\x8d\n", "encoding_unreadable"),  # not utf-8, undefined in cp1252
])
def test_fatal_inputs_write_nothing(tmp_path, content, code_word):
    src = tmp_path / "in.csv"
    src.write_bytes(content)
    out = tmp_path / "o.csv"
    code, _, err = run_cli(src, "-o", out)
    assert code == 1 and code_word in err
    assert not out.exists()


def test_legacy_xls_and_missing_input_are_refused(tmp_path):
    xls = tmp_path / "old.xls"
    xls.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 64)
    assert "xls_unsupported" in run_cli(xls)[2]
    assert "input_unreadable" in run_cli(tmp_path / "nope.csv")[2]


# --------------------------------------------------------------------------------- xlsx

def test_xlsx_shared_strings_and_numeric_matrics(tmp_path):
    src = tmp_path / "in.xlsx"
    make_xlsx(src, [
        (1, {"A": "S/N", "B": "Name", "D": "Matric Number"}),     # sparse columns, header not in A
        (2, {"A": 1, "B": "Synthetic One", "D": "syn/1"}),
        (4, {"A": 2, "B": "Synthetic Two", "D": 2026002}),         # numeric matric; row 3 absent
        (5, {"A": 3, "B": "  Synthetic Three ", "D": "syn/1"}),    # conflicts with row 2
        (6, {"A": 4, "B": "Synthetic Four", "D": 2026004.0}),
    ])
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 2
    assert "format: xlsx" in stdout
    assert "group 1: lines 2, 5: conflicting_duplicate" in stdout
    assert read_clean(out) == (
        "matric_number,name\n2026002,Synthetic Two\n2026004,Synthetic Four\n"
    )


def test_xlsx_inline_strings(tmp_path):
    src = tmp_path / "in.xlsx"
    make_xlsx(src, [(1, {"A": "matric_number", "B": "name"}), (2, {"A": "syn/1", "B": "Synthetic One"})],
              shared=False)
    out = tmp_path / "o.csv"
    assert run_cli(src, "-o", out)[0] == 0
    assert read_clean(out) == "matric_number,name\nSYN/1,Synthetic One\n"


def test_xlsx_unsafe_or_corrupt_is_refused(tmp_path):
    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"PK\x03\x04 not really a zip")
    assert "xlsx_unreadable" in run_cli(bad)[2]
    src = tmp_path / "bomb.xlsx"
    make_xlsx(src, [(1, {"A": "matric_number", "B": "name"})])
    with zipfile.ZipFile(src, "a") as z:
        pass
    # rewrite sharedStrings with an entity declaration
    with zipfile.ZipFile(src) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    parts["xl/sharedStrings.xml"] = b'<!DOCTYPE x [<!ENTITY a "aaaa">]><sst xmlns="x"/>'
    with zipfile.ZipFile(src, "w") as z:
        for n, d in parts.items():
            z.writestr(n, d)
    assert "xlsx_unsafe" in run_cli(src)[2]
    ok = tmp_path / "ok.xlsx"
    make_xlsx(ok, [(1, {"A": "matric_number", "B": "name"}), (2, {"A": "s/1", "B": "Synthetic"})])
    assert "sheet_not_found" in run_cli(ok, "--sheet", "2", "-o", tmp_path / "x.csv")[2]


# -------------------------------------------------------------------------------- privacy

def test_nothing_identifying_reaches_terminal(tmp_path, capsys):
    """Sentinel matrics and names, including on problem rows, never appear on stdout or stderr."""
    sentinels = ["ZQXM1", "ZQXM2", "ZQXM3", "ZQXM4", "QWN-ONE", "QWN-TWO", "QWN-THREE", "QWN-BAD"]
    src = tmp_path / "in.csv"
    src.write_text(
        "matric_number,name\n"
        "zqxm1,QWN-ONE\n"
        "zqxm1,QWN-ONE\n"
        "zqxm2,QWN-TWO\n"
        "zqxm2,QWN-TWO-DIFFERENT\n"
        "zqxm3,\n"
        ",QWN-THREE\n"
        "zqxm4,QWN-BAD\x07\n",
        encoding="utf-8",
    )
    code, stdout, stderr = run_cli(src, "-o", tmp_path / "o.csv")
    assert code == 2
    for s in sentinels + ["QWN-TWO-DIFFERENT"]:
        assert s not in stdout + stderr and s.lower() not in (stdout + stderr).lower(), s

    # failure paths: undecodable bytes, malformed csv, bad xlsx. Sentinels sit inside the data.
    bad = tmp_path / "bad.csv"
    bad.write_bytes(b"matric_number,name\nZQXM9,QWN-\x81\x8d\x8f\x90\x9d\n")
    nul = tmp_path / "nul.csv"
    nul.write_bytes(b'matric_number,name\n"ZQXM9,QWN-NUL\n')
    for f in (bad, nul):
        _, so, se = run_cli(f, "-o", tmp_path / f"{f.stem}.out.csv")
        assert "ZQXM9" not in so + se and "QWN-" not in so + se

    # in-process: an unexpected exception is reduced to its class name
    boom = tmp_path / "boom.csv"
    boom.write_text("matric_number,name\nZQXM8,QWN-BOOM\n", encoding="utf-8")
    original = cr.merge_files
    cr.merge_files = lambda rows: (_ for _ in ()).throw(ValueError("ZQXM8 QWN-BOOM"))
    try:
        out, err = io.StringIO(), io.StringIO()
        assert cr.run([str(boom), "-o", str(tmp_path / "b.csv")], out=out, err=err) == 1
    finally:
        cr.merge_files = original
    assert "ZQXM8" not in out.getvalue() + err.getvalue()
    assert "QWN-BOOM" not in out.getvalue() + err.getvalue()
    assert "ValueError" in err.getvalue()
    captured = capsys.readouterr()
    assert "ZQXM8" not in captured.out + captured.err


def test_script_uses_only_the_standard_library():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}, roots


# ----------------------------------------------------- agreement with the app's own rules

CORPUS = [
    "run/2026/0001", "  RUN/2026/0001\t", " run/2026/0001　", "﻿run/2026/0001",
    "ＲＵＮ/2026/0001", "run∕2026", "①②", "straße/1",
    "ıstanbul/1", "ǆ/1", "ﬁ/1", "Å/1", "Å/1", "å/1", "café", "café",
    "σς/1", "ẞ/1", "Ω/1", "", "   ", "​x​", "a b", " x ",
    "x\u0085", "\x0bx\x0c", " x ", " x ",
]
NAME_CORPUS = [
    "Ada Synthetic", "   Ada　", "Café Name", "Café Name", "Ada\tName", "Ada\u0085Name",
    "Ada Name", "Ada Name", "\x7fAda", "", "   ", "﻿Ada", "a" * 200, "a" * 201,
    "é" * 200, "é" * 150, "ADA synthetic", "Ada​Name", "가",
]


@pytest.fixture(scope="module")
def db_cur():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            yield cur


def test_matric_normalization_agrees_with_the_database(db_cur):
    for value in CORPUS:
        db_cur.execute("SELECT internal_normalize_matric(%s);", (value,))
        assert cr.normalize_matric(value) == db_cur.fetchone()[0], repr(value)


def test_name_normalization_agrees_with_the_database(db_cur):
    for value in NAME_CORPUS:
        db_cur.execute("SELECT internal_normalize_name(%s);", (value,))
        assert cr.normalize_name(value) == db_cur.fetchone()[0], repr(value)


def test_helper_output_is_a_fixed_point_of_the_database_rules(db_cur):
    for value in CORPUS:
        m = cr.normalize_matric(value)
        if m:
            db_cur.execute("SELECT internal_normalize_matric(%s);", (m,))
            assert db_cur.fetchone()[0] == m, repr(value)


def test_trim_set_matches_the_migration_text():
    sql = (REPO_ROOT / "db/migrations/0009_roster_ballot_functions.sql").read_text()
    chunk = sql.split("CREATE OR REPLACE FUNCTION internal_trim_unicode", 1)[1].split("$$;", 1)[0]
    codes = sorted(int(n) for n in __import__("re").findall(r"chr\((\d+)\)", chunk))
    assert codes == sorted(ord(c) for c in cr.TRIM_CHARS if c != " ")


def test_cleaned_file_is_accepted_by_the_real_upload_route(tmp_path, client, app):
    src = tmp_path / "messy.csv"
    src.write_text(
        "﻿Matric No,Full Name\n cln/2026/0001 ,Synthetic  One \n\ncln/2026/0002,Synthetic Two\n"
        "CLN/2026/0001,Synthetic  One\n",
        encoding="utf-8",
    )
    out = tmp_path / "clean.csv"
    assert run_cli(src, "-o", out)[0] == 0
    _, token_hash = login_admin(client, app, step_up=True)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res = client.post(
        "/admin/roster",
        data={"csrf_token": csrf, "action": "import",
              "roster_file": (io.BytesIO(out.read_bytes()), "roster.csv")},
        content_type="multipart/form-data",
    )
    assert res.status_code == 200
    assert b"Imported 2 voters. The roster now has" in res.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT matric_number, name FROM voter WHERE matric_number LIKE 'CLN/%' ORDER BY 1"
        ).fetchall()
    assert rows == [("CLN/2026/0001", "Synthetic One"), ("CLN/2026/0002", "Synthetic Two")]
