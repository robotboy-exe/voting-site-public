"""T256 (inputs and formats): several files at once, TXT layouts, PDF text, cross-file report.

Synthetic data only. PDF text comes from a stub `pdftotext` for hermetic runs; one test also
drives the real poppler `pdftotext` on a hand-built PDF when it is installed.
"""

import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from tests.helpers import OWNER_URL
from tests.test_admin_routes import app, client, login_admin  # noqa: F401  (fixtures)
from tests.test_t256_clean_roster import make_xlsx

REPO_ROOT = Path(__file__).parents[1]
SCRIPT = REPO_ROOT / "scripts" / "clean_roster.py"
SPEC = importlib.util.spec_from_file_location("clean_roster_inputs", SCRIPT)
cr = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cr
SPEC.loader.exec_module(cr)


def run_cli(*args, path=None):
    env = dict(os.environ)
    if path is not None:
        env["PATH"] = str(path)
    p = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                       capture_output=True, text=True, env=env)
    return p.returncode, p.stdout, p.stderr


def stub_pdftotext(tmp_path, text, name="bin"):
    """A fake pdftotext on PATH that prints `text`; returns (bin_dir, fake_pdf_path)."""
    bindir = tmp_path / name
    bindir.mkdir()
    (bindir / "pdftotext.txt").write_text(text, encoding="utf-8")
    exe = bindir / "pdftotext"
    exe.write_text('#!/bin/sh\ncat "$(dirname "$0")/pdftotext.txt"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    pdf = tmp_path / f"{name}.pdf"
    pdf.write_bytes(b"%PDF-1.4\nsynthetic stand-in, text comes from the stub\n")
    return f"{bindir}:/usr/bin:/bin", pdf


def out_rows(path):
    return Path(path).read_text(encoding="utf-8").split("\n")[1:-1]


# ---------------------------------------------------------------------------------- TXT

@pytest.mark.parametrize("text, layout_words, expected", [
    # tab delimited with a header
    ("Matric Number\tFull Name\nsyn/1\tAda  Synthetic\nsyn/2\tbola mcDONALD\n",
     ["delimited by tab", "header row"], ["SYN/1,Ada Synthetic", "SYN/2,bola mcDONALD"]),
    # pipe delimited, no header, serial and level columns around the two real ones
    ("1|SYN/1|Ada Synthetic|100\n2|SYN/2|Bola Synthetic|200\n",
     ["delimited by pipe", "no header row"], ["SYN/1,Ada Synthetic", "SYN/2,Bola Synthetic"]),
    # semicolon delimited with a header, name before matric
    ("Name;Matric\nAda Synthetic;syn/1\nBola Synthetic;syn/2\n",
     ["delimited by semicolon", "header row"], ["SYN/1,Ada Synthetic", "SYN/2,Bola Synthetic"]),
    # columns separated by runs of spaces
    ("1   SYN/1   Ada Synthetic    100\n2   SYN/2   Bola   Synthetic   200\n",
     ["columns separated by spaces"], ["SYN/1,Ada Synthetic", "SYN/2,Bola Synthetic"]),
    # words separated by single spaces; a comma inside a name is not a delimiter and the order is kept
    ("SYN/1 Synthetic, Ada\nSYN/2 Bola Synthetic\n",
     ["words separated by single spaces"], ['SYN/1,"Synthetic, Ada"', "SYN/2,Bola Synthetic"]),
    # name first, matric last
    ("Ada Synthetic SYN/1\nBola Synthetic SYN/2\n",
     ["words separated by single spaces"], ["SYN/1,Ada Synthetic", "SYN/2,Bola Synthetic"]),
])
def test_txt_layouts_are_detected_and_reported(tmp_path, text, layout_words, expected):
    src = tmp_path / "in.txt"
    src.write_text(text, encoding="utf-8")
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 0, stdout
    assert out_rows(out) == expected
    layout_line = next(l for l in stdout.splitlines() if "layout:" in l)
    for word in layout_words:
        assert word in layout_line, layout_line
    assert "format: txt" in stdout


def test_txt_in_windows_1252_and_utf16(tmp_path):
    for enc in ("cp1252", "utf-16"):
        src = tmp_path / f"in_{enc}.txt"
        src.write_bytes("SYN/1   Synthétic One\n".encode(enc))
        out = tmp_path / f"o_{enc}.csv"
        assert run_cli(src, "-o", out)[0] == 0
        assert out_rows(out) == ["SYN/1,Synthétic One"]


def test_names_are_kept_as_written_apart_from_stray_whitespace(tmp_path):
    src = tmp_path / "in.txt"
    src.write_text("SYN/1\t  mcDONALD   o'NEIL-smith   \nSYN/2\tADA  synthetic\n", encoding="utf-8")
    out = tmp_path / "o.csv"
    assert run_cli(src, "-o", out)[0] == 0
    assert out_rows(out) == ["SYN/1,mcDONALD o'NEIL-smith", "SYN/2,ADA synthetic"]


def test_txt_lines_that_are_not_rows_are_listed_not_dropped(tmp_path):
    src = tmp_path / "in.txt"
    src.write_text(
        "ELECTION ROLL 2026\n"          # title before the first row: counted
        "SYN/1   Ada Synthetic\n"
        "SYN/2   Bola Synthetic\n"
        "End of list\n",                # after rows, not a wrapped name (not indented): listed
        encoding="utf-8",
    )
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 2
    assert "title lines before the first row skipped: 1" in stdout
    assert "line 4: line_ignored" in stdout
    assert out_rows(out) == ["SYN/1,Ada Synthetic", "SYN/2,Bola Synthetic"]


def test_txt_ambiguous_rows_are_reported_by_code(tmp_path):
    src = tmp_path / "in.txt"
    src.write_text("SYN/1   Ada Synthetic\n"
                   "SYN/2   SYN/3   Bola Synthetic\n"      # two matric numbers
                   "SYN/4   Chi 77x Synthetic\n"           # stray digits in the name part
                   "SYN/5   Dayo Synthetic\n", encoding="utf-8")
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 2
    assert "line 2: ambiguous_matric" in stdout and "line 3: ambiguous_columns" in stdout
    assert out_rows(out) == ["SYN/1,Ada Synthetic", "SYN/5,Dayo Synthetic"]


# ---------------------------------------------------------------------------------- PDF

def _page(rows):
    return "\n".join(rows) + "\n"


PDF_TEXT = "\f".join([
    _page([
        "                UNIVERSITY OF SYNTHETICA",
        "                ELECTION ROLL 2026",
        "S/N   Matric No         Full Name                      Level",
        "1     SYN/2026/0001     Adaobi Chukwuemeka             100",
        "2     SYN/2026/0002     Bola Ogunleye-Smith            200",
        "3     SYN/2026/0003     Chinedu Emmanuel               300",
        "                        Okonkwo-Junior",               # wrapped name
        "4     SYN/2026/0004                                    200",
        "                        Dayo mcDONALD",                # name on its own line
        "",
        "Printed 07/11/2026                              Page 1 of 2",
    ]),
    _page([
        "                UNIVERSITY OF SYNTHETICA",
        "                ELECTION ROLL 2026",
        "S/N   Matric No         Full Name                      Level",
        "5     SYN/2026/0005     Efe Synthetic                  100",
        "6     SYN/2026/0006     Funmi Synthetic                100",
        "",
        "Printed 07/11/2026                              Page 2 of 2",
    ]),
    "",
])


def test_pdf_text_headers_footers_and_wrapped_rows(tmp_path):
    path, pdf = stub_pdftotext(tmp_path, PDF_TEXT)
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(pdf, "-o", out, path=path)
    assert code == 0, stdout
    assert out_rows(out) == [
        "SYN/2026/0001,Adaobi Chukwuemeka",
        "SYN/2026/0002,Bola Ogunleye-Smith",
        "SYN/2026/0003,Chinedu Emmanuel Okonkwo-Junior",
        "SYN/2026/0004,Dayo mcDONALD",
        "SYN/2026/0005,Efe Synthetic",
        "SYN/2026/0006,Funmi Synthetic",
    ]
    assert "format: pdf" in stdout
    assert "data rows read: 6" in stdout
    # 2 pages x (title, subtitle, column header, printed/page footer) = 8 lines removed
    assert "repeated header/footer/page-number lines removed: 8" in stdout
    assert "wrapped name lines joined to the row above: 2" in stdout
    assert "page 1 line 7: wrapped_joined" in stdout and "page 1 line 9: wrapped_joined" in stdout


def test_pdf_without_poppler_fails_with_the_install_command(tmp_path):
    empty = tmp_path / "emptybin"
    empty.mkdir()
    pdf = tmp_path / "in.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    code, stdout, stderr = run_cli(pdf, path=empty)
    assert code == 1 and stdout == ""
    assert "pdftotext_missing" in stderr and "pkg install poppler" in stderr
    assert not (tmp_path / "in.cleaned.csv").exists()


def test_pdf_with_no_text_layer_is_refused(tmp_path):
    path, pdf = stub_pdftotext(tmp_path, "\f\n")
    code, _, stderr = run_cli(pdf, path=path)
    assert code == 1 and "pdf_no_text" in stderr


def _tiny_pdf(path, pages):
    """pages: list of rows; row = list of (x, y, text). Hand-built PDF, Helvetica, no compression."""
    objs = []
    kids = []
    n = 3
    for rows in pages:
        stream = "".join(f"BT /F1 10 Tf {x} {y} Td ({t}) Tj ET\n" for row in rows for x, y, t in row)
        objs.append((n, f"<< /Length {len(stream)} >>\nstream\n{stream}endstream"))
        objs.append((n + 1, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                            f"/Contents {n} 0 R /Resources << /Font << /F1 << /Type /Font "
                            f"/Subtype /Type1 /BaseFont /Helvetica >> >> >> >>"))
        kids.append(f"{n + 1} 0 R")
        n += 2
    body = [(1, "<< /Type /Catalog /Pages 2 0 R >>"),
            (2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>")] + objs
    out = b"%PDF-1.4\n"
    offsets = {}
    for num, text in sorted(body):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n{text}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(body) + 1}\n0000000000 65535 f \n".encode()
    for num in sorted(offsets):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(body) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    Path(path).write_bytes(out)


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="poppler pdftotext not installed (NOT VERIFIED)")
def test_real_pdftotext_on_a_hand_built_pdf(tmp_path):
    def page(rows, title="SYNTHETIC ELECTION ROLL"):
        out = [[(150, 740, title)], [(40, 720, "S/N"), (90, 720, "Matric No"), (220, 720, "Full Name")]]
        y = 700
        for serial, matric, name in rows:
            out.append([(40, y, serial), (90, y, matric), (220, y, name)])
            y -= 16
        out.append([(250, 40, f"Page {len(pages) + 1}")])
        return out

    pages = []
    pages.append(page([("1", "SYN/2026/0001", "Adaobi Chukwuemeka"), ("2", "SYN/2026/0002", "Bola Synthetic")]))
    pages.append(page([("3", "SYN/2026/0003", "Chinedu Synthetic")]))
    pdf = tmp_path / "real.pdf"
    _tiny_pdf(pdf, pages)
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(pdf, "-o", out)
    assert code == 0, stdout
    assert out_rows(out) == ["SYN/2026/0001,Adaobi Chukwuemeka", "SYN/2026/0002,Bola Synthetic",
                             "SYN/2026/0003,Chinedu Synthetic"]
    assert "format: pdf" in stdout


# ------------------------------------------------------------------- several files at once

def _three_files(tmp_path):
    xlsx = tmp_path / "a.xlsx"
    make_xlsx(xlsx, [
        (1, {"A": "Matric No", "B": "Name"}),
        (2, {"A": "syn/2026/0001", "B": "Adaobi Chukwuemeka"}),
        (3, {"A": "syn/2026/0002", "B": "Bola Ogunleye-Smith"}),
        (4, {"A": "syn/2026/0010", "B": "Femi Synthetic"}),
    ])
    txt = tmp_path / "b.txt"
    txt.write_text("Matric Number\tFull Name\n"
                   "syn/2026/0002\tBola Ogunleye-Smith\n"
                   "syn/2026/0003\tCHINEDU OKONKWO\n"       # conflicts with the PDF by case
                   "syn/2026/0020\tGina Synthetic\n", encoding="utf-8")
    path, pdf = stub_pdftotext(tmp_path, _page([
        "1   SYN/2026/0003   Chinedu Okonkwo",
        "2   SYN/2026/0001   Adaobi   Chukwuemeka",          # same as the xlsx apart from spacing
        "3   SYN/2026/0030   Hauwa Synthetic",
    ]))
    return xlsx, txt, pdf, path


def test_three_files_merge_with_cross_file_report(tmp_path):
    xlsx, txt, pdf, path = _three_files(tmp_path)
    out = tmp_path / "merged.csv"
    code, stdout, _ = run_cli(xlsx, txt, pdf, "-o", out, path=path)
    assert code == 2, stdout                                  # the conflict is held back
    assert out_rows(out) == [
        "SYN/2026/0001,Adaobi Chukwuemeka",
        "SYN/2026/0002,Bola Ogunleye-Smith",
        "SYN/2026/0010,Femi Synthetic",
        "SYN/2026/0020,Gina Synthetic",
        "SYN/2026/0030,Hauwa Synthetic",
    ]
    lines = stdout.splitlines()
    assert "file 1: format: xlsx" in stdout and "file 2: format: txt" in stdout and "file 3: format: pdf" in stdout
    assert "  valid rows: 3  rows in output taken from this file: 3" in lines   # xlsx
    assert "  valid rows: 3  rows in output taken from this file: 1" in lines   # txt (0020 only)
    assert "  valid rows: 3  rows in output taken from this file: 1" in lines   # pdf (0030 only)
    assert "  matric numbers present in more than one file: 3" in lines
    assert "    present in 2 files: 3" in lines
    assert "  of those, with conflicting names: 1" in lines
    assert "  files 1 and 2 share 1 matric numbers (file 1 has 3 valid rows, file 2 has 3)" in lines
    assert "  files 1 and 3 share 1 matric numbers (file 1 has 3 valid rows, file 3 has 3)" in lines
    assert "  files 2 and 3 share 1 matric numbers (file 2 has 3 valid rows, file 3 has 3)" in lines
    assert "identical duplicate rows dropped: 2" in lines
    assert "  of which the same matric and name in different files: 2" in lines
    assert "rows held back (not in output): 2" in lines
    assert "  group 1: file 2 line 3, file 3 page 1 line 1: conflicting_duplicate" in lines


def test_merge_is_order_stable_and_inputs_untouched(tmp_path):
    xlsx, txt, pdf, path = _three_files(tmp_path)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (xlsx, txt, pdf)}
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    run_cli(xlsx, txt, pdf, "-o", a, path=path)
    run_cli(xlsx, txt, pdf, "-o", b, path=path)
    assert a.read_bytes() == b.read_bytes()
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before} == before


