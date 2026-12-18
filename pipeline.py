"""Repository entry point for the asset-pipeline CLI."""

from pathlib import Path
from runpy import run_path
import sys

# Keep the script runnable both from pipetool/ and from the repository root.
TOOL_ROOT = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_ROOT))

if __name__ == "__main__":
    # A checkout can register its own processors alongside its asset recipes.
    project_processors = REPO_ROOT / "pipeline" / "local_processors.py"
    if project_processors.is_file():
        run_path(str(project_processors))
    from core.cli import main

    raise SystemExit(main(repo_root=REPO_ROOT))
