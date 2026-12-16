"""T252: the operator-only candidate-image test skips cleanly when Pillow cannot be imported.

Runs pytest in a child process in which `PIL` is made unimportable (a None entry in
sys.modules raises ImportError), so it proves the skip path whether or not Pillow is installed
in the parent environment. Pillow itself is never installed or imported by this file.
"""
import subprocess
import sys
from pathlib import Path

TARGET = Path(__file__).parent / "test_prepare_candidate_image.py"
RUNNER = (
    "import sys; sys.modules['PIL'] = None; import pytest; "
    "sys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', '-rs', sys.argv[1]]))"
)


def test_module_skips_with_a_not_verified_reason_when_pillow_is_unimportable():
    result = subprocess.run(
        [sys.executable, "-c", RUNNER, str(TARGET)],
        capture_output=True, text=True, cwd=TARGET.parents[1],
    )
    out = result.stdout + result.stderr
    assert result.returncode in (0, 5), out  # 5: nothing ran, everything skipped
    assert "Pillow not available (NOT VERIFIED)" in out, out
    assert "error" not in out.lower().replace("0 errors", ""), out
    assert "passed" not in out and "failed" not in out, out
    assert "skipped" in out, out
