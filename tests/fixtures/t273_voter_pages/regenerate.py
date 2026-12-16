"""T273: write the voter-page fixtures from a given templates directory (normally master's).

Usage, from the repository root, with a checkout of the reference commit at <ref>:
    git worktree add /tmp/ref <commit>
    .venv/bin/python tests/fixtures/t273_voter_pages/regenerate.py /tmp/ref/app/templates

The fixtures are the reference templates' output, unmodified. tests/test_t273_console_cleanup.py then
applies the only permitted differences itself and compares byte for byte.
"""
import sys
from pathlib import Path

from jinja2 import FileSystemLoader

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app import create_app  # noqa: E402
from app.config import Config  # noqa: E402
from t273_voter_page_cases import ENTRY_CASES, VOTER_FLOW_CASES, render_cases  # noqa: E402


def main(templates_dir: str) -> None:
    cfg = Config(
        secret_key=b"t273-fixture-secret-key-32-bytes!!",
        database_url_voter="postgresql://voter_app@localhost:5432/voting_dev?host=/tmp",
        database_url_admin="postgresql://admin_app@localhost:5432/voting_dev?host=/tmp",
        election_timezone="Africa/Lagos",
        max_pool_conn=1,
        min_pool_conn=0,
    )
    app = create_app(cfg)
    app.jinja_env.loader = FileSystemLoader(templates_dir)
    out_dir = Path(__file__).resolve().parent
    for name, html in render_cases(app, VOTER_FLOW_CASES + ENTRY_CASES).items():
        (out_dir / f"{name}.html").write_text(html, encoding="utf-8")
        print(name)


if __name__ == "__main__":
    main(sys.argv[1])
