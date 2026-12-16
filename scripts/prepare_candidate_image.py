#!/usr/bin/env python3
"""Prepare one operator-vetted candidate picture for app/static/candidates/.

Operator-only dependency (do not add it to the app runtime requirements):
    python3 -m pip install Pillow

The output is a 400x400 WebP no larger than 100 KB, named from the lowercase
SHA-256 digest of the exact output bytes expected by app/candidate_images.py.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except ImportError as exc:  # pragma: no cover - exercised before this module can load
    raise SystemExit(
        "Pillow is required. Install it with: python3 -m pip install Pillow"
    ) from exc


REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The encoder is shared with the admin console upload (app/candidate_upload.py): one mechanism.
from app.candidate_upload import IMAGE_SIZE, QUALITY_LEVELS, encode_webp  # noqa: E402

DEFAULT_OUTPUT_DIR = REPO_ROOT / "app" / "static" / "candidates"
MAX_IMAGE_BYTES = 100 * 1024


@dataclass(frozen=True)
class PreparedImage:
    output_path: Path
    sha256: str
    size: int
    quality: int


def _encode_webp(image: Image.Image) -> tuple[bytes, int]:
    return encode_webp(image, MAX_IMAGE_BYTES)


def prepare_image(input_path: Path, output_dir: Path = DEFAULT_OUTPUT_DIR) -> PreparedImage:
    input_path = Path(input_path)
    output_dir = Path(output_dir)

    with Image.open(input_path) as source:
        source.seek(0)
        oriented = ImageOps.exif_transpose(source)
        square = ImageOps.fit(
            oriented.convert("RGB"),
            IMAGE_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )

    data, quality = _encode_webp(square)
    digest = hashlib.sha256(data).hexdigest()
    target = output_dir / f"{digest}.webp"

    output_dir.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.read_bytes() != data:
            raise RuntimeError("An existing digest-named output has different bytes")
        return PreparedImage(target, digest, len(data), quality)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".candidate-", suffix=".tmp", dir=output_dir
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)

    return PreparedImage(target, digest, len(data), quality)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("picture", type=Path, help="source picture file")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="destination directory (default: app/static/candidates)",
    )
    args = parser.parse_args()

    try:
        result = prepare_image(args.picture, args.output_dir)
    except (OSError, ValueError, RuntimeError, UnidentifiedImageError) as exc:
        print(f"Could not prepare candidate picture: {exc}", file=sys.stderr)
        return 1

    print(f"output={result.output_path}")
    print(f"sha256={result.sha256}")
    print(f"size_bytes={result.size}")
    print("dimensions=400x400")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