def test_same_roster_in_two_formats_merges_without_conflict(tmp_path):
    xlsx = tmp_path / "a.xlsx"
    make_xlsx(xlsx, [(1, {"A": "matric_number", "B": "name"}),
                     (2, {"A": "SYN/1", "B": "Ada Synthetic"}), (3, {"A": "SYN/2", "B": "Bola Synthetic"})])
    txt = tmp_path / "b.txt"
    txt.write_text("1  SYN/1  Ada Synthetic\n2  SYN/2  Bola Synthetic\n", encoding="utf-8")
    code, stdout, _ = run_cli(xlsx, txt, "-o", tmp_path / "o.csv")
    assert code == 0, stdout
    assert "  of those, with conflicting names: 0" in stdout
    assert "rows written: 2" in stdout and "identical duplicate rows dropped: 2" in stdout


def test_input_path_rules(tmp_path):
    f = tmp_path / "a.csv"
    f.write_text("matric_number,name\nSYN/1,Ada\n", encoding="utf-8")
    assert "input_repeated" in run_cli(f, f)[2]
    g = tmp_path / "b.csv"
    g.write_text("matric_number,name\nSYN/2,Bola\n", encoding="utf-8")
    assert "output_is_input" in run_cli(f, g, "-o", g, "--force")[2]
    code, stdout, _ = run_cli(f, g)                          # default name beside the first input
    assert code == 0 and (tmp_path / "roster.cleaned.csv").exists()


