import hashlib
import importlib.util
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

# Pillow is an operator-only dependency (T249) and is deliberately absent from the runtime
# requirements and from the VM gate's fixed environment. Skip the whole module without it.
pytest.importorskip("PIL", reason="Pillow not available (NOT VERIFIED)")

from PIL import Image  # noqa: E402

REPO_ROOT = Path(__file__).parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.candidate_images import MAX_IMAGE_BYTES, validate_image


SCRIPT = REPO_ROOT / "scripts" / "prepare_candidate_image.py"
SPEC = importlib.util.spec_from_file_location("prepare_candidate_image", SCRIPT)
prepare_candidate_image = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = prepare_candidate_image
SPEC.loader.exec_module(prepare_candidate_image)


def _gradient(path: Path, size=(900, 600)) -> None:
    image = Image.new("RGB", size)
    pixels = image.load()
    for y in range(size[1]):
        for x in range(size[0]):
            pixels[x, y] = (x % 256, y % 256, (x + y) % 256)
    image.save(path, format="PNG")


def _noise(path: Path, size=(800, 500)) -> None:
    data = random.Random(249).randbytes(size[0] * size[1] * 3)
    Image.frombytes("RGB", size, data).save(path, format="PNG")


def test_prepares_digest_named_400_square_webp_accepted_by_the_app(tmp_path):
    source = tmp_path / "synthetic-gradient.png"
    static_root = tmp_path / "static"
    output_dir = static_root / "candidates"
    _gradient(source)

    result = prepare_candidate_image.prepare_image(source, output_dir)
    data = result.output_path.read_bytes()

    assert result.output_path.parent == output_dir
    assert re.fullmatch(r"[0-9a-f]{64}\.webp", result.output_path.name)
    assert result.sha256 == hashlib.sha256(data).hexdigest()
    assert result.output_path.name == f"{result.sha256}.webp"
    assert result.size == len(data) <= MAX_IMAGE_BYTES
    with Image.open(result.output_path) as output:
        assert output.format == "WEBP"
        assert output.size == (400, 400)
    check = validate_image(f"candidates/{result.output_path.name}", result.sha256, static_root)
    assert check.ok and check.dimensions == (400, 400)


def test_high_entropy_synthetic_picture_is_reencoded_below_the_limit(tmp_path):
    source = tmp_path / "synthetic-noise.png"
    _noise(source)

    first = prepare_candidate_image.prepare_image(source, tmp_path / "out")
    second = prepare_candidate_image.prepare_image(source, tmp_path / "out")

    assert first.size <= 100 * 1024
    assert first.output_path == second.output_path
    assert first.output_path.read_bytes() == second.output_path.read_bytes()
    assert first.quality < prepare_candidate_image.QUALITY_LEVELS[0]


def test_cli_uses_only_operator_dependency_and_prints_non_sensitive_output(tmp_path):
    source = tmp_path / "synthetic.png"
    output_dir = tmp_path / "candidate-output"
    _gradient(source, size=(420, 700))

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), "--output-dir", str(output_dir)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stderr
    outputs = list(output_dir.glob("*.webp"))
    assert len(outputs) == 1
    assert str(source) not in proc.stdout + proc.stderr
    assert outputs[0].name in proc.stdout

    header = "\n".join(SCRIPT.read_text().splitlines()[:12])
    assert "python3 -m pip install Pillow" in header
    assert "Pillow" not in (REPO_ROOT / "requirements.txt").read_text()
    assert "pillow==" not in (REPO_ROOT / "requirements.lock").read_text().lower()


def test_invalid_input_writes_nothing(tmp_path):
    source = tmp_path / "not-an-image.txt"
    output_dir = tmp_path / "out"
    source.write_text("synthetic non-image input")

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), "--output-dir", str(output_dir)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 1
    assert "Could not prepare candidate picture" in proc.stderr
    assert not output_dir.exists() or list(output_dir.iterdir()) == []
