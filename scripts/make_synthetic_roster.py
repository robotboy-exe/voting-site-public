#!/usr/bin/env python3
"""Write a synthetic rehearsal roster CSV and the matching matric file (T268).

The CSV (header `matric_number,name`) is what the admin roster import accepts: exact ordered header,
UTF-8, one row per voter, matric already in its normalized form (upper case), name 1 to 200
characters with no control characters. Matrics run RUN/2026/0051 upward with obviously fake names, so
they cannot be mistaken for real students. The matric file (one matric per line) is the input of
`scripts/load_test.py --external --matric-file`.

Usage:
    python scripts/make_synthetic_roster.py --count 500 \
        --csv rehearsal_roster.csv --matric-file rehearsal_matrics.txt

Refuses to overwrite an existing file unless --force is given. Prints counts and paths only.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from typing import List, Optional, Tuple

FIRST_NUMBER = 51
LAST_NUMBER = 9999  # the matric shape RUN/2026/NNNN has four digits
MATRIC_PREFIX = "RUN/2026/"
NAME_PREFIX = "Rehearsal Dummy"  # obviously fake; not a person's name
HEADER = ["matric_number", "name"]


def synthetic_rows(count: int, start: int = FIRST_NUMBER) -> List[Tuple[str, str]]:
    """`count` (matric, name) pairs from RUN/2026/<start> upward."""
    if count < 1:
        raise ValueError("--count must be at least 1")
    if start < FIRST_NUMBER or start + count - 1 > LAST_NUMBER:
        raise ValueError(
            f"matrics must stay within RUN/2026/{FIRST_NUMBER:04d} to RUN/2026/{LAST_NUMBER:04d}; "
            f"{count} from {start} does not fit"
        )
    return [
        (f"{MATRIC_PREFIX}{number:04d}", f"{NAME_PREFIX} {number:04d}")
        for number in range(start, start + count)
    ]


def write_files(rows: List[Tuple[str, str]], csv_path: Path, matric_path: Path, force: bool = False) -> None:
    for path in (csv_path, matric_path):
        if path.exists() and not force:
            raise FileExistsError(f"{path} exists; use --force to overwrite")
    if csv_path.resolve() == matric_path.resolve():
        raise ValueError("--csv and --matric-file must be different files")
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(rows)
    matric_path.write_text("".join(f"{matric}\n" for matric, _ in rows), encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, required=True, help="number of synthetic voters")
    parser.add_argument("--start", type=int, default=FIRST_NUMBER,
                        help=f"first matric number (default {FIRST_NUMBER}, the lowest allowed)")
    parser.add_argument("--csv", required=True, help="roster CSV to write (matric_number,name)")
    parser.add_argument("--matric-file", required=True, help="matric file to write, one per line")
    parser.add_argument("--force", action="store_true", help="overwrite existing output files")
    args = parser.parse_args(argv)
    try:
        rows = synthetic_rows(args.count, args.start)
        write_files(rows, Path(args.csv), Path(args.matric_file), force=args.force)
    except (ValueError, OSError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {len(rows)} synthetic voters {rows[0][0]} to {rows[-1][0]}")
    print(f"  roster CSV:  {args.csv}")
    print(f"  matric file: {args.matric_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
