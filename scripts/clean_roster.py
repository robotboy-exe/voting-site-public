#!/usr/bin/env python3
"""Clean an uncleaned voter roster into the exact file the admin roster upload accepts.

Operator tool for Termux on a phone. Python standard library only (no pip installs).

    python3 scripts/clean_roster.py roster.xlsx                  # writes roster.cleaned.csv
    python3 scripts/clean_roster.py a.xlsx b.txt c.pdf -o ALL.csv   # merge several files

Input: one or more files in any mix of
  CSV/xlsx  header row required (found by name, any column order). xlsx is read with zipfile and
            xml.etree only (first worksheet, or --sheet N).
  TXT       layout detected and reported: delimited (tab, pipe, semicolon, comma) with or without a
            header, columns separated by runs of spaces, or single-space lines. Matric number and
            name are found by shape when there is no header.
  PDF       text taken with the `pdftotext -layout` command from Termux's poppler package
            (`pkg install poppler`); no Python PDF library. Repeated page headers, footers and
            page numbers are removed; a name wrapped onto the next line is joined to its row.
Output: one UTF-8 CSV with the single header `matric_number,name`, one voter per line, matric
numbers and names already in the database's canonical form (see mirrored rules below).
Names are kept as written: only stray whitespace is trimmed and runs of spaces collapsed; nothing
is reordered or recased. The input files are opened read-only and never modified. An existing
output file is never overwritten unless --force is given, and the output path may not be an input.
A matric number found in several files is kept once when the name agrees; when names disagree
every row of it is held back and listed. The summary reports, per file, rows read and rows
contributed, and across files the matric numbers present in more than one file and how many of
those have conflicting names.

PRIVACY: this program never prints, logs or writes a name or a matric number to the terminal
or to any report. The summary shows counts and, for problem rows, only the line number and a
reason code. Exceptions are reduced to a reason code so no tool message can carry row data.

Mirrored rules (kept in step with the database by tests/test_t256_clean_roster.py, which
compares this module with internal_normalize_matric / internal_normalize_name on a corpus):

  trim set   db/migrations/0009 internal_trim_unicode: ASCII whitespace controls, space,
             U+00A0, U+1680, U+2000-U+200A, U+2028, U+2029, U+202F, U+205F, U+3000, U+FEFF.
  matric     db/migrations/0009 internal_normalize_matric: upper(trim(NFKC(x))), non-empty.
             upper() is one-to-one per character (PostgreSQL libc/builtin locale), so a
             character whose Python uppercase is longer, such as U+00DF, is left as it is.
  name       db/migrations/0053 internal_normalize_name: NFC(trim(x)), 1 to 200 characters,
             no U+0001-U+001F, U+007F-U+009F, U+2028, U+2029; case preserved.
  upload     app/admin/routes.py roster_import: header exactly matric_number,name; every row
             has both; a repeated matric (after normalization) in one file is a conflict.

Exit codes: 0 clean file written; 2 file written but some rows were held back (listed by line
number and reason code, none dropped silently); 1 fatal, no file written.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

HEADER = ["matric_number", "name"]
MAX_UPLOAD_BYTES = 2 * 1024 * 1024  # app/admin/routes.py roster_import limit
MAX_NAME_CHARS = 200
MAX_INPUT_BYTES = 50 * 1024 * 1024  # refuse absurd inputs before reading them
MAX_XML_BYTES = 50 * 1024 * 1024  # uncompressed size cap per xlsx part

# internal_trim_unicode (db/migrations/0009), character for character.
TRIM_CHARS = (
    " \t\n\x0b\x0c\r  "
    "           "
    "    　﻿"
)
# internal_normalize_name rejects these (db/migrations/0053).
_NAME_FORBIDDEN = re.compile("[\u0001-\u001f\u007f-\u009f  ]")


class Fatal(Exception):
    """A whole-file failure. Carries only a reason code, never row data."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- rules

def trim_unicode(text: str) -> str:
    return text.strip(TRIM_CHARS)


def _simple_upper(text: str) -> str:
    """Per-character (one-to-one) uppercase, as PostgreSQL's libc and builtin providers do.

    str.upper() also expands characters (U+00DF becomes "SS"); PostgreSQL's upper() does not.
    """
    out = []
    for ch in text:
        up = ch.upper()
        out.append(up if len(up) == 1 else ch)
    return "".join(out)


