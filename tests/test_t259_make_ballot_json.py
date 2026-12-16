"""T259: scripts/make_ballot_json.py, the operator's ballot JSON helper. Synthetic lists only."""

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from tests.helpers import OWNER_URL
from tests.test_admin_routes import app, client, login_admin  # noqa: F401  (fixtures)

REPO_ROOT = Path(__file__).parents[1]
SCRIPT = REPO_ROOT / "scripts" / "make_ballot_json.py"
SPEC = importlib.util.spec_from_file_location("make_ballot_json", SCRIPT)
mb = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = mb
SPEC.loader.exec_module(mb)

LRM, RLM, NBSP = "‎", "‏", " "

GOOD = "1. President.\nCandidate: ADA NWOSU.\n2. Vice President.\nCandidates: BOLA EZE.\nCHIDI OKON.\n"


def run_cli(*args):
    p = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def write(tmp_path, text, name="list.txt"):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def codes(items):
    return [(line, code) for line, code, _ in items]


def test_stdlib_only_and_no_repo_imports():
    tree = ast.parse(SCRIPT.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}, mods
    assert not {"app", "tests", "scripts", "psycopg", "flask"} & mods


def test_basic_two_positions_and_shape():
    positions, problems, warnings = mb.parse(GOOD)
    assert problems == [] and warnings == []
    assert mb.build_ballot(positions) == [
        {"title": "President", "display_order": 1,
         "choices": [{"label": "ADA NWOSU", "display_order": 1}]},
        {"title": "Vice President", "display_order": 2,
         "choices": [{"label": "BOLA EZE", "display_order": 1},
                     {"label": "CHIDI OKON", "display_order": 2}]},
    ]


def test_candidate_and_candidates_headers_are_equivalent():
    a, pa, _ = mb.parse("1. Chair.\nCandidate: ONE A.\nTWO B.\n")
    b, pb, _ = mb.parse("1. Chair.\nCandidates: ONE A.\nTWO B.\n")
    assert pa == pb == []
    assert mb.build_ballot(a) == mb.build_ballot(b)


def test_invisible_marks_nbsp_and_stray_whitespace_stripped_case_kept():
    text = (
        f"{LRM}1.{NBSP} Vice{NBSP}{NBSP}President.{RLM}  \n"
        f"{RLM}Candidates:{NBSP}{LRM} Ada  Nwosu{LRM}.\n"
        f"  \t{NBSP}Chidi O. okon.{RLM}\n"
    )
    positions, problems, _ = mb.parse(text)
    assert problems == []
    ballot = mb.build_ballot(positions)
    assert ballot[0]["title"] == "Vice President"
    # Not recased: mixed case and the inner "O." survive; only one trailing period is dropped.
    assert [c["label"] for c in ballot[0]["choices"]] == ["Ada Nwosu", "Chidi O. okon"]
    dumped = json.dumps(ballot, ensure_ascii=False)
    for bad in (LRM, RLM, NBSP):
        assert bad not in dumped


def test_trailing_period_dropped_once_and_blank_lines_ignored():
    text = "\n\n1. President.\n\n\nCandidate: ADA NWOSU.\n\n\n   \nBOLA EZE\n\n2. Treasurer\nCandidate: CHIDI OKON\n\n"
    positions, problems, _ = mb.parse(text)
    assert problems == []
    ballot = mb.build_ballot(positions)
    assert [p["title"] for p in ballot] == ["President", "Treasurer"]
    assert [c["label"] for c in ballot[0]["choices"]] == ["ADA NWOSU", "BOLA EZE"]


def test_single_candidate_position_is_valid_and_counted(tmp_path):
    src = write(tmp_path, "1. President.\nCandidate: ADA NWOSU.\n2. Secretary.\nCandidates: BOLA EZE.\nCHIDI OKON.\n")
    code, out, _ = run_cli(src)
    assert code == 0
    assert "unopposed positions (one candidate): 1" in out
    assert "pre-selected and locked" in out
    data = json.loads((tmp_path / "list.ballot.json").read_text())
    assert len(data[0]["choices"]) == 1