def test_failure_names_the_file_in_a_multi_file_run(tmp_path):
    f = tmp_path / "a.csv"
    f.write_text("matric_number,name\nSYN/1,Ada\n", encoding="utf-8")
    bad = tmp_path / "b.csv"
    bad.write_text("nothing,useful\n", encoding="utf-8")
    code, _, err = run_cli(f, bad, "-o", tmp_path / "o.csv")
    assert code == 1 and "header_missing in file 2" in err and not (tmp_path / "o.csv").exists()


# --------------------------------------------------------------------------------- privacy

def test_multi_file_run_never_prints_a_name_or_matric(tmp_path):
    xlsx = tmp_path / "a.xlsx"
    make_xlsx(xlsx, [(1, {"A": "Matric No", "B": "Name"}),
                     (2, {"A": "zqxm1", "B": "QWN-ONE"}), (3, {"A": "zqxm2", "B": "QWN-TWO"}),
                     (4, {"A": "zqxm5", "B": ""})])
    txt = tmp_path / "b.txt"
    txt.write_text("zqxm2   QWN-TWO-OTHER\nzqxm3   QWN-THREE\nzqxm4   zqxm6   QWN-BAD\nzqxm7 QWN-7 77\n"
                   "QWN-LOOSE\n", encoding="utf-8")
    path, pdf = stub_pdftotext(tmp_path, _page(["ZQXM1   QWN-ONE", "ZQXM8   QWN-EIGHT",
                                                 "      QWN-WRAPPED", "Footer QWN-FOOT"]))
    code, stdout, stderr = run_cli(xlsx, txt, pdf, "-o", tmp_path / "o.csv", path=path)
    assert code == 2
    everything = (stdout + stderr).lower()
    for s in ("zqxm", "qwn-"):
        assert s not in everything, s
    assert "ambiguous_matric" in stdout and "line_ignored" in stdout

    # failure paths in a multi run, including the missing-poppler message
    code, stdout, stderr = run_cli(xlsx, pdf, "-o", tmp_path / "o2.csv", path=tmp_path)
    assert code == 1 and "pkg install poppler" in stderr
    assert "zqxm" not in (stdout + stderr).lower()


