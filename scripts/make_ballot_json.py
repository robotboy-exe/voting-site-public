#!/usr/bin/env python3
"""Turn a plain text list of positions and candidates into the ballot JSON the admin page accepts.

Operator tool for Termux on a phone. Python standard library only (no pip installs, no repo imports).

    python3 make_ballot_json.py positions.txt            # writes positions.ballot.json
    python3 make_ballot_json.py positions.txt -o out.json

Input layout (synthetic example):

    1. President.
    Candidate: ADA NWOSU.
    2. Vice President.
    Candidates: BOLA EZE.
    CHIDI OKON.

A position line is a number, a dot and a title. A line starting with Candidate: or Candidates:
begins the candidate list, with the first name on that same line; further names follow one per
line until the next numbered position. A title or name may end with a period, which is dropped.
Invisible direction marks (U+200E, U+200F, U+202A-U+202E, U+2066-U+2069, U+061C), zero-width space
(U+200B), the byte order mark (U+FEFF), non-breaking and other Unicode spaces are removed or turned
into plain spaces, runs of spaces become one space, and the ends are trimmed. Names and titles are
otherwise kept exactly as written: nothing is recased or reordered.

Output: a new UTF-8 JSON file, the array that the "Ballot JSON Payload" box on /admin/ballot takes:

    [{"title": "President", "display_order": 1,
      "choices": [{"label": "ADA NWOSU", "display_order": 1}]}, ...]

Positions and candidates are numbered 1, 2, 3 in the order the file lists them (the numbers typed in
the text file are not used for ordering). No pictures and no group field are written; the admin page
accepts a ballot without them. The input file is opened read-only and never modified. An existing
output file is never overwritten unless --force is given, and the output path may not be the input.

Rules mirrored from the app (db/migrations/0054 admin_upsert_ballot and 0002 constraints; the
tests prove agreement by saving the generated file through the real /admin/ballot route):
  * a title or name must not be empty after cleaning and must have no control characters;
  * no Abstain or Against choice (a candidate named like that is refused: code abstain_choice);
  * every position has at least one candidate;
  * no two positions with the same title, no two candidates with the same name in one position
    (compared after Unicode NFC, case-sensitive, exactly like the database; a same-name-different-case
    pair is allowed by the app but reported as a warning).
A position with exactly one candidate is allowed (unopposed). The app shows that candidate
pre-selected and locked, still records the selection, and the candidate's tally equals the ballots
cast. The summary counts such positions.

Problems are reported by line number and a reason code and nothing is guessed. If any problem is
reported no output file is written. Exit codes: 0 file written; 1 problems or fatal, no file written;
2 bad command line.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata

# Invisible marks to delete outright.
_DELETE = {
    0x200B, 0x200E, 0x200F, 0x061C, 0xFEFF,
    0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069,
}
# Spaces to turn into an ordinary space (the database's trim set, plus tab and friends).
_SPACES = {
    0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
} | set(range(0x2000, 0x200B))

_POSITION_RE = re.compile(r"^(\d+)\s*\.\s*(.*)$")
_HEADER_RE = re.compile(r"^candidates?\s*:\s*(.*)$", re.IGNORECASE)
_ABSTAIN_WORDS = {"abstain", "against"}


def clean(text: str) -> str:
    """Remove invisible marks, turn Unicode spaces into spaces, collapse runs, trim."""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp in _DELETE:
            continue
        out.append(" " if cp in _SPACES else ch)
    return re.sub(" {2,}", " ", "".join(out)).strip()


def drop_period(text: str) -> str:
    """Drop one trailing period (and any space before it), which is not part of a title or name."""
    return text[:-1].rstrip() if text.endswith(".") else text


def has_control(text: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in text)


def parse(raw: str):
    """Return (positions, problems, warnings).

    positions: list of {"title", "line", "number", "candidates": [(name, line), ...]}
    problems / warnings: lists of (line, code, detail)
    """
    positions = []
    problems = []
    warnings = []
    current = None
    in_list = False  # True once the Candidate(s): header of the current position was seen

    for lineno, original in enumerate(raw.splitlines(), start=1):
        line = clean(original)
        if not line:
            continue

        m = _POSITION_RE.match(line)
        if m:
            title = drop_period(m.group(2).strip()).strip()
            current = {"title": title, "line": lineno, "number": int(m.group(1)), "candidates": []}
            positions.append(current)
            in_list = False
            if not title:
                problems.append((lineno, "empty_title", "position has no title"))
            elif has_control(title):
                problems.append((lineno, "control_character", "title has a control character"))
            continue

        h = _HEADER_RE.match(line)
        if h:
            if current is None:
                problems.append((lineno, "candidates_without_position", "Candidate line before any position"))
                continue
            if in_list:
                problems.append((lineno, "duplicate_candidates_header",
                                 "second Candidate(s): line in one position"))
                continue
            in_list = True
            first = drop_period(h.group(1).strip()).strip()
            if not first:
                problems.append((lineno, "empty_first_candidate",
                                 "no name after Candidate(s): on the same line"))
            else:
                current["candidates"].append((first, lineno))
            continue

        if current is None:
            problems.append((lineno, "text_before_first_position", "line is not a numbered position"))
            continue
        if not in_list:
            problems.append((lineno, "line_before_candidates",
                             "expected Candidate(s): after the position line"))
            continue
        name = drop_period(line).strip()
        if not name:
            problems.append((lineno, "empty_name", "name is empty after cleaning"))
        else:
            current["candidates"].append((name, lineno))

    # Per-position and whole-file checks.
    seen_titles = {}
    for pos in positions:
        if not pos["candidates"] and pos["title"]:
            problems.append((pos["line"], "position_without_candidates", "position has no candidate"))
        key = unicodedata.normalize("NFC", pos["title"])
        if pos["title"]:
            if key in seen_titles:
                problems.append((pos["line"], "duplicate_title",
                                 f"same title as the position on line {seen_titles[key]}"))
            else:
                seen_titles[key] = pos["line"]
        seen_names = {}
        seen_folded = {}
        for name, lineno in pos["candidates"]:
            if has_control(name):
                problems.append((lineno, "control_character", "name has a control character"))
                continue
            if name.casefold() in _ABSTAIN_WORDS:
                problems.append((lineno, "abstain_choice", "the app allows no Abstain or Against choice"))
                continue
            nk = unicodedata.normalize("NFC", name)
            if nk in seen_names:
                problems.append((lineno, "duplicate_name",
                                 f"same name as line {seen_names[nk]} in this position"))
                continue
            seen_names[nk] = lineno
            fk = nk.casefold()
            if fk in seen_folded:
                warnings.append((lineno, "case_variant_name",
                                 f"differs only in case from line {seen_folded[fk]}; the app accepts both"))
            else:
                seen_folded[fk] = lineno

    for index, pos in enumerate(positions, start=1):
        if pos["number"] != index:
            warnings.append((pos["line"], "number_out_of_sequence",
                             f"typed number {pos['number']} but it is position {index} in list order"))
    return positions, problems, warnings


def build_ballot(positions):
    return [
        {
            "title": pos["title"],
            "display_order": i,
            "choices": [
                {"label": name, "display_order": j}
                for j, (name, _line) in enumerate(pos["candidates"], start=1)
            ],
        }
        for i, pos in enumerate(positions, start=1)
    ]


def default_output(path: str) -> str:
    base, _ext = os.path.splitext(path)
    return base + ".ballot.json"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Make the /admin/ballot JSON from a text list.")
    ap.add_argument("input", help="text file of positions and candidates")
    ap.add_argument("-o", "--output", help="output file (default: NAME.ballot.json beside the input)")
    ap.add_argument("--force", action="store_true", help="overwrite an existing output file")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0

    out_path = args.output or default_output(args.input)
    try:
        if os.path.exists(out_path) and os.path.samefile(out_path, args.input):
            print("problem: output_is_input: the output file may not be the input file")
            return 1
    except OSError:
        pass
    if os.path.abspath(out_path) == os.path.abspath(args.input):
        print("problem: output_is_input: the output file may not be the input file")
        return 1
    if os.path.exists(out_path) and not args.force:
        print(f"problem: output_exists: {out_path} already exists (use --force to replace it)")
        return 1

    try:
        with open(args.input, "rb") as f:
            data = f.read()
    except OSError as e:
        print(f"problem: input_unreadable: {e.strerror or 'cannot read the input file'}")
        return 1
    try:
        raw = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        bad_line = data[:e.start].count(b"\n") + 1
        print(f"problem: encoding_unreadable: line {bad_line}: not UTF-8; save the text file as UTF-8")
        return 1

    positions, problems, warnings = parse(raw)
    if not positions and not problems:
        problems.append((0, "no_positions", "no numbered position found"))

    print(f"positions: {len(positions)}")
    for i, pos in enumerate(positions, start=1):
        print(f"  {i}. {pos['title']}: {len(pos['candidates'])} candidate(s)")
    unopposed = [p for p in positions if len(p["candidates"]) == 1]
    print(f"unopposed positions (one candidate): {len(unopposed)}")
    if unopposed:
        print("  The app accepts these. Voters see the sole candidate pre-selected and locked;")
        print("  the ballot still records that selection and the tally equals ballots cast.")
        for p in unopposed:
            print(f"  - {p['title']}")
    for lineno, code, detail in warnings:
        print(f"warning: line {lineno}: {code}: {detail}")
    for lineno, code, detail in problems:
        print(f"problem: line {lineno}: {code}: {detail}")

    if problems:
        print(f"{len(problems)} problem(s); no file written.")
        return 1

    ballot = build_ballot(positions)
    try:
        with open(out_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(ballot, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except OSError as e:
        print(f"problem: output_unwritable: {e.strerror or 'cannot write the output file'}")
        return 1
    print(f"written: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