def test_output_shape_has_no_pictures_or_group_and_input_untouched(tmp_path):
    src = write(tmp_path, GOOD)
    before = src.read_bytes()
    code, _, _ = run_cli(src)
    assert code == 0
    assert src.read_bytes() == before
    raw = (tmp_path / "list.ballot.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    for pos in data:
        assert set(pos) == {"title", "display_order", "choices"}
        for ch in pos["choices"]:
            assert set(ch) == {"label", "display_order"}
    assert [p["display_order"] for p in data] == [1, 2]


def test_never_overwrites_without_force_and_not_the_input(tmp_path):
    src = write(tmp_path, GOOD)
    assert run_cli(src)[0] == 0
    first = (tmp_path / "list.ballot.json").read_bytes()
    code, out, _ = run_cli(src)
    assert code == 1 and "output_exists" in out
    assert (tmp_path / "list.ballot.json").read_bytes() == first
    assert run_cli(src, "--force")[0] == 0
    code, out, _ = run_cli(src, "-o", src)
    assert code == 1 and "output_is_input" in out
    assert src.read_text() == GOOD


@pytest.mark.parametrize("text,expected", [
    ("Intro line\n1. President.\nCandidate: A.\n", [(1, "text_before_first_position")]),
    ("Candidate: A.\n", [(1, "candidates_without_position")]),
    ("1. President.\nADA NWOSU.\n", [(2, "line_before_candidates"), (1, "position_without_candidates")]),
    ("1. President.\n", [(1, "position_without_candidates")]),
    ("1. President.\nCandidate:\nBOLA\n", [(2, "empty_first_candidate")]),
    ("1. .\nCandidate: A.\n", [(1, "empty_title")]),
    ("1. President.\nCandidate: A.\nCandidates: B.\n", [(3, "duplicate_candidates_header")]),
    ("1. President.\nCandidate: A.\n.\n", [(3, "empty_name")]),
    ("1. President.\nCandidate: A.\nA.\n", [(3, "duplicate_name")]),
    ("1. President.\nCandidate: A.\n2. President.\nCandidate: B.\n", [(3, "duplicate_title")]),
    ("1. President.\nCandidate: A.\nAbstain.\n", [(3, "abstain_choice")]),
    ("1. President.\nCandidate: A\x01B.\n", [(2, "control_character")]),
])
def test_malformed_lists_report_line_and_code(text, expected):
    _, problems, _ = mb.parse(text)
    assert sorted(codes(problems)) == sorted(expected)


def test_malformed_list_writes_nothing_and_exits_1(tmp_path):
    src = write(tmp_path, "1. President.\nCandidate: A.\nA.\nstray\n2. Empty.\n")
    code, out, _ = run_cli(src)
    assert code == 1
    assert "problem: line 3: duplicate_name" in out
    assert "problem: line 5: position_without_candidates" in out
    assert "no file written" in out
    assert not (tmp_path / "list.ballot.json").exists()


def test_empty_file_and_non_utf8_are_refused(tmp_path):
    code, out, _ = run_cli(write(tmp_path, "", "empty.txt"))
    assert code == 1 and "no_positions" in out
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"1. President.\nCandidate: \xff\xfe\n")
    code, out, _ = run_cli(bad)
    assert code == 1 and "encoding_unreadable" in out and "line 2" in out
    assert not (tmp_path / "bad.ballot.json").exists()


def test_case_variant_is_a_warning_not_a_problem_and_number_gap_warns():
    positions, problems, warnings = mb.parse("1. A.\nCandidate: Ada.\nADA.\n3. B.\nCandidate: X.\n")
    assert problems == []
    assert sorted(codes(warnings)) == [(3, "case_variant_name"), (4, "number_out_of_sequence")]
    assert [c["label"] for c in mb.build_ballot(positions)[0]["choices"]] == ["Ada", "ADA"]


def test_summary_lists_positions_and_counts(tmp_path):
    code, out, _ = run_cli(write(tmp_path, GOOD))
    assert code == 0
    assert "positions: 2" in out
    assert "1. President: 1 candidate(s)" in out
    assert "2. Vice President: 2 candidate(s)" in out
    assert "unopposed positions (one candidate): 1" in out


def test_labels_agree_with_database_normalisation():
    """The cleaned labels are unchanged by the database's own label normalisation."""
    text = f"1. Pres{NBSP}ident.\nCandidate: {LRM}Ada Nwosu.\nBOLA  EZE.\n"
    positions, problems, _ = mb.parse(text)
    assert problems == []
    ballot = mb.build_ballot(positions)
    names = [ballot[0]["title"]] + [c["label"] for c in ballot[0]["choices"]]
    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        for name in names:
            cur.execute("SELECT internal_normalize_label(%s);", (name,))
            assert cur.fetchone()[0] == name


def test_generated_json_is_accepted_by_the_real_admin_ballot_save(tmp_path, client, app):
    src = write(tmp_path, GOOD + "3. Secretary.\nCandidate: " + f"{LRM}DELE{NBSP}ADE.\n")
    assert run_cli(src)[0] == 0
    payload = (tmp_path / "list.ballot.json").read_text(encoding="utf-8")

    _, token_hash = login_admin(client, app)
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res = client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": payload})
    assert res.status_code == 303 and res.headers["Location"] == "/admin/ballot?saved=1#ballot-preview"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT p.title, p.display_order, array_agg(c.label ORDER BY c.display_order)
            FROM position p JOIN choice c ON c.position_id = p.id
            GROUP BY p.id ORDER BY p.display_order;
        """)
        rows = cur.fetchall()
    assert rows == [
        ("President", 1, ["ADA NWOSU"]),
        ("Vice President", 2, ["BOLA EZE", "CHIDI OKON"]),
        ("Secretary", 3, ["DELE ADE"]),
    ]

    page = client.get("/admin/ballot")
    assert b"Unopposed" in page.data


def test_app_rejects_what_the_helper_refuses(tmp_path, client, app):
    """Agreement in the other direction: duplicate names are refused by the app too."""
    _, token_hash = login_admin(client, app)
    bad = json.dumps([{"title": "Chair", "display_order": 1, "choices": [
        {"label": "A", "display_order": 1}, {"label": "A", "display_order": 2}]}])
    with app.app_context():
        csrf = app.csrf_manager.generate_token(f"admin_ballot_{token_hash.hex()}")
    res = client.post("/admin/ballot", data={"csrf_token": csrf, "ballot_json": bad})
    assert res.status_code == 200 and b"Not saved: the ballot is not valid" in res.data
    _, problems, _ = mb.parse("1. Chair.\nCandidate: A.\nA.\n")
    assert codes(problems) == [(3, "duplicate_name")]
