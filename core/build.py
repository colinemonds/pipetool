"""Plan and execute the reachable local graph without relying on materialized outputs."""

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from core.config import ConfigError, Graph, Key, Node, OutputRef, confined
from core.store import (
    ArtifactError, Descriptor, Output, RestoreRequired, Result, Store,
    fingerprint, hash_file, read_json, verified_copy, write_json,
)
from processors import local

READY = {"source", "alias", "current", "reuse", "restore", "built"}
ISSUE_CODES = {"failed": 4, "invalid": 2, "blocked": 3}


@dataclass(frozen=True)
class File:
    path: Path
    digest: str
    size: int

    @classmethod
    def read(cls, path: Path):
        digest, size = hash_file(path)
        return cls(path, digest, size)


@dataclass
class Action:
    action: str
    reason: str
    inputs: dict[str, dict] = field(default_factory=dict)
    outputs: dict[str, File] = field(default_factory=dict)
    fp: str | None = None

    def report(self, node: Node) -> dict:
        return {
            "asset": node.key.asset, "step": node.key.step, "action": self.action,
            "reason": self.reason, "dependencies": [str(key) for key in sorted(node.dependencies)],
            "fingerprint": self.fp, "input_changes": self.inputs,
            "outputs": {port: output.digest for port, output in self.outputs.items()},
            "approval": node.approval,
        }


def lock_path(node: Node) -> Path:
    return confined(node.directory, "asset.lock.json")


def generated_path(node: Node, relative: str) -> Path:
    if not relative.startswith("generated/"):
        raise ConfigError(f"{node.key}: invalid generated path {relative!r}")
    path = confined(node.directory, f"{node.key.step}/{relative}")
    if path.resolve() != node.directory.resolve() / node.key.step / relative:
        raise ConfigError(f"{path}: generated paths cannot traverse links")
    return path


def read_lock(node: Node) -> dict:
    path = lock_path(node)
    try:
        data = read_json(path)
    except FileNotFoundError:
        return {"version": 1, "asset": node.key.asset, "steps": {}, "decisions": []}
    if (
        not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
        or data.get("asset") != node.key.asset or not isinstance(data.get("steps"), dict)
        or not isinstance(data.get("decisions", []), list)
        or any(not isinstance(step, dict) for step in data["steps"].values())
    ):
        raise ConfigError(f"{path}: invalid version 1 asset lock")
    return data