# -------------------------------------------------------- agreement with the app's own rules

def test_merged_file_is_accepted_by_the_real_upload_route(tmp_path, client, app):
    xlsx = tmp_path / "a.xlsx"
    make_xlsx(xlsx, [(1, {"A": "Matric No", "B": "Name"}),
                     (2, {"A": "mrg/2026/0001", "B": "Merge One"}), (3, {"A": "mrg/2026/0002", "B": "Merge Two"})])
    path, pdf = stub_pdftotext(tmp_path, _page(["1  MRG/2026/0002   Merge  Two", "2  MRG/2026/0003   Merge Three"]))
    out = tmp_path / "m.csv"
    assert run_cli(xlsx, pdf, "-o", out, path=path)[0] == 0
    _, token_hash = login_admin(client, app, step_up=True)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_roster_{token_hash.hex()}")
    res = client.post("/admin/roster", data={
        "csrf_token": csrf, "action": "import",
        "roster_file": (io.BytesIO(out.read_bytes()), "roster.csv")}, content_type="multipart/form-data")
    assert b"Imported 3 voters. The roster now has" in res.data
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        rows = conn.execute("SELECT matric_number, name FROM voter WHERE matric_number LIKE 'MRG/%' ORDER BY 1").fetchall()
    assert rows == [("MRG/2026/0001", "Merge One"), ("MRG/2026/0002", "Merge Two"), ("MRG/2026/0003", "Merge Three")]


