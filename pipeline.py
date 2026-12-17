"""Repository entry point for the asset-pipeline CLI."""

from pathlib import Path
import sys

# Keep the script runnable both from pipetool/ and from the repository root.
TOOL_ROOT = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT))

from core.cli import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main(repo_root=REPO_ROOT))
