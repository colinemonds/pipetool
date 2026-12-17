"""Publish and restore immutable snapshots from authoritative asset locks."""

from pathlib import Path
from tempfile import TemporaryDirectory

from core.build import READY, Runner
from core.config import ConfigError, asset_id, confined
from core.paths import WorkspacePaths
from core.state import read_asset_lock
from core.store import (
    ArtifactError, BlockedError, File, Output, RestoreRequired, Store,
    fingerprint, hash_file, read_json, verified_copy, write_json,
)


class Releases:
    def __init__(self, paths: WorkspacePaths):
        self.paths = paths
        self.store = Store(paths)

    def lock(self, asset: str) -> tuple[Path, dict]:
        directory = confined(self.paths.assets_root, asset_id(asset))
        return confined(directory, "asset.lock.json"), read_asset_lock(directory, asset)

    def metadata(self, asset: str) -> dict | None:
        _, lock = self.lock(asset)
        return lock.get("published")

    def snapshot_path(self, asset: str, revision: str) -> Path:
        return confined(self.paths.data_root, f"build/{asset_id(asset)}/{revision}")

    def persist(self, item: File, filename: str) -> dict:
        if hash_file(item.path) != (item.digest, item.size):
            raise BlockedError(f"{item.path}: changed before publication")
        output = item.output(filename)
        self.store.persist_file(item.path, output)
        return output.model_dump()

    def publish(self, runner: Runner, asset: str) -> dict:
        graph = runner.graph
        scope = graph.scope((asset,))
        steps = {}
        definitions = {}
        targets = {}
        for key in graph.order:
            if key not in scope:
                continue
            node = graph.nodes[key]
            action = runner.actions[key]
            if action.action not in READY:
                raise BlockedError(f"{key}: {action.reason}")
            if key.asset not in definitions:
                source = File.read(confined(node.directory, "asset.yaml"))
                definitions[key.asset] = self.persist(source, "asset.yaml")
            if action.result:
                self.store.persist_result(action.result)
            outputs = {
                port: self.persist(item, node.outputs[port]) for port, item in action.outputs.items()
            }
            steps[str(key)] = {
                "accepted_result": action.result.result_id if action.result else None,
                "fingerprint": action.fp,
                "inputs": {
                    port: self.persist(item, port) for port, item in action.input_files.items()
                },
                "effective": outputs,
                "checks": [report["fingerprint"] for report in action.receipts],
            }
            if key in graph.targets[asset]:
                for metadata in outputs.values():
                    targets[f"{key.step}/{metadata['filename']}"] = metadata
        descriptor = {
            "version": 1, "asset": asset, "definitions": definitions, "steps": steps, "targets": targets,
        }
        snapshot = {"revision": fingerprint(descriptor), **descriptor}
        path, lock = self.lock(asset)
        self.install(asset, snapshot)
        if lock.get("published") != snapshot:
            history = lock.get("publications", [])
            if snapshot not in history:
                history = history + [snapshot]
            write_json(path, lock | {"published": snapshot, "publications": history})
        return self.point(asset, snapshot, current=True)

    def restore(self, asset: str, revision: str | None = None, *, optional: bool = False) -> dict | None:
        _, lock = self.lock(asset)
        published = lock.get("published")
        snapshot = published
        if revision is not None:
            matches = {
                entry["revision"]: entry for entry in lock.get("publications", []) + ([published] if published else [])
                if entry["revision"].startswith(revision)
            }
            if len(matches) != 1:
                description = "ambiguous release revision" if matches else "unknown release revision"
                raise ConfigError(f"{asset}: {description} {revision}")
            snapshot = next(iter(matches.values()))
        if snapshot is None:
            if optional:
                return None
            raise BlockedError(f"{asset}: no published release")
        self.install(asset, snapshot)
        return self.point(asset, snapshot, current=snapshot == published)

    def install(self, asset: str, snapshot: dict) -> None:
        revision = snapshot.get("revision")
        descriptor = {key: value for key, value in snapshot.items() if key != "revision"}
        if (
            snapshot.get("asset") != asset or snapshot.get("version") != 1
            or revision != fingerprint(descriptor) or not snapshot.get("targets")
        ):
            raise ArtifactError(f"{asset}: invalid published snapshot")
        root = self.snapshot_path(asset, revision)
        sources = {}
        for filename, metadata in snapshot["targets"].items():
            confined(root, filename)
            output = Output.model_validate(metadata)
            try:
                source = self.store.output_path(output, persistent_only=True)
            except FileNotFoundError as error:
                raise RestoreRequired(f"{asset}: restore published artifact {output.sha256}") from error
            sources[filename] = (source, output.integrity)

        def materialize(directory: Path) -> None:
            for name, (source, integrity) in sources.items():
                target = confined(directory, name)
                if target.exists():
                    if hash_file(target) != integrity:
                        raise ArtifactError(f"{target}: published file was modified")
                else:
                    verified_copy(source, target, integrity)
            metadata = confined(directory, "snapshot.json")
            if metadata.exists():
                if read_json(metadata) != snapshot:
                    raise ArtifactError(f"{metadata}: published metadata was modified")
            else:
                write_json(metadata, snapshot)

        if root.exists():
            materialize(root)
        else:
            root.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=root.parent) as scratch:
                staged = Path(scratch) / "release"
                materialize(staged)
                staged.rename(root)

    def point(self, asset: str, snapshot: dict, *, current: bool) -> dict:
        revision = snapshot["revision"]
        root = self.snapshot_path(asset, revision)
        if current:
            pointer = confined(root.parent, "current.json")
            contents = {"version": 1, "revision": revision}
            try:
                previous = read_json(pointer)
            except (ArtifactError, FileNotFoundError):
                previous = None
            if previous != contents:
                write_json(pointer, contents)
        return {"asset": asset, "revision": revision, "path": str(root), "current": current}
