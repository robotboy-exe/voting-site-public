"""Candidate picture upload from the admin console (T276).

One mechanism with the operator script (scripts/prepare_candidate_image.py): the result is a
400x400 WebP of at most 100 KB, stored as app/static/candidates/<sha256 of the bytes>.webp, which
app/candidate_images.py validates and the voter pages serve. This module adds the web-facing steps:

  * the type is decided from the file's own bytes (JPEG, PNG or WebP); the filename and the
    Content-Type the browser sends are never consulted;
  * the stored name is the digest of the stored bytes, so no part of it comes from the uploader;
  * every picture is re-encoded (or, without Pillow, rebuilt chunk by chunk), which drops EXIF,
    GPS, colour-profile and text metadata.

Pillow is imported only when a picture is processed. It is not a runtime requirement. Without it
the server still accepts WebP pictures that already fit the limits (metadata removed by dropping
the optional chunks) and tells the administrator plainly that photos from a phone camera need the
photo tool installed.
"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app import candidate_images

IMAGE_SIZE = (400, 400)
MAX_UPLOAD_BYTES = 6 * 1024 * 1024
MAX_SOURCE_PIXELS = 12_000_000
# The short side is reduced to this before any colour conversion, so later copies stay small.
WORKING_SHORT_SIDE = 800
QUALITY_LEVELS = (90, 85, 80, 75, 70, 65, 60, 55, 50, 45, 40, 35, 30, 25, 20)

# Plain wording for each refusal reason (shown to the administrator).
REASON_TEXT = {
    "empty": "No file was chosen.",
    "too_big_upload": "That file is too large. Choose a picture under 6 MB.",
    "unsupported_type": "That file is not a JPEG, PNG or WebP picture.",
    "busy": "Another picture is being processed. Try again in a moment.",
    "unreadable": "That picture could not be read. Try a different file.",
    "too_many_pixels": "That picture is far too large in pixels. Choose a smaller one.",
    "animated": "Moving pictures are not accepted. Choose a still picture.",
    "photo_tool_missing": (
        "This server can only take WebP pictures for now. Convert the photo to WebP, "
        "or ask the operator to install the photo tool."
    ),
    "too_large_after_trim": "That WebP picture is over 100 KB. Choose a smaller one.",
    "cannot_shrink": "That picture could not be made small enough (100 KB). Try a simpler one.",
}


@dataclass(frozen=True)
class Processed:
    ok: bool
    reason: Optional[str] = None
    data: Optional[bytes] = None
    sha256: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None

    @property
    def message(self) -> str:
        return "" if self.ok else REASON_TEXT.get(self.reason or "", "That picture was not accepted.")


def sniff_type(data: bytes) -> Optional[str]:
    """Return 'jpeg', 'png' or 'webp' from the leading bytes, otherwise None."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _pillow():
    try:
        from PIL import Image, ImageOps  # noqa: WPS433 (lazy on purpose)
    except ImportError:
        return None
    return Image, ImageOps


def encode_webp(image, max_bytes: int = candidate_images.MAX_IMAGE_BYTES):
    """Encode a Pillow image as WebP, lowering quality until it fits. Shared with the operator script."""
    for quality in QUALITY_LEVELS:
        output = io.BytesIO()
        image.save(output, format="WEBP", quality=quality, method=6, exact=True)
        data = output.getvalue()
        if len(data) <= max_bytes:
            return data, quality
    raise ValueError("The picture could not be encoded below the 100 KB limit")


