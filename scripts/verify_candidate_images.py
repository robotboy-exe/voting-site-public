#!/usr/bin/env python3
"""Verify operator-preloaded candidate pictures before the app restarts (T232).

Run by scripts/deploy.sh after migrations and before ``systemctl restart``. It uses the
same rules the app applies at runtime (app/candidate_images.py, loaded by file path so
the app package and Flask are not imported):

* every ``*.webp`` file in ``<static root>/candidates`` must be a well-formed WebP, at
  most 100 KB, and its SHA-256 must equal the digest in its filename;
* when ``MIGRATE_DATABASE_URL`` is set, every ``choice.image_path`` / ``choice.image_sha256``
  reference must name such a file inside the static root with a matching digest.

Dimensions are printed for the operator to confirm ("about 400 px square" is not
enforced: the specification fixes no tolerance). The database check is a plain read of
two columns of ``choice`` by the schema owner. Output holds counts, short digest
prefixes, sizes and dimensions only: no connection string, matric number or name.

Exit 0: all pictures verified (or none exist). Exit 1: any problem. Exit 2: usage.
No picture directory and no references is valid: pictures are optional.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATIC_ROOT = REPO_ROOT / "app" / "static"
REFERENCE_SQL = (
    "SELECT image_path, image_sha256 FROM choice "
    "WHERE image_path IS NOT NULL OR image_sha256 IS NOT NULL "
    "ORDER BY image_path, image_sha256"
)


def _load_images_module():
    spec = importlib.util.spec_from_file_location(
        "candidate_images_for_deploy", REPO_ROOT / "app" / "candidate_images.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


images = _load_images_module()


def _label(path: Optional[str], sha256: Optional[str]) -> str:
    return (sha256 or "none")[:12]


def check_directory(static_root: Path) -> Tuple[List[str], List[str]]:
    """Return (report lines, problem lines) for the files in <static root>/candidates."""
    lines: List[str] = []
    problems: List[str] = []
    folder = Path(static_root) / images.IMAGE_DIRECTORY
    if not folder.is_dir():
        lines.append("no candidate picture directory (pictures are optional)")
        return lines, problems

    seen = 0
    for entry in sorted(folder.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        stem, _, suffix = entry.name.rpartition(".")
        if suffix != "webp" or not images.is_well_formed_reference(
            f"{images.IMAGE_DIRECTORY}/{entry.name}", stem
        ):
            problems.append(f"{images.IMAGE_DIRECTORY}/{entry.name[:20]}: not a <sha256>.webp picture file name")
            continue
        seen += 1
        check = images.validate_image(f"{images.IMAGE_DIRECTORY}/{entry.name}", stem, static_root)
        if check.ok:
            lines.append(f"file {_label(check.path, check.sha256)}: ok, {check.size} bytes, {check.width}x{check.height}")
        else:
            problems.append(f"file {_label(check.path, check.sha256)}: {check.reason}")
    lines.append(f"{seen} picture file(s) examined in {images.IMAGE_DIRECTORY}/")
    return lines, problems


def check_references(
    references: Iterable[Tuple[Optional[str], Optional[str]]], static_root: Path
) -> Tuple[List[str], List[str]]:
    lines: List[str] = []
    problems: List[str] = []
    count = 0
    for path, sha256 in references:
        count += 1
        check = images.validate_image(path, sha256, static_root)
        if check.ok:
            lines.append(f"reference {_label(path, sha256)}: ok, {check.size} bytes, {check.width}x{check.height}")
        else:
            problems.append(f"reference {_label(path, sha256)}: {check.reason}")
    lines.append(f"{count} database picture reference(s) examined")
    return lines, problems


def fetch_references(database_url: str) -> List[Tuple[Optional[str], Optional[str]]]:
    import psycopg

    with psycopg.connect(database_url, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute(REFERENCE_SQL)
            return [(row[0], row[1]) for row in cur.fetchall()]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--static-root", type=Path, default=DEFAULT_STATIC_ROOT)
    parser.add_argument(
        "--skip-database",
        action="store_true",
        help="check the files only (the database references are skipped explicitly)",
    )
    args = parser.parse_args(argv)

    all_lines: List[str] = []
    all_problems: List[str] = []

    lines, problems = check_directory(args.static_root)
    all_lines += lines
    all_problems += problems

    database_url = os.environ.get("MIGRATE_DATABASE_URL", "")
    if args.skip_database:
        all_lines.append("database references skipped by request")
    elif not database_url:
        all_problems.append("MIGRATE_DATABASE_URL is not set, so database references cannot be verified")
    else:
        try:
            references = fetch_references(database_url)
        except Exception as exc:  # never print the message: it can carry the connection string
            all_problems.append(f"database references could not be read ({type(exc).__name__})")
        else:
            lines, problems = check_references(references, args.static_root)
            all_lines += lines
            all_problems += problems

    for line in all_lines:
        print(f"  {line}")
    if all_problems:
        for line in all_problems:
            print(f"  PROBLEM {line}", file=sys.stderr)
        print(f"FAIL: {len(all_problems)} candidate picture problem(s); do not restart.", file=sys.stderr)
        return 1
    print("PASS: candidate pictures verified (operator still confirms dimensions are about 400 px square).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
