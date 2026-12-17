"""Canonical repository paths, independent of the current working directory."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkspacePaths:
    repo_root: Path

    @property
    def data_root(self) -> Path:
        return self.repo_root / "pipeline"

    @property
    def tool_root(self) -> Path:
        return self.repo_root / "pipetool"

    @property
    def cache_root(self) -> Path:
        return self.tool_root / ".cache"

    @property
    def database(self) -> Path:
        return self.cache_root / "pipeline.sqlite"

    @property
    def assets_root(self) -> Path:
        return self.data_root / "assets"
