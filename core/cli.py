"""Initial CLI shell; command behavior is added by subsequent milestones."""

import argparse
from pathlib import Path

from core.paths import WorkspacePaths


def main(repo_root: Path, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pipeline.py")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", help="show the discovered workspace")
    args = parser.parse_args(argv)

    paths = WorkspacePaths(repo_root=repo_root.resolve())
    if args.command == "status":
        asset_ids = sorted(
            path.relative_to(paths.assets_root).as_posix()
            for path in paths.assets_root.rglob("asset.yaml")
        ) if paths.assets_root.exists() else []
        print(f"Repository: {paths.repo_root}")
        print(f"Data: {paths.data_root}")
        print(f"Tool: {paths.tool_root}")
        print(f"Cache: {paths.cache_root}")
        print(f"Assets: {len(asset_ids)}")
        for asset_id in asset_ids:
            print(f"  {asset_id}")
        return 0
    return 2
