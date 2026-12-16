"""Validation of operator-preloaded candidate pictures (T216).

Pictures come from the operator script or, since T276, the admin upload (app/candidate_upload.py). No third-party image hosting. The operator copies vetted
WebP files into the app static folder under their SHA-256 filename; the ballot
stores a relative path and the digest (db/migrations/0046). This module checks
that a reference names a real file inside the static root, that the bytes are a
WebP, that the size is at most 100 KB, that the filename is the digest and that
the digest matches the exact bytes that would be served.

Dimensions ("about 400 px square") are read from the WebP header and returned
for the operator to confirm. They are not enforced here: the specification
fixes no tolerance, and T217 records them for operator confirmation.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional, Tuple

MAX_IMAGE_BYTES = 100 * 1024
# Directory (below the static root) that the admin page lists for selection.
IMAGE_DIRECTORY = "candidates"

# Same rule as the database (choice_image_path_format): lowercase relative
# directory segments, then <64 hex digest>.webp.
_PATH_RE = re.compile(r"^(?:[a-z0-9_-]+/)*[0-9a-f]{64}\.webp\Z")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}\Z")

# Plain phrase for every reason validate_image can return, shown on the admin pages instead of the code.
# A new reason needs a phrase here (tests/test_picture_reason.py checks every one).
PLAIN_REASON = {
    "incomplete_metadata": "the picture has only half of its details",
    "bad_metadata_type": "the picture details are not in the right form",
    "bad_digest": "the picture fingerprint is not in the right form",
    "bad_path": "the picture path is not allowed",
    "filename_not_digest": "the file name does not match the fingerprint",
    "outside_static_root": "the picture is outside the allowed folder",
    "missing_file": "the picture file is missing",
    "unreadable_file": "the picture file cannot be read",
    "too_large": "the picture file is too big",
    "not_webp": "the file is not a WebP picture",
    "digest_mismatch": "the file does not match its fingerprint",
}
PLAIN_REASON_FALLBACK = "the picture did not pass the check"


def plain_reason(code: object) -> str:
    """The plain phrase for a picture-check reason code; any code without one gets the fallback."""
    return PLAIN_REASON.get(code, PLAIN_REASON_FALLBACK) if isinstance(code, str) else PLAIN_REASON_FALLBACK


@dataclass(frozen=True)
class ImageCheck:
    ok: bool
    reason: Optional[str]
    path: Optional[str] = None
    sha256: Optional[str] = None
    size: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None

    @property
    def dimensions(self) -> Optional[Tuple[int, int]]:
        if self.width is None or self.height is None:
            return None
        return (self.width, self.height)


def webp_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    """Return (width, height) for a well-formed WebP file, otherwise None."""
    if len(data) < 30 or data[0:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        return None
    fourcc = data[12:16]
    if fourcc == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
    elif fourcc == b"VP8L":
        if data[20] != 0x2F:
            return None
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    elif fourcc == b"VP8X":
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    else:
        return None
    if width < 1 or height < 1:
        return None
    return (width, height)


def is_well_formed_reference(path: object, sha256: object) -> bool:
    """Syntax only: the pair the database would accept (no filesystem access)."""
    return (
        isinstance(path, str)
        and isinstance(sha256, str)
        and _PATH_RE.match(path) is not None
        and _DIGEST_RE.match(sha256) is not None
        and path.endswith(sha256 + ".webp")
    )


def _resolve_inside(static_root: Path, relative: str) -> Optional[Path]:
    """Resolve relative under static_root, following symlinks, and require containment."""
    root = static_root.resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def validate_image(path: object, sha256: object, static_root: os.PathLike) -> ImageCheck:
    """Check one path/digest reference against the files under static_root."""
    if path is None and sha256 is None:
        return ImageCheck(ok=True, reason=None)
    if path is None or sha256 is None:
        return ImageCheck(ok=False, reason="incomplete_metadata")
    if not isinstance(path, str) or not isinstance(sha256, str):
        return ImageCheck(ok=False, reason="bad_metadata_type")
    if _DIGEST_RE.match(sha256) is None:
        return ImageCheck(ok=False, reason="bad_digest", path=path)
    if _PATH_RE.match(path) is None:
        return ImageCheck(ok=False, reason="bad_path", path=path, sha256=sha256)
    if not path.endswith(sha256 + ".webp"):
        return ImageCheck(ok=False, reason="filename_not_digest", path=path, sha256=sha256)

    target = _resolve_inside(Path(static_root), path)
    if target is None:
        return ImageCheck(ok=False, reason="outside_static_root", path=path, sha256=sha256)
    try:
        if not target.is_file():
            return ImageCheck(ok=False, reason="missing_file", path=path, sha256=sha256)
        with open(target, "rb") as handle:
            data = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError:
        return ImageCheck(ok=False, reason="unreadable_file", path=path, sha256=sha256)

    if len(data) > MAX_IMAGE_BYTES:
        return ImageCheck(ok=False, reason="too_large", path=path, sha256=sha256)
    dims = webp_dimensions(data)
    if dims is None:
        return ImageCheck(ok=False, reason="not_webp", path=path, sha256=sha256, size=len(data))
    if hashlib.sha256(data).hexdigest() != sha256:
        return ImageCheck(
            ok=False, reason="digest_mismatch", path=path, sha256=sha256,
            size=len(data), width=dims[0], height=dims[1],
        )
    return ImageCheck(
        ok=True, reason=None, path=path, sha256=sha256,
        size=len(data), width=dims[0], height=dims[1],
    )


@lru_cache(maxsize=512)
def _validate_cached(path: str, sha256: str, root: str, mtime_ns: int, size: int) -> ImageCheck:
    return validate_image(path, sha256, root)


def validate_image_cached(path: object, sha256: object, static_root: os.PathLike) -> ImageCheck:
    """validate_image, memoised on (path, digest, mtime, size) so voter page loads stay cheap.

    Any change to the file changes its mtime or size and so forces a fresh check;
    a missing file is never cached.
    """
    if not isinstance(path, str) or not isinstance(sha256, str) or not is_well_formed_reference(path, sha256):
        return validate_image(path, sha256, static_root)
    target = _resolve_inside(Path(static_root), path)
    if target is None:
        return validate_image(path, sha256, static_root)
    try:
        stat = target.stat()
    except OSError:
        return validate_image(path, sha256, static_root)
    return _validate_cached(path, sha256, str(Path(static_root).resolve()), stat.st_mtime_ns, stat.st_size)


def list_preloaded(static_root: os.PathLike, directory: str = IMAGE_DIRECTORY) -> list:
    """Checks for every digest-named .webp file in static_root/directory (for operator selection)."""
    root = Path(static_root)
    folder = _resolve_inside(root, directory)
    if folder is None or not folder.is_dir():
        return []
    results = []
    for entry in sorted(folder.iterdir(), key=lambda p: p.name):
        stem, dot, suffix = entry.name.rpartition(".")
        if suffix != "webp" or _DIGEST_RE.match(stem) is None:
            continue
        results.append(validate_image(f"{directory}/{entry.name}", stem, root))
    return results


def ballot_image_problems(positions: Iterable[dict], static_root: os.PathLike) -> list:
    """Return (position title, candidate label, reason) for every invalid image reference.

    Accepts positions in the admin_upsert_ballot or admin_get_ballot shape.
    """
    problems = []
    for position in positions or []:
        if not isinstance(position, dict):
            continue
        for choice in position.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            check = validate_image(choice.get("image_path"), choice.get("image_sha256"), static_root)
            if not check.ok:
                problems.append((position.get("title"), choice.get("label"), check.reason))
    return problems