class Runner:
    def __init__(self, graph: Graph):
        self.graph = graph
        self.store = Store(graph.paths)
        self.actions: dict[Key, Action] = {}

    @cached_property
    def script_hash(self) -> str:
        return hash_file(Path(local.__file__))[0]

    def process(
        self, scope: set[Key], *, connection: sqlite3.Connection | None = None,
        validate: bool = False,
    ) -> None:
        for key in self.graph.order:
            if key not in scope or key in self.actions:
                continue
            node = self.graph.nodes[key]
            try:
                if connection is None:
                    action = self.visit(node, validate=validate)
                else:
                    with connection:
                        action = self.visit(node, connection=connection)
                        if action.action in {"built", "current", "reuse", "restore"}:
                            self.store.index_selections(connection, lock_path(node), key.asset)
            except RestoreRequired as error:
                action = Action("blocked", str(error))
            except (ConfigError, ValidationError) as error:
                action = Action("invalid", str(error))
            except (ArtifactError, OSError, ValueError, sqlite3.Error) as error:
                action = Action("failed", str(error))
            self.actions[key] = action

    def visit(
        self, node: Node, *, connection: sqlite3.Connection | None = None,
        validate: bool = False,
    ) -> Action:
        journal = self.journal_path(node)
        if journal.exists():
            if connection is None:
                return Action("blocked", "an interrupted materialization needs a build to resume")
            self.materialize(node, journal)
        settings = self.graph.resolve(node)
        processor = local.PROCESSORS.get(node.processor)
        if node.processor == "fixture.write" and settings["ports"].keys() - node.outputs.keys():
            raise ConfigError("fixture.write settings name an undeclared output")
        manual = confined(node.directory, f"{node.key.step}/manual")
        if manual.exists() and (not manual.is_dir() or any(manual.iterdir())):
            return Action("blocked", "human overrides require reconciliation support")
        lock = read_lock(node)
        selected = lock["steps"].get(node.key.step, {})
        if node.processor == "alias" and selected:
            return Action("blocked", "the optional alias still has a selected result")
        inputs = {}
        waiting = []
        unavailable = []
        for dependency in sorted(node.dependencies):
            action = self.actions[dependency]
            if action.action in ISSUE_CODES:
                unavailable.append(str(dependency))
            elif action.action not in READY:
                waiting.append(str(dependency))
        for port, binding in sorted(node.inputs.items()):
            if isinstance(binding, Path):
                try:
                    inputs[port] = File.read(binding)
                except FileNotFoundError as error:
                    raise ConfigError(f"input {port}: missing file {binding}") from error
            elif self.actions[binding.key].action in READY:
                inputs[port] = self.actions[binding.key].outputs[binding.port]
        changes = self.input_changes(selected, inputs, node.inputs)
        if unavailable:
            return Action("blocked", "unavailable prerequisites: " + ", ".join(unavailable), changes)
        if waiting:
            return Action("conditional", "waiting for output bytes or checks: " + ", ".join(waiting), changes)
        checks = set(node.checks) - {"file_nonempty"}
        if checks:
            return Action("blocked", "unavailable checks: " + ", ".join(sorted(checks)), changes)
        if node.processor in ("source", "alias"):
            outputs = {"main": inputs["main"]}
            self.check_outputs(node, outputs)
            return Action(node.processor, "using input bytes directly", changes, outputs)
        if processor.run is None:
            return Action("blocked", f"processor {node.processor} is unavailable", changes)
        if node.approval == "manual" or selected.get("status") == "approved":
            return Action("blocked", "this step requires review support", changes)
        if lock.get("pending") or any(
            isinstance(decision, dict) and decision.get("step") == node.key.step
            for decision in lock.get("decisions", [])
        ):
            return Action("blocked", "this step has review state", changes)
        descriptor = Descriptor(
            version=1, processor=node.processor, revision=processor.revision, settings=settings,
            inputs={port: item.digest for port, item in inputs.items()}, outputs=node.outputs,
            dependencies={"processor_script": self.script_hash},
        )
        fp = fingerprint(descriptor.model_dump())
        missing = self.generated_missing(node, selected)
        results = self.store.find(fp, connection)
        if any(result.kind != "deterministic" for result in results):
            return Action("blocked", "matching results require review support", changes, fp=fp)
        if len({tuple(sorted((port, output.sha256) for port, output in result.outputs.items()))
                for result in results}) > 1:
            raise ArtifactError("multiple results disagree for this deterministic fingerprint")
        matching = next((result for result in results if result.result_id == selected.get("candidate")), None)
        if validate:
            if selected.get("fingerprint") != fp:
                return Action("blocked", "no current selection to validate", changes, fp=fp)
            if matching is None or missing:
                raise ArtifactError("selected result or materialized output is missing")
        result = matching or (results[-1] if results else None)
        if result is not None:
            outputs = self.result_files(result)
            self.check_outputs(node, outputs)
            if selected.get("fingerprint") == fp:
                self.check_reproducibility(selected, outputs, node.outputs)
            if matching and not missing and selected.get("fingerprint") == fp:
                return Action("current", "selected result verified", changes, outputs, fp)
            action = "restore" if matching else "reuse"
            if connection is not None:
                self.select(node, inputs, result, outputs)
            return Action(action, "verified matching result", changes, outputs, fp)
        reason = "no matching result" if not selected else (
            "selected result is missing from local storage" if selected.get("fingerprint") == fp
            else "resolved inputs or processor contract changed"
        )
        if connection is None:
            return Action("build", reason, changes, fp=fp)
        result = self.execute(node, descriptor, inputs, selected, connection)
        outputs = self.result_files(result)
        self.select(node, inputs, result, outputs)
        return Action("built", reason, changes, outputs, fp)

    @staticmethod
    def input_changes(selected: dict, inputs: dict[str, File], declared: dict) -> dict[str, dict]:
        old = selected.get("input_roles", {})
        if not isinstance(old, dict):
            raise ConfigError("invalid input_roles in asset lock")
        changes = {
            port: {"old": old.get(port), "new": inputs[port].digest, "path": str(inputs[port].path)}
            for port in sorted(inputs) if old.get(port) != inputs[port].digest
        }
        changes.update({
            port: {"old": old[port], "new": None, "path": None}
            for port in sorted(old.keys() - declared.keys())
        })
        return changes

    @staticmethod
    def generated_missing(node: Node, selected: dict) -> bool:
        generated = selected.get("outputs", {})
        if not isinstance(generated, dict):
            raise ConfigError("invalid outputs in asset lock")
        missing = False
        for relative, digest in generated.items():
            if not isinstance(digest, str):
                raise ConfigError("invalid generated output in asset lock")
            path = generated_path(node, relative)
            try:
                actual, _ = hash_file(path)
            except FileNotFoundError:
                missing = True
                continue
            if actual != digest:
                raise ArtifactError(f"{path}: materialized output was modified; preserve it before restoring")
        tracked = {generated_path(node, relative) for relative in generated}
        for filename in node.outputs.values():
            relative = f"generated/{filename}"
            path = generated_path(node, relative)
            if path not in tracked and path.exists():
                if path.is_file() or any(
                    item.is_symlink() or (not item.is_dir() and item not in tracked)
                    for item in path.rglob("*")
                ):
                    raise ArtifactError(f"{path}: refusing to overwrite an untracked generated output")
        return missing

    @staticmethod
    def check_reproducibility(selected: dict, outputs: dict[str, File], filenames: dict[str, str]) -> None:
        expected = {f"generated/{filenames[port]}": output.digest for port, output in outputs.items()}
        if selected["outputs"] != expected:
            raise ArtifactError("output hashes differ for the same deterministic fingerprint")

    @staticmethod
    def check_outputs(node: Node, outputs: dict[str, File]) -> None:
        if "file_nonempty" in node.checks:
            for port, output in outputs.items():
                if output.size == 0:
                    raise ArtifactError(f"file_nonempty: output {port} is empty")

    def result_files(self, result: Result) -> dict[str, File]:
        return {
            port: File(self.store.output_path(output), output.sha256, output.size)
            for port, output in result.outputs.items()
        }

    def execute(
        self, node: Node, descriptor: Descriptor, inputs: dict[str, File], selected: dict,
        connection: sqlite3.Connection,
    ) -> Result:
        scratch = confined(self.graph.paths.cache_root, "tmp")
        scratch.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=scratch) as temporary:
            directory = Path(temporary)
            staged_inputs = {}
            for port, item in inputs.items():
                staged = directory / "inputs" / port
                verified_copy(item.path, staged, (item.digest, item.size))
                staged_inputs[port] = staged
            staged_outputs = {
                port: confined(directory, f"outputs/{filename}") for port, filename in node.outputs.items()
            }
            for path in staged_outputs.values():
                path.parent.mkdir(parents=True, exist_ok=True)
            local.PROCESSORS[node.processor].run(staged_inputs, descriptor.settings, staged_outputs)
            outputs = {port: File.read(path) for port, path in staged_outputs.items()}
            self.check_outputs(node, outputs)
            if selected.get("fingerprint") == fingerprint(descriptor.model_dump()):
                self.check_reproducibility(selected, outputs, node.outputs)
            manifest, result = self.store.record(node.key, descriptor, staged_outputs)
            self.store.index_result(connection, manifest, result)
            return result

    def select(
        self, node: Node, inputs: dict[str, File], result: Result, outputs: dict[str, File],
    ) -> None:
        for item in inputs.values():
            if hash_file(item.path) != (item.digest, item.size):
                raise ArtifactError(f"{item.path}: input changed during build")
        lock = read_lock(node)
        paths = {f"generated/{node.outputs[port]}": item for port, item in outputs.items()}
        selection = {
            "fingerprint": result.fingerprint,
            "inputs": {
                item.path.relative_to(self.graph.paths.repo_root).as_posix(): item.digest
                for item in inputs.values()
            },
            "input_roles": {port: item.digest for port, item in inputs.items()},
            "generator": result.descriptor.processor,
            "outputs": {relative: item.digest for relative, item in paths.items()},
            "status": "complete", "candidate": result.result_id,
        }
        journal = self.journal_path(node)
        write_json(journal, {
            "version": 1, "before": lock["steps"].get(node.key.step), "after": selection,
            "sizes": {relative: item.size for relative, item in paths.items()},
        })
        self.materialize(node, journal)

    def journal_path(self, node: Node) -> Path:
        return confined(
            self.graph.paths.cache_root, f"jobs/materialize/{node.key.asset}/{node.key.step}.json"
        )

    def materialize(self, node: Node, journal: Path) -> None:
        data = read_json(journal)
        lock = read_lock(node)
        before, after = data["before"], data["after"]
        if data.get("version") != 1 or lock["steps"].get(node.key.step) not in (before, after):
            raise ArtifactError(f"{journal}: selection changed since materialization began")
        previous = {
            generated_path(node, relative): digest
            for relative, digest in (before.get("outputs", {}) if before else {}).items()
        }
        expected = {
            generated_path(node, relative): (relative, digest)
            for relative, digest in after["outputs"].items()
        }
        replacements = []
        obsolete = []
        for path in sorted(previous.keys() | expected.keys()):
            relative, digest = expected.get(path, (None, None))
            try:
                actual, _ = hash_file(path)
            except (FileNotFoundError, NotADirectoryError):
                actual = None
            except (IsADirectoryError, PermissionError):
                if not path.is_dir() or any(
                    item.is_symlink() or (not item.is_dir() and item not in previous and item not in expected)
                    for item in path.rglob("*")
                ):
                    raise
                actual = None
            if actual not in (None, previous.get(path), digest):
                raise ArtifactError(f"{path}: changed since materialization began")
            if relative is None:
                if actual is not None:
                    obsolete.append(path)
            elif actual != digest:
                output = Output(filename=relative, sha256=digest, size=data["sizes"][relative])
                replacements.append((self.store.output_path(output), path, output.integrity))
        # Remove obsolete files first to allow a filename to become a directory.
        for path in obsolete:
            path.unlink()
        for source, path, integrity in replacements:
            if path.is_dir():
                for directory in sorted(
                    (entry for entry in path.rglob("*") if entry.is_dir()),
                    key=lambda entry: -len(entry.parts),
                ):
                    directory.rmdir()
                path.rmdir()
            verified_copy(source, path, integrity)
        lock["steps"][node.key.step] = after
        write_json(lock_path(node), lock)
        journal.unlink()

    def downstream(self, scope: set[Key]) -> set[Key]:
        affected = set(scope)
        for key in self.graph.order:
            if self.graph.nodes[key].dependencies & affected:
                affected.add(key)
        reachable = self.graph.scope(tuple(self.graph.targets))
        return (affected - scope) & reachable