def test_inner_space_collapse_never_changes_case_or_order():
    assert cr.collapse_ws("  Ada   MCdonald　x ") == "Ada MCdonald x"
    assert cr.collapse_ws("A\x07 B") == "A\x07 B"          # control characters are kept so they are rejected
    assert cr.normalize_name(cr.collapse_ws("A\x07 B")) is None


# ----------------------------------------------------- titles above the header (real-file report)

def _preamble_xlsx(path, header_at=10, header=("S/N", "Matric No", "Name"), title="QWN-TITLE ZQXM0"):
    rows = []
    for n in range(1, header_at):
        if n in (3, 4):          # blank spacer rows are simply absent from the sheet
            continue
        rows.append((n, {"A": title if n == 1 else f"Committee note {n}"}))
    rows.append((header_at, dict(zip("ABC", header))))
    rows.append((header_at + 1, {"A": 1, "B": "syn/2026/0001", "C": "Ada Synthetic"}))
    rows.append((header_at + 2, {"A": 2, "B": "syn/2026/0002", "C": "Bola Synthetic"}))
    make_xlsx(path, rows)


def test_xlsx_header_on_row_10_after_title_rows(tmp_path):
    src = tmp_path / "in.xlsx"
    _preamble_xlsx(src)
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 0, stdout
    assert out_rows(out) == ["SYN/2026/0001,Ada Synthetic", "SYN/2026/0002,Bola Synthetic"]
    assert "header row found at line/row 10" in stdout
    assert "title lines before the header skipped: 7" in stdout
    assert "qwn-" not in stdout.lower() and "zqxm" not in stdout.lower()


