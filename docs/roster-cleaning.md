# Cleaning the roster in Termux (T256)

`scripts/clean_roster.py` turns your uncleaned roster into the one file the admin roster page
accepts: UTF-8 CSV, header `matric_number,name`, one voter per line, matric numbers and names
already in the form the database stores. Python standard library only: no Pillow, no `pip`.

It never changes your input file, never overwrites an existing output file (unless you add
`--force`), and **never prints or writes a name or matric number to the screen**. The summary
shows counts, and for a problem row only its line number and a reason code.

## Run it (Termux)

One time only: allow Termux to see your phone storage and install Python and the PDF reader
(`poppler` is only needed if one of your files is a PDF).

```bash
termux-setup-storage && pkg install -y python curl poppler
```

The helper is one file, `scripts/clean_roster.py`, standard library only: it needs no checkout of
the repo. The repository is private, so copy that one file to the phone (for example into the
Download folder, then `cp ~/storage/downloads/clean_roster.py .`), or fetch it with a read-only
GitHub token:

```bash
read -rs -p "GitHub read-only token: " T; echo
curl -fsSL -H "Authorization: Bearer $T" -H "Accept: application/vnd.github.raw" "https://api.github.com/repos/robotboy-exe/voting-site/contents/scripts/clean_roster.py?ref=master" -o clean_roster.py; unset T
```

Then clean one file, or several at once (they are merged into one):

```bash
python3 clean_roster.py ~/storage/downloads/roster.xlsx ~/storage/downloads/roster.txt ~/storage/downloads/roster.pdf -o ~/storage/downloads/roster.cleaned.csv
```

With one input the output goes beside it as `NAME.cleaned.csv`; with several and no `-o` it is
`roster.cleaned.csv` beside the first. Upload the cleaned file on the admin roster page.
To update the helper, fetch the file again. If a PDF is given and `pdftotext` is missing, the
helper stops and tells you to run `pkg install poppler`.

## What it accepts

* **CSV**: UTF-8 with or without BOM, UTF-16 with BOM, or Windows-1252 (Excel on Windows);
  comma, semicolon or tab separated; quoted fields; blank lines. A header row is required; it may
  sit below title rows (see Headers).
* **xlsx**: yes, first worksheet by default (`--sheet 2` for the second), read with `zipfile` and
  `xml.etree` only. Numeric matric cells (for example `2026001`) are kept as whole numbers. A header
  row is required (it may sit below title rows). Old binary `.xls` is refused (`xls_unsupported`): save as xlsx or CSV.
* **TXT**: the layout is detected and printed on the `layout:` line of the summary: delimited by
  tab, pipe, semicolon or comma (with or without a header row); columns separated by runs of
  spaces; or words separated by single spaces. Without a header the matric number is the one word
  that has digits and looks like a matric number, serial numbers (`1`, `12.`) and level columns
  (`100`) are ignored, and the rest of the line is the name, in the order written. Same encodings
  as CSV.
* **PDF**: text only (a scan has no text layer and is refused with `pdf_no_text`). The helper runs
  `pdftotext -layout`, then treats the result like TXT. Lines that repeat at the top or bottom of
  several pages (titles, column headers, "Page 2 of 9", print dates) are removed and counted. A
  name wrapped onto the next line, or a name on the line below its matric number, is joined to its
  row; every such join is listed by page and line so you can check it. Always read the counts
  against the size you expect: PDF text extraction is a best effort.
* **The `ART`/`UB` pattern** (a hint, not a rule): in TXT and PDF text, and in a CSV/xlsx matric cell
  whose name cell is empty, `ART` or `UB` in any case followed by exactly 7 digits is recognised as a
  matric number even when the name is stuck to it with no space (`ART1234567Ada Synthetic`,
  `Ada Syntheticub1234567`). Such rows are counted and every one is listed as `glued_split` so you
  can check it. Rows that do not match the pattern are still read by shape, and nothing rejects a
  matric number for not matching it.
* **Headers**: found by name, in any column order, ignoring case, spaces and punctuation
  (`Matric No.`, `matriculation number`, `Full Name`, `Student Name`, ...). Other columns are
  ignored. In CSV and xlsx the header is searched for in the first 50 non-blank rows, so title lines
  above it (a header on row 10, say) are skipped and counted; the summary prints
  `header row found at line/row N`. If it is further down use `--header-row N`. If its wording is
  not recognised, name the columns yourself: `--header-row 10 --matric-col 2 --name-col 3` (1 is
  the first column). Without a header the run stops (`header_missing`).

## Several files

You do not have to know whether they are the same roster or parts of one. The summary says:

* per file: rows read, valid rows, and how many output rows came from it first;
* the matric numbers present in more than one file, how many are in 2 or 3 files, and **how many of
  those have conflicting names**;
* for each pair of files, how many matric numbers they share.

Reading it: two copies of one roster show a share close to each file's row count and no conflicts;
three separate parts show shares near 0. The same matric with the same name in two files is kept
once. With different names, every row of that matric is held back and listed
(`group N: file 1 line 5, file 3 page 2 line 9`). Locations are line numbers (CSV/TXT), spreadsheet
row numbers (xlsx), or page and line (PDF).

## What it does to each row

Same rules as the app, mirrored from `db/migrations/0009` and `0053` and checked against the
database functions by `tests/test_t256_clean_roster.py`:

* matric: Unicode NFKC, trim Unicode whitespace, uppercase. Must not be empty.
* name: Unicode NFC after trim, 1 to 200 characters, no control characters. Names are kept exactly as
  written: stray spaces are trimmed and runs of spaces inside a name become one space, nothing is
  reordered or recased (`ADA` and `Ada` are different names and count as a conflict).

## Summary and exit codes

| Line in summary | Meaning |
| --- | --- |
| `rows written` | rows in the cleaned file |
| `identical duplicate rows dropped` | same matric and same name, in one file or across files: first kept |
| `invalid rows (line: reason)` | held back: `matric_missing`, `name_missing`, `name_invalid`, and for TXT/PDF `ambiguous_matric` (two matric-like words) or `ambiguous_columns` (digits left in the name part) |
| `conflicting duplicates ... group N: lines ...` | same matric, different names: **all** lines of the group held back, for you to decide |
| `glued_split` listing | matric number split from a name with no space between (ART/UB pattern): check these |
| `text lines that are not rows` | TXT/PDF lines after the first row that are neither a row, a repeated header/footer nor a wrapped name: listed as `line_ignored`; check them |

Exit code 0 means clean, 2 means the file was written but some rows were held back or some text lines could not be placed (fix the source and run again),
1 means nothing was written (reason code on screen, for example `output_exists`, `no_valid_rows`,
`encoding_unreadable`, `xlsx_unreadable`, `pdftotext_missing`, `pdf_no_text`, `header_missing`, `input_repeated`).

Two things the app does not check, so the helper does not either: the shape of a matric number
(only "not empty"), and whether a person is on the real register. Read the counts against the
size of the roster you expect.

Windows-1252 is a fallback: if the summary says `encoding: windows-1252` and you expected UTF-8,
re-save the source as UTF-8 and compare the counts.