def normalize_matric(text: str) -> str:
    """Mirror of internal_normalize_matric: upper(trim(NFKC(x)))."""
    return _simple_upper(trim_unicode(unicodedata.normalize("NFKC", text or "")))


def normalize_name(text: str | None) -> str | None:
    """Mirror of internal_normalize_name: None when the database would return NULL."""
    if text is None:
        return None
    norm = unicodedata.normalize("NFC", trim_unicode(text))
    if not 1 <= len(norm) <= MAX_NAME_CHARS or _NAME_FORBIDDEN.search(norm):
        return None
    return norm


# ----------------------------------------------------------------- column detection

def _key(cell: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", cell).casefold())


_MATRIC_KEYS = {
    "matric", "matricno", "matricnumber", "matricnum", "matriculation",
    "matriculationno", "matriculationnumber", "matricnos",
}
_NAME_KEYS = {
    "name", "names", "fullname", "fullnames", "studentname", "studentsname",
    "nameofstudent", "voter", "votername",
}


def find_columns(cells: list[str]) -> tuple[int, int] | None:
    """Return (matric_index, name_index) when the row is a recognisable header, else None."""
    matric = [i for i, c in enumerate(cells) if _key(c) in _MATRIC_KEYS]
    name = [i for i, c in enumerate(cells) if _key(c) in _NAME_KEYS]
    if len(matric) == 1 and len(name) == 1:
        return matric[0], name[0]
    if len(matric) > 1 or len(name) > 1:
        raise Fatal("header_ambiguous")
    return None


# -------------------------------------------------------------------------- readers
# A reader yields (line_number, cells) where cells is a list of str.

def decode_bytes(raw: bytes) -> tuple[str, str]:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-bom"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeError:
            raise Fatal("encoding_unreadable") from None
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeError:
        pass
    try:
        return raw.decode("cp1252"), "windows-1252"
    except UnicodeError:
        raise Fatal("encoding_unreadable") from None


def _pick_delimiter(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            counts = {d: line.count(d) for d in (",", ";", "\t")}
            best = max(counts, key=lambda d: counts[d])
            return best if counts[best] else ","
    return ","


def read_csv_rows(raw: bytes):
    text, encoding = decode_bytes(raw)
    delimiter = _pick_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows = []
    try:
        while True:
            start = reader.line_num + 1
            try:
                cells = next(reader)
            except StopIteration:
                break
            rows.append((start, cells))
    except csv.Error:
        raise Fatal("csv_malformed") from None
    names = {",": "comma", ";": "semicolon", "\t": "tab"}
    return rows, {"encoding": encoding, "delimiter": names[delimiter], "format": "csv"}


_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        info = zf.getinfo(name)
    except KeyError:
        raise Fatal("xlsx_unreadable") from None
    if info.file_size > MAX_XML_BYTES:
        raise Fatal("xlsx_too_large")
    data = zf.read(name)
    # Refuse entity declarations (billion-laughs); real spreadsheets never contain them.
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise Fatal("xlsx_unsafe")
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        raise Fatal("xlsx_unreadable") from None


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        raise Fatal("xlsx_unreadable")
    n = 0
    for ch in letters.group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _text_of(node: ET.Element) -> str:
    """Concatenate <t> text, skipping phonetic runs (<rPh>)."""
    parts = []
    for t in node.iter("{%s}t" % _NS["m"]):
        parts.append(t.text or "")
    for ph in node.iter("{%s}rPh" % _NS["m"]):
        for t in ph.iter("{%s}t" % _NS["m"]):
            if t.text and parts and parts[-1] == t.text:
                parts.pop()
    return "".join(parts)


def _plain_number(text: str) -> str:
    """Spreadsheets store 2026001 as "2026001" or "2026001.0"; keep whole numbers whole."""
    if re.fullmatch(r"-?\d+\.0+", text):
        return text.split(".")[0]
    return text


def read_xlsx_rows(path: Path, sheet: int = 1):
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise Fatal("xlsx_unreadable") from None
    with zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            for si in _xml(zf, "xl/sharedStrings.xml").findall("m:si", _NS):
                shared.append(_text_of(si))
        wb = _xml(zf, "xl/workbook.xml")
        sheets = wb.findall("m:sheets/m:sheet", _NS)
        if not 1 <= sheet <= len(sheets):
            raise Fatal("sheet_not_found")
        rid = sheets[sheet - 1].get(_REL)
        target = None
        for rel in _xml(zf, "xl/_rels/workbook.xml.rels").findall(_PKG_REL + "Relationship"):
            if rel.get("Id") == rid:
                target = rel.get("Target")
        if not target:
            raise Fatal("xlsx_unreadable")
        part = target.lstrip("/") if target.startswith("/") else "xl/" + target
        ws = _xml(zf, part)
        rows = []
        for row in ws.findall("m:sheetData/m:row", _NS):
            number = int(row.get("r") or (rows[-1][0] + 1 if rows else 1))
            cells: list[str] = []
            for c in row.findall("m:c", _NS):
                idx = _col_index(c.get("r") or "")
                if idx > 500:
                    raise Fatal("xlsx_unreadable")
                while len(cells) <= idx:
                    cells.append("")
                kind = c.get("t")
                v = c.find("m:v", _NS)
                if kind == "s":
                    try:
                        value = shared[int(v.text)] if v is not None and v.text else ""
                    except (ValueError, IndexError):
                        raise Fatal("xlsx_unreadable") from None
                elif kind == "inlineStr":
                    node = c.find("m:is", _NS)
                    value = _text_of(node) if node is not None else ""
                elif kind in ("str", "e"):
                    value = (v.text or "") if v is not None else ""
                elif kind == "b":
                    value = ""
                else:
                    value = _plain_number((v.text or "") if v is not None else "")
                cells[idx] = value
            rows.append((number, cells))
    return rows, {"encoding": "n/a", "delimiter": "n/a", "format": "xlsx"}


# --------------------------------------------------------------- per-file extraction
# Every reader ends in a "file result": a dict of counts plus `entries`, a list of
# [location, raw_matric, raw_name, bad_code] in file order. A location is a line number, a
# spreadsheet row number, or (page, line) for PDF text. Nothing here is ever printed.

_SERIAL = re.compile(r"^\d{1,4}[.)]?$")
_MATRIC_TOKEN = re.compile(r"^(?=[^\s]*\d)[A-Za-z0-9][A-Za-z0-9/_.\-]{3,}$")
# Known roster pattern (a hint, never a requirement): ART or UB, any case, then exactly 7 digits.
# It lets a matric number be found even when the name is stuck to it with no space.
_KNOWN_MATRIC = re.compile(r"(?:ART|UB)\d{7}(?!\d)", re.IGNORECASE)
_DATE = re.compile(r"^\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}$")
_PAGE_NO = re.compile(r"^\W*(page\s*)?\d{1,4}(\s*(of|/)\s*\d{1,4})?\W*$", re.IGNORECASE)
_INNER_WS = re.compile("[ \t   -   　]+")


def collapse_ws(text: str) -> str:
    """Trim and turn every run of spaces inside a name into one space (stray whitespace only)."""
    return _INNER_WS.sub(" ", trim_unicode(text or ""))


def is_matric_token(token: str) -> bool:
    return bool(_MATRIC_TOKEN.match(token)) and not _SERIAL.match(token) and not _DATE.match(token)


def new_result(fmt: str) -> dict:
    return {"fmt": fmt, "encoding": "n/a", "layout": "", "entries": [], "blank": 0, "noise": 0,
            "rows_read": 0, "preamble": 0, "wrapped": [], "glued": [], "ignored": [], "columns": None}


HEADER_SCAN_ROWS = 50  # how many non-blank rows to search for the header before giving up


def extract_tabular(rows, info: dict, header_row: int | None = None,
                    matric_col: int | None = None, name_col: int | None = None) -> dict:
    """CSV and xlsx: the header row is searched for in the first rows (titles above it are skipped).

    header_row forces the header to the first non-blank row at or after that line/row number.
    matric_col and name_col (1-based) name the columns when the header text is not recognised.
    """
    fr = new_result(info["format"])
    fr["encoding"] = info["encoding"]
    fr["layout"] = "header row; delimiter: " + info["delimiter"] if info["delimiter"] != "n/a" else "header row"
    if (matric_col or name_col) and not (matric_col and name_col and header_row):
        raise Fatal("columns_need_header_row")
    if matric_col and (matric_col < 1 or name_col < 1 or matric_col == name_col):
        raise Fatal("columns_invalid")
    it = iter(rows)
    cols = None
    seen = 0
    for line, cells in it:
        if not any(trim_unicode(c) for c in cells):
            continue
        seen += 1
        if header_row is not None:
            if line < header_row:
                fr["preamble"] += 1
                continue
            cols = (matric_col - 1, name_col - 1) if matric_col else find_columns(cells)
            if cols is None:
                raise Fatal("header_missing")
            fr["header_at"] = line
            break
        cols = find_columns(cells)
        if cols is not None:
            fr["header_at"] = line
            break
        fr["preamble"] += 1
        if seen >= HEADER_SCAN_ROWS:
            break
    if cols is None:
        raise Fatal("header_missing" if seen else "file_empty")
    fr["columns"] = (cols[0] + 1, cols[1] + 1)
    mi, ni = cols
    for line, cells in it:
        if not any(trim_unicode(c) for c in cells):
            fr["blank"] += 1
            continue
        try:
            repeated = find_columns(cells) is not None
        except Fatal:
            repeated = True
        if repeated:  # the header again, e.g. two exports pasted together
            fr["noise"] += 1
            continue
        fr["rows_read"] += 1
        fr["entries"].append([line, cells[mi] if mi < len(cells) else "",
                              cells[ni] if ni < len(cells) else "", None])
    return fr


def _split_cells(line: str, delimiter: str | None) -> list[str]:
    if delimiter:
        try:
            return [c.strip() for c in next(csv.reader([line], delimiter=delimiter))]
        except (csv.Error, StopIteration):
            return [c.strip() for c in line.split(delimiter)]
    return [c for c in re.split(r"\t|\s{2,}", line.strip()) if c]


def _parse_data_line(line: str, delimiter: str | None):
    """Heuristic row parse. Returns ('row', matric, name, name_col, via, n_other, glued) | ('bad', code) | None."""
    known = list(_KNOWN_MATRIC.finditer(line))
    if len(known) > 1 and len({m.group().upper() for m in known}) > 1:
        return ("bad", "ambiguous_matric")
    if known:
        m = known[0]
        before, after = line[:m.start()], line[m.end():]
        glued = bool((before and before[-1].isalnum()) or (after and after[0].isalnum()))
        rest = _split_cells(before + (delimiter or "  ") + after, delimiter)
        others = [c for c in rest if c and not _SERIAL.match(c)]
        if any(re.search(r"\d", c) for c in others):
            return ("bad", "ambiguous_columns")
        name_col = line.find(others[0]) if others else -1
        return ("row", m.group(), " ".join(others), name_col, "known pattern", len(others), glued)
    cells = _split_cells(line, delimiter)
    via = "cells"
    matric_at = [i for i, c in enumerate(cells) if is_matric_token(c)]
    if not delimiter and (len(cells) < 2 or not matric_at):
        cells = line.split()
        via = "words"
        matric_at = [i for i, c in enumerate(cells) if is_matric_token(c)]
    if not matric_at:
        return None
    if len(matric_at) > 1:
        return ("bad", "ambiguous_matric")
    others = [c for i, c in enumerate(cells) if i != matric_at[0] and c and not _SERIAL.match(c)]
    if any(re.search(r"\d", c) for c in others):
        return ("bad", "ambiguous_columns")
    name_col = line.find(others[0]) if others else -1
    return ("row", cells[matric_at[0]], " ".join(others), name_col, via, len(others), False)


def _has_matric(line: str) -> bool:
    """True when any word, or any piece between delimiter characters, looks like a matric number."""
    return bool(_KNOWN_MATRIC.search(line)) or any(is_matric_token(t) for t in re.split(r"[\s|;,]+", line))


def _is_header_text(line: str) -> bool:
    k = _key(line)
    return "matric" in k and "name" in k and not _has_matric(line)


def extract_text(text: str, fmt: str, encoding: str) -> dict:
    """TXT and PDF text: detect the layout, drop repeated headers/footers, join wrapped rows."""
    fr = new_result(fmt)
    fr["encoding"] = encoding
    is_pdf = fmt == "pdf"
    lines = []  # (loc, text, page, at_page_edge)
    offset = 0
    page_count = 0
    for pi, page in enumerate(text.split("\f"), 1):
        plines = page.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if not any(l.strip() for l in plines):
            offset += len(plines) - 1
            continue
        page_count += 1
        nonblank = [i for i, l in enumerate(plines) if l.strip()]
        edge = set(nonblank[:4]) | set(nonblank[-4:])
        for i, l in enumerate(plines):
            lines.append(((pi, i + 1) if is_pdf else offset + i + 1, l, pi, i in edge))
        offset += len(plines) - 1
    nonblank_lines = [l for _, l, _, _ in lines if l.strip()]
    if not nonblank_lines:
        raise Fatal("pdf_no_text" if is_pdf else "file_empty")

    # Layout: a delimiter that puts one matric number alone in a cell on most data lines, else spaces.
    data_lines = [l for l in nonblank_lines if _has_matric(l)]
    if not data_lines:
        raise Fatal("no_rows_found")
    delimiter, best = None, 0.6
    names = {"\t": "tab", "|": "pipe", ";": "semicolon", ",": "comma"}
    for d in ("\t", "|", ";", ","):
        ok = sum(1 for l in data_lines
                 if len(_split_cells(l, d)) >= 2 and any(is_matric_token(c) for c in _split_cells(l, d)))
        if ok / len(data_lines) >= best:
            delimiter, best = d, ok / len(data_lines)
    cols = None
    if delimiter:
        for l in nonblank_lines:
            if _is_header_text(l):
                cols = find_columns(_split_cells(l, delimiter))
                if cols:
                    break
    if delimiter and cols:
        fr["layout"] = f"delimited by {names[delimiter]}, with header row"
        fr["columns"] = (cols[0] + 1, cols[1] + 1)
    elif delimiter:
        fr["layout"] = f"delimited by {names[delimiter]}, no header row (matric and name found by shape)"

    # Header/footer lines that repeat at the top or bottom of several pages (never data rows).
    edge_pages: dict[str, set] = {}
    for loc, l, pi, edge_flag in lines:
        if edge_flag and l.strip() and not _has_matric(l):
            edge_pages.setdefault(re.sub(r"\d+", "#", " ".join(l.lower().split())), set()).add(pi)
    repeated = {k for k, pg in edge_pages.items() if len(pg) >= 2}

    entries = fr["entries"]
    prev = None  # [entry, name_col]
    via_count = {"cells": 0, "words": 0, "known pattern": 0}
    name_cells_max = 0
    for loc, l, pi, edge_flag in lines:
        if not l.strip():
            fr["blank"] += 1
            continue
        has_matric = _has_matric(l)
        key = re.sub(r"\d+", "#", " ".join(l.lower().split()))
        if not has_matric and (_PAGE_NO.match(l.strip()) or _is_header_text(l) or
                               (edge_flag and key in repeated)):
            fr["noise"] += 1
            continue
        if cols:
            cells = _split_cells(l, delimiter)
            try:
                if find_columns(cells) is not None:
                    fr["noise"] += 1
                    continue
            except Fatal:
                fr["noise"] += 1
                continue
            fr["rows_read"] += 1
            mi, ni = cols
            entries.append([loc, cells[mi] if mi < len(cells) else "",
                            cells[ni] if ni < len(cells) else "", None])
            continue
        parsed = _parse_data_line(l, delimiter)
        if parsed is not None and parsed[0] == "bad":
            fr["rows_read"] += 1
            entries.append([loc, "", "", parsed[1]])
            prev = None
            continue
        if parsed is not None:
            _, matric, name, name_col, via, n_other, glued = parsed
            fr["rows_read"] += 1
            via_count[via] = via_count.get(via, 0) + 1
            if glued:
                fr["glued"].append(loc)
            name_cells_max = max(name_cells_max, n_other)
            entry = [loc, matric, name, None]
            entries.append(entry)
            prev = [entry, name_col]
            continue
        # No matric number on this line: a wrapped name, or text that is not a row.
        indent = len(l) - len(l.lstrip())
        if (prev is not None and not re.search(r"\d", l) and
                (not prev[0][2] or (prev[1] > 0 and indent > 0 and indent >= prev[1] - 1))):
            prev[0][2] = (prev[0][2] + " " + l.strip()).strip()
            fr["wrapped"].append(loc)
        elif not entries:
            fr["preamble"] += 1
        else:
            fr["ignored"].append(loc)
    if not fr["layout"]:
        main = max(via_count, key=lambda k: via_count[k])
        fr["layout"] = {"cells": "columns separated by spaces or tabs",
                        "words": "words separated by single spaces",
                        "known pattern": "lines with an ART/UB + 7 digit matric number"}[main] \
            + ", no header row (matric and name found by shape)"
    if via_count["known pattern"]:
        fr["layout"] += f"; {via_count['known pattern']} rows recognised by the ART/UB + 7 digits pattern"
    if name_cells_max > 1:
        fr["layout"] += f"; name built from up to {name_cells_max} text columns joined in order"
    if not entries:
        raise Fatal("no_rows_found")
    return fr


def read_pdf_text(path: Path) -> str:
    exe = shutil.which("pdftotext")
    if not exe:
        raise Fatal("pdftotext_missing")
    try:
        proc = subprocess.run([exe, "-layout", "-enc", "UTF-8", str(path), "-"],
                              capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise Fatal("pdf_unreadable") from None
    if proc.returncode != 0:
        raise Fatal("pdf_unreadable")
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeError:
        raise Fatal("pdf_unreadable") from None
    if not text.strip():
        raise Fatal("pdf_no_text")  # a scanned image: there is no text layer to read
    return text


def load_file(path: Path, sheet: int, tab: dict | None = None) -> dict:
    tab = tab or {}
    try:
        size = path.stat().st_size
    except OSError:
        raise Fatal("input_unreadable") from None
    if not path.is_file():
        raise Fatal("input_not_a_file")
    if size > MAX_INPUT_BYTES:
        raise Fatal("input_too_large")
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
    except OSError:
        raise Fatal("input_unreadable") from None
    suffix = path.suffix.lower()
    if head.startswith(b"%PDF"):
        return extract_text(read_pdf_text(path), "pdf", "utf-8")
    if head.startswith(b"PK") and suffix in (".xlsx", ".xlsm", ".csv", ".txt", ""):
        return extract_tabular(*read_xlsx_rows(path, sheet), **tab)
    if head.startswith(b"\xd0\xcf\x11\xe0") or suffix == ".xls":
        raise Fatal("xls_unsupported")  # legacy binary Excel: save as CSV or .xlsx
    if suffix in (".xlsx", ".xlsm"):
        raise Fatal("xlsx_unreadable")
    if suffix == ".pdf":
        raise Fatal("pdf_unreadable")
    try:
        raw = path.read_bytes()
    except OSError:
        raise Fatal("input_unreadable") from None
    if suffix == ".csv":
        return extract_tabular(*read_csv_rows(raw), **tab)
    text, encoding = decode_bytes(raw)
    return extract_text(text, "txt", encoding)


# ------------------------------------------------------------------- clean and merge

def merge_files(results):
    """Normalise every file's entries and merge. Returns (kept, report).

    report holds only counts, locations and reason codes: never a name or a matric number.
    """
    rep = {"invalid": [], "files": [], "groups_multi": 0, "multi_by_count": {},
           "multi_conflicts": 0, "identical_within": 0, "identical_across": 0,
           "conflict_groups": [], "overlap": {}}
    groups: dict[str, list] = {}
    per_file_matrics = []
    for fi, fr in enumerate(results):
        valid = 0
        mset = set()
        for loc, raw_m, raw_n, bad in fr["entries"]:
            if bad:
                rep["invalid"].append((fi, loc, bad))
                continue
            if not trim_unicode(raw_n):  # CSV/xlsx: "ART1234567Ada Synthetic" in the matric cell alone
                km = _KNOWN_MATRIC.search(raw_m or "")
                if km and (raw_m or "").strip() != km.group():
                    raw_n, raw_m = raw_m[:km.start()] + " " + raw_m[km.end():], km.group()
                    fr["glued"].append(loc)
            matric = normalize_matric(raw_m)
            name = normalize_name(collapse_ws(raw_n))
            reasons = []
            if not matric:
                reasons.append("matric_missing")
            if name is None:
                reasons.append("name_missing" if not trim_unicode(raw_n) else "name_invalid")
            if reasons:
                rep["invalid"].append((fi, loc, "+".join(reasons)))
                continue
            valid += 1
            mset.add(matric)
            groups.setdefault(matric, []).append((fi, loc, name))
        per_file_matrics.append(mset)
        rep["files"].append({"valid": valid, "in_output": 0})

    kept = []
    for matric, members in groups.items():
        files = {fi for fi, _, _ in members}
        names = {n for _, _, n in members}
        if len(files) > 1:
            rep["groups_multi"] += 1
            rep["multi_by_count"][len(files)] = rep["multi_by_count"].get(len(files), 0) + 1
            if len(names) > 1:
                rep["multi_conflicts"] += 1
        if len(names) > 1:
            rep["conflict_groups"].append([(fi, loc) for fi, loc, _ in members])
            continue
        kept.append((matric, members[0][2]))
        rep["files"][members[0][0]]["in_output"] += 1
        within = len(members) - len(files)
        rep["identical_within"] += within
        rep["identical_across"] += len(files) - 1
    for a in range(len(results)):
        for b in range(a + 1, len(results)):
            rep["overlap"][(a, b)] = len(per_file_matrics[a] & per_file_matrics[b])
    return kept, rep


# ----------------------------------------------------------------------------- main

def _encode_output(kept) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(kept)
    return buf.getvalue().encode("utf-8")


def write_output(path: Path, data: bytes, force: bool) -> None:
    if path.exists() and not force:
        raise Fatal("output_exists")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".roster-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise Fatal("output_unwritable") from None


MESSAGES = {
    "pdftotext_missing": "PDF input needs the pdftotext command. In Termux run: pkg install poppler",
    "pdf_no_text": "this PDF has no text layer (a scan). Export the roster as text, CSV or xlsx instead",
    "pdf_unreadable": "pdftotext could not read this PDF (damaged or password protected)",
    "xls_unsupported": "old binary .xls is not supported: save it as .xlsx or CSV",
    "header_missing": "no matric/name header row found in the first %d rows (CSV and xlsx need one). "
    "If you know its row number use --header-row N; if its text is unusual also add --matric-col N --name-col N" % HEADER_SCAN_ROWS,
    "columns_need_header_row": "--matric-col and --name-col must be given together with --header-row",
    "columns_invalid": "--matric-col and --name-col must be different numbers from 1 up",
    "no_rows_found": "no line with a matric number was found",
}


def _loc(fr_index: int, loc, multi: bool) -> str:
    where = f"page {loc[0]} line {loc[1]}" if isinstance(loc, tuple) else f"line {loc}"
    return f"file {fr_index + 1} {where}" if multi else where


def run(argv: list[str], out=sys.stdout, err=sys.stderr) -> int:
    parser = argparse.ArgumentParser(
        description="Clean one or more voter roster files (CSV, TXT, xlsx, PDF) into one "
        "matric_number,name CSV. Prints counts and line numbers only, never names or matric numbers."
    )
    parser.add_argument("inputs", type=Path, nargs="+", metavar="input")
    parser.add_argument("-o", "--output", type=Path,
                        help="default: <input>.cleaned.csv, or roster.cleaned.csv beside the first of several")
    parser.add_argument("--sheet", type=int, default=1, help="xlsx worksheet number (default 1)")
    parser.add_argument("--force", action="store_true", help="overwrite an existing output file")
    parser.add_argument("--header-row", type=int, help="CSV/xlsx: line or row number of the header "
                        "(default: searched for in the first %d rows)" % HEADER_SCAN_ROWS)
    parser.add_argument("--matric-col", type=int, help="CSV/xlsx: matric number column, 1 = first "
                        "(needs --header-row and --name-col)")
    parser.add_argument("--name-col", type=int, help="CSV/xlsx: name column, 1 = first")
    args = parser.parse_args(argv)
    multi = len(args.inputs) > 1
    tab = {"header_row": args.header_row, "matric_col": args.matric_col, "name_col": args.name_col}
    current = None

    try:
        first = args.inputs[0]
        dest = args.output or (first.with_name(first.stem + ".cleaned.csv") if not multi
                               else first.with_name("roster.cleaned.csv"))
        try:
            resolved = [p.resolve() for p in args.inputs]
            if len(set(resolved)) != len(resolved):
                raise Fatal("input_repeated")
            if dest.resolve() in resolved:
                raise Fatal("output_is_input")
        except OSError:
            raise Fatal("input_unreadable") from None
        results = []
        for fi, path in enumerate(args.inputs):
            current = fi
            results.append(load_file(path, args.sheet, tab))
        current = None
        kept, rep = merge_files(results)
        if not kept:
            raise Fatal("no_valid_rows")
        data = _encode_output(kept)
        if len(data) > MAX_UPLOAD_BYTES:
            raise Fatal("output_over_2mb")
        write_output(dest, data, args.force)
    except Fatal as exc:
        where = f" in file {current + 1}" if multi and current is not None else ""
        msg = f": {MESSAGES[exc.code]}" if exc.code in MESSAGES else ""
        print(f"FAILED: {exc.code}{where}{msg} (no file written)", file=err)
        return 1
    except Exception as exc:  # never let a library message (which may hold row data) escape
        print(f"FAILED: internal_error {type(exc).__name__} (no file written)", file=err)
        return 1

    ignored = sum(len(fr["ignored"]) for fr in results)
    held = len(rep["invalid"]) + sum(len(g) for g in rep["conflict_groups"])
    for fi, fr in enumerate(results):
        prefix = f"file {fi + 1}: " if multi else ""
        print(f"{prefix}format: {fr['fmt']}  encoding: {fr['encoding']}  layout: {fr['layout']}", file=out)
        if fr.get("header_at"):
            print(f"  header row found at line/row {fr['header_at']}", file=out)
        if fr["columns"]:
            print(f"  columns used: matric_number=column {fr['columns'][0]}, name=column {fr['columns'][1]}", file=out)
        print(f"  data rows read: {fr['rows_read']}  blank rows skipped: {fr['blank']}", file=out)
        if fr["noise"]:
            print(f"  repeated header/footer/page-number lines removed: {fr['noise']}", file=out)
        if fr["preamble"]:
            print(f"  title lines before the {'header' if fr.get('header_at') else 'first row'} skipped: {fr['preamble']}", file=out)
        if fr["glued"]:
            print(f"  matric numbers split from a name with no space between: {len(fr['glued'])}", file=out)
        if fr["wrapped"]:
            print(f"  wrapped name lines joined to the row above: {len(fr['wrapped'])}", file=out)
        stats = rep["files"][fi]
        print(f"  valid rows: {stats['valid']}  rows in output taken from this file: {stats['in_output']}", file=out)
    print(f"identical duplicate rows dropped: {rep['identical_within'] + rep['identical_across']}", file=out)
    if multi:
        print(f"  of which the same matric and name in different files: {rep['identical_across']}", file=out)
        print("cross-file report:", file=out)
        print(f"  matric numbers present in more than one file: {rep['groups_multi']}", file=out)
        for n in sorted(rep["multi_by_count"]):
            print(f"    present in {n} files: {rep['multi_by_count'][n]}", file=out)
        print(f"  of those, with conflicting names: {rep['multi_conflicts']}", file=out)
        for (a, b), n in rep["overlap"].items():
            print(f"  files {a + 1} and {b + 1} share {n} matric numbers "
                  f"(file {a + 1} has {rep['files'][a]['valid']} valid rows, file {b + 1} has {rep['files'][b]['valid']})", file=out)
    print(f"rows written: {len(kept)}", file=out)
    print(f"rows held back (not in output): {held}", file=out)
    if rep["invalid"]:
        print("invalid rows (location: reason):", file=out)
        for fi, loc, code in rep["invalid"]:
            print(f"  {_loc(fi, loc, multi)}: {code}", file=out)
    if rep["conflict_groups"]:
        print("conflicting duplicates (same matric, different name; all held back):", file=out)
        for n, members in enumerate(rep["conflict_groups"], 1):
            if multi:
                where = ", ".join(_loc(fi, loc, True) for fi, loc in members)
            else:
                where = "lines " + ", ".join(str(loc) for _, loc in members)
            print(f"  group {n}: {where}: conflicting_duplicate", file=out)
    if ignored:
        print("text lines that are not rows and were not joined (check them, location: reason):", file=out)
        for fi, fr in enumerate(results):
            for loc in fr["ignored"]:
                print(f"  {_loc(fi, loc, multi)}: line_ignored", file=out)
    wrapped_any = [(fi, loc) for fi, fr in enumerate(results) for loc in fr["wrapped"]]
    if wrapped_any:
        print("wrapped lines joined to the row above (check them, location: note):", file=out)
        for fi, loc in wrapped_any:
            print(f"  {_loc(fi, loc, multi)}: wrapped_joined", file=out)
    glued_any = [(fi, loc) for fi, fr in enumerate(results) for loc in fr["glued"]]
    if glued_any:
        print("matric numbers split from the name (no space between; check them, location: note):", file=out)
        for fi, loc in glued_any:
            print(f"  {_loc(fi, loc, multi)}: glued_split", file=out)
    print(f"cleaned file: {dest}", file=out)
    if held or ignored:
        print("RESULT: file written, but held-back rows or unplaced lines need a decision. Fix the source and rerun.", file=out)
        return 2
    print("RESULT: clean. Upload this file on the admin roster page.", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