def _strip_webp_metadata(data: bytes):
    """Rebuild a WebP without EXIF, XMP and ICC chunks.

    Returns (bytes, None) on success, or (None, reason) with reason "unreadable" or "animated".
    """
    if candidate_images.webp_dimensions(data) is None:
        return None, "unreadable"
    chunks = []
    pos = 12
    while pos + 8 <= len(data):
        fourcc = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        end = pos + 8 + size + (size & 1)
        if end > len(data):
            return None, "unreadable"
        if fourcc in (b"ANIM", b"ANMF"):
            return None, "animated"
        if fourcc not in (b"EXIF", b"XMP ", b"ICCP"):
            chunks.append((fourcc, data[pos:end]))
        pos = end
    kept = []
    for fourcc, raw in chunks:
        if fourcc == b"VP8X":
            flags = raw[8] & ~(0x20 | 0x08 | 0x04)  # ICC, EXIF, XMP flags off
            raw = raw[:8] + bytes([flags]) + raw[9:]
        kept.append(raw)
    body = b"WEBP" + b"".join(kept)
    return b"RIFF" + len(body).to_bytes(4, "little") + body, None


# One picture at a time per worker process: decoding is the only memory-heavy step on the 1 GB host.
_PROCESSING = threading.Lock()


def process_upload(data: bytes) -> Processed:
    """Turn uploaded bytes into the exact bytes to store, or say why not."""
    if not data:
        return Processed(False, "empty")
    if len(data) > MAX_UPLOAD_BYTES:
        return Processed(False, "too_big_upload")
    kind = sniff_type(data)
    if kind is None:
        return Processed(False, "unsupported_type")

    pillow = _pillow()
    if pillow is None:
        if kind != "webp":
            return Processed(False, "photo_tool_missing")
        stripped, problem = _strip_webp_metadata(data)
        if stripped is None:
            return Processed(False, problem)
        if len(stripped) > candidate_images.MAX_IMAGE_BYTES:
            return Processed(False, "too_large_after_trim")
        width, height = candidate_images.webp_dimensions(stripped)
        return Processed(True, data=stripped, sha256=hashlib.sha256(stripped).hexdigest(),
                         width=width, height=height)

    if not _PROCESSING.acquire(blocking=False):
        return Processed(False, "busy")
    try:
        return _reencode(pillow, data)
    finally:
        _PROCESSING.release()


def _reencode(pillow, data: bytes) -> Processed:
    Image, ImageOps = pillow
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in ("JPEG", "PNG", "WEBP"):
                return Processed(False, "unsupported_type")
            if source.width * source.height > MAX_SOURCE_PIXELS:
                return Processed(False, "too_many_pixels")
            if getattr(source, "is_animated", False):
                return Processed(False, "animated")
            # Reduce first (JPEG decodes at reduced size), then rotate and convert the small image.
            scale = WORKING_SHORT_SIDE / min(source.size)
            if scale < 1:
                source.thumbnail((max(1, round(source.width * scale)), max(1, round(source.height * scale))))
            oriented = ImageOps.exif_transpose(source)
            square = ImageOps.fit(
                oriented.convert("RGB"), IMAGE_SIZE,
                method=Image.Resampling.LANCZOS, centering=(0.5, 0.5),
            )
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return Processed(False, "unreadable")
    try:
        encoded, _quality = encode_webp(square)
    except ValueError:
        return Processed(False, "cannot_shrink")
    return Processed(True, data=encoded, sha256=hashlib.sha256(encoded).hexdigest(),
                     width=IMAGE_SIZE[0], height=IMAGE_SIZE[1])


def store(processed: Processed, static_root):
    """Write the processed bytes to <static_root>/candidates/<sha256>.webp.

    Returns (relative path, created): created is False when the identical file already existed.
    """
    if not processed.ok or processed.data is None or processed.sha256 is None:
        raise ValueError("nothing to store")
    folder = Path(static_root) / candidate_images.IMAGE_DIRECTORY
    folder.mkdir(parents=True, exist_ok=True)
    relative = f"{candidate_images.IMAGE_DIRECTORY}/{processed.sha256}.webp"
    target = folder / f"{processed.sha256}.webp"
    if target.exists():
        if target.read_bytes() != processed.data:
            raise RuntimeError("An existing digest-named file has different bytes")
        return relative, False
    descriptor, temporary_name = tempfile.mkstemp(prefix=".candidate-", suffix=".tmp", dir=folder)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(processed.data)
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return relative, True