def test_csv_header_on_line_10_after_title_lines(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("QWN-TITLE,,\nDept of Synthetic,,\n,,\n" + "note,,\n" * 6 +
                   "S/N,Matric No,Name\n1,syn/1,Ada Synthetic\n", encoding="utf-8")
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 0, stdout
    assert out_rows(out) == ["SYN/1,Ada Synthetic"]
    assert "header row found at line/row 10" in stdout and "qwn-" not in stdout.lower()


def test_header_beyond_the_scan_limit_needs_header_row_flag(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("note,x\n" * 60 + "Matric,Name\nsyn/1,Ada Synthetic\n", encoding="utf-8")
    code, _, err = run_cli(src, "-o", tmp_path / "o.csv")
    assert code == 1 and "header_missing" in err and "--header-row" in err
    out = tmp_path / "o2.csv"
    code, stdout, _ = run_cli(src, "-o", out, "--header-row", "61")
    assert code == 0, stdout
    assert out_rows(out) == ["SYN/1,Ada Synthetic"]


def test_unrecognised_header_text_with_explicit_columns(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("title\nReg.,Candidate,Student\nx,syn/1,Ada Synthetic\n", encoding="utf-8")
    assert "header_missing" in run_cli(src, "-o", tmp_path / "o.csv")[2]
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out, "--header-row", "2", "--matric-col", "2", "--name-col", "3")
    assert code == 0, stdout
    assert out_rows(out) == ["SYN/1,Ada Synthetic"]
    assert "columns_need_header_row" in run_cli(src, "-o", tmp_path / "p.csv", "--matric-col", "2", "--name-col", "3")[2]
    assert "columns_invalid" in run_cli(src, "-o", tmp_path / "q.csv", "--header-row", "2",
                                        "--matric-col", "2", "--name-col", "2")[2]


def test_a_file_with_only_titles_still_fails_cleanly(tmp_path):
    src = tmp_path / "in.xlsx"
    make_xlsx(src, [(1, {"A": "QWN-TITLE"}), (2, {"A": "ZQXM0 note"})])
    code, stdout, err = run_cli(src, "-o", tmp_path / "o.csv")
    assert code == 1 and "header_missing" in err
    assert "qwn" not in (stdout + err).lower() and "zqxm" not in (stdout + err).lower()


# ------------------------------------------- the ART/UB + 7 digits pattern (a soft hint, not a rule)

def test_known_pattern_finds_matrics_glued_to_names_in_any_case(tmp_path):
    src = tmp_path / "in.txt"
    src.write_text(
        "1  ART1234567Ada Synthetic\n"            # name stuck after the matric
        "2  Bola Syntheticub7654321\n"            # name stuck before, lower case
        "3  Ub1111111   Chidi Synthetic   100\n"  # mixed case, normal spacing, level column
        "4  art2222222Dayo mcDONALD\n"
        "5  SYN/9  Not Matching The Pattern\n",   # other shapes still work
        encoding="utf-8")
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert code == 0, stdout
    assert out_rows(out) == [
        "ART1234567,Ada Synthetic", "UB7654321,Bola Synthetic", "UB1111111,Chidi Synthetic",
        "ART2222222,Dayo mcDONALD", "SYN/9,Not Matching The Pattern"]
    assert "matric numbers split from a name with no space between: 3" in stdout
    for line in (1, 2, 4):
        assert f"line {line}: glued_split" in stdout
    assert "line 3: glued_split" not in stdout and "ART/UB + 7 digits pattern" in stdout
    assert "ada" not in stdout.lower() and "art1234567" not in stdout.lower()


def test_pattern_needs_exactly_seven_digits_and_two_different_ones_are_ambiguous(tmp_path):
    src = tmp_path / "in.txt"
    src.write_text("ART123456 Short Digits\n"           # 6 digits: only the generic shape applies
                   "ART12345678 Eight Digits\n"          # 8 digits: pattern does not match either
                   "ART1111111 UB2222222 Two Matrics\n", encoding="utf-8")
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(src, "-o", out)
    assert "line 3: ambiguous_matric" in stdout
    assert out_rows(out) == ["ART123456,Short Digits", "ART12345678,Eight Digits"]


def test_glued_matric_in_pdf_text_and_in_a_lone_spreadsheet_cell(tmp_path):
    path, pdf = stub_pdftotext(tmp_path, _page(["ART3333333Efe Synthetic", "UB4444444Funmi Synthetic   200"]))
    xlsx = tmp_path / "a.xlsx"
    make_xlsx(xlsx, [(1, {"A": "Matric No", "B": "Name"}),
                     (2, {"A": "ub5555555Gina Synthetic"}),          # name empty, glued into the matric cell
                     (3, {"A": "art6666666", "B": "Hauwa Synthetic"})])
    out = tmp_path / "o.csv"
    code, stdout, _ = run_cli(pdf, xlsx, "-o", out, path=path)
    assert code == 0, stdout
    assert out_rows(out) == ["ART3333333,Efe Synthetic", "UB4444444,Funmi Synthetic",
                             "UB5555555,Gina Synthetic", "ART6666666,Hauwa Synthetic"]
    assert "file 1 page 1 line 1: glued_split" in stdout and "file 2 line 2: glued_split" in stdout
    assert "file 2 line 3: glued_split" not in stdout


def test_pattern_is_not_required(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("matric_number,name\nsyn/1,Ada Synthetic\n", encoding="utf-8")
    assert run_cli(src, "-o", tmp_path / "o.csv")[0] == 0
