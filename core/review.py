"""Review commands and human-edit operations over the same graph as the build."""

from contextlib import closing
from difflib import unified_diff
import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp

from core import checks
from core.build import Action, Prepared, Runner
from core.config import ConfigError, Node, confined
from core.jobs import EXTERNAL
from core.overrides import conflict_report, files_for_result, output_hashes
from core.state import lock_path, pending_candidates, read_lock, review_decision
from core.store import ArtifactError, BlockedError, File, Result, verified_copy, write_json


def open_in_default_app(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path, "open")
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen(
                [opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
    except OSError as error:
        raise OSError(f"Could not open {path}: {error}") from error


def review_copy(cache_root: Path, outputs: dict[str, tuple[str, File]], port: str) -> Path:
    if port not in outputs:
        raise ConfigError(f"unknown output port {port!r}; available: {', '.join(sorted(outputs))}")
    root = confined(cache_root, "review")
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(dir=root))
    for filename, file in outputs.values():
        verified_copy(file.path, confined(directory, filename), (file.digest, file.size))
    return confined(directory, outputs[port][0])


class Review:
    def __init__(self, runner: Runner):
        self.runner = runner
        self.store = runner.store
        self.overrides = runner.overrides

    def nodes(self, asset: str | None, step: str | None) -> list[Node]:
        graph = self.runner.graph
        if asset is not None and asset not in graph.targets:
            raise ConfigError(f"unknown asset: {asset}")
        nodes = [
            graph.nodes[key] for key in graph.order
            if (asset is None or asset == key.asset) and (step is None or step == key.step)
        ]
        if step is not None and not nodes:
            raise ConfigError(f"unknown step: {step}")
        return nodes

    def node(self, asset: str, step: str) -> Node:
        return self.nodes(asset, step)[0]

    def prepared(self, node: Node) -> Prepared:
        runner = self.runner
        runner.process(runner.graph.ancestors(node.dependencies), validate=True)
        prepared = runner.prepare(node)
        if isinstance(prepared, Action):
            raise BlockedError(f"{node.key}: {prepared.reason}")
        return prepared

    def result(self, entry: dict) -> Result:
        stored = self.store.get(entry["fingerprint"], entry["candidate"])
        if stored:
            _, result = stored
            if output_hashes(result) != entry["outputs"]:
                raise ArtifactError(f"{result.result_id}: recorded output hashes changed")
            return result
        raise BlockedError(f"restore candidate {entry['candidate']} and its artifacts")

    def selection(self, node: Node) -> Result:
        selected = read_lock(node)["steps"].get(node.key.step)
        if selected is None:
            raise BlockedError(f"{node.key}: no accepted result")
        return self.result(selected)

    def candidates(self, asset: str | None, step: str | None, candidate: str | None) -> list[tuple[Node, dict]]:
        candidates = [
            (node, entry)
            for node in self.nodes(asset, step)
            for entry in pending_candidates(read_lock(node), node.key.step)
            if candidate is None or entry["candidate"].startswith(candidate)
        ]
        if candidate is not None:
            if len(candidates) != 1:
                description = "ambiguous candidate ID" if candidates else "unknown pending candidate"
                raise ConfigError(f"{description}: {candidate}")
        return candidates

    def current_candidate(self, node: Node, entry: dict, result: Result) -> tuple[Prepared, dict | None]:
        prepared = self.prepared(node)
        if entry.get("purpose") == "reapply":
            if (
                prepared.selected.get("fingerprint") not in prepared.compatible_fingerprints
                or prepared.selected.get("candidate") != entry["base_candidate"]
            ):
                raise BlockedError(f"{result.result_id}: selected base or inputs changed during review")
            base = self.result(prepared.selected)
            try:
                context = self.overrides.context(node, base, entry["file"], conflict=True)
            except ConfigError as error:
                raise BlockedError(f"{result.result_id}: reconciliation is no longer applicable") from error
            if context["new_base"] is None:
                raise BlockedError(f"{result.result_id}: selected output was removed")
            hashes = {role: context[role].digest for role in ("old_base", "edit", "new_base")}
            if hashes != result.descriptor.inputs:
                raise BlockedError(f"{result.result_id}: reconciliation inputs changed during review")
            return prepared, context
        if result.fingerprint not in prepared.compatible_fingerprints:
            raise BlockedError(f"{result.result_id}: candidate inputs changed during review")
        return prepared, None

    def report(self, node: Node, entry: dict, *, open_port: str | None = None) -> dict:
        result = self.result(entry)
        candidate = files_for_result(self.store, result)
        selected_entry = read_lock(node)["steps"].get(node.key.step)
        comparison_issue = None
        try:
            base = self.result(selected_entry) if selected_entry else None
            selected = files_for_result(self.store, base) if base else {}
        except (ArtifactError, BlockedError) as error:
            base, selected, comparison_issue = None, {}, str(error)
        if entry.get("purpose") == "reapply" and base:
            selected = {
                "main": item for port, item in selected.items()
                if base.outputs[port].filename == entry["file"]
            }
        differences = {
            port: {
                "old": selected[port].digest if port in selected else None,
                "new": candidate[port].digest if port in candidate else None,
                "diff": text_diff(selected.get(port), candidate.get(port)),
            }
            for port in sorted(candidate.keys() | selected.keys())
        }
        current_checks = None
        try:
            current_checks, _ = self.candidate_checks(node, entry, result)
            stale = None
        except (BlockedError, ConfigError) as error:
            stale = str(error)
        old_inputs = (selected_entry or {}).get("input_roles", {})
        new_inputs = result.descriptor.inputs
        report = {
            **entry, "asset": node.key.asset, "created_at": result.created_at, "kind": result.kind,
            "descriptor": result.descriptor.model_dump(), "origin": result.origin.model_dump(),
            "provider": result.provider, "task_id": result.task_id, "usage": result.usage,
            **({"provider_refs": result.provider_refs} if result.provider_refs else {}),
            "selected": selected_entry["candidate"] if selected_entry else None,
            "candidate_paths": {port: str(item.path) for port, item in candidate.items()},
            "selected_paths": {port: str(item.path) for port, item in selected.items()},
            "input_changes": {
                port: {"old": old_inputs.get(port), "new": new_inputs.get(port)}
                for port in sorted(old_inputs.keys() | new_inputs.keys())
                if old_inputs.get(port) != new_inputs.get(port)
            },
            "differences": differences, "stale": stale, "current_checks": current_checks,
            "comparison_issue": comparison_issue,
        }
        if open_port is not None:
            path = review_copy(
                self.store.paths.cache_root,
                {port: (output.filename, candidate[port]) for port, output in result.outputs.items()},
                open_port,
            )
            open_in_default_app(path)
            report["opened"] = {"port": open_port, "path": str(path)}
        return report

    def candidate_checks(
        self, node: Node, entry: dict, result: Result,
    ) -> tuple[list[dict], tuple[Prepared, dict | None]]:
        prepared, context = self.current_candidate(node, entry, result)
        outputs = files_for_result(self.store, result)
        if context is not None:
            base = self.result(prepared.selected)
            effective, _ = self.overrides.scan(
                node, base.descriptor.outputs, files_for_result(self.store, base)
            )
            port = next(port for port, item in base.outputs.items() if item.filename == entry["file"])
            outputs = effective | {port: outputs["main"]}
        return self.runner.receipts(node.checks, prepared.inputs, outputs), (prepared, context)

    def decide(self, node: Node, entry: dict, decision: str, reason: str | None) -> dict:
        self.runner.resume(node)
        lock = read_lock(node)
        if entry not in lock.get("pending", []):
            raise BlockedError("candidate is no longer pending")
        pending = [item for item in lock["pending"] if item != entry]
        decisions = lock.get("decisions", [])
        if decision == "rejected":
            record = review_decision(entry, decision, reason)
            write_json(lock_path(node), lock | {"pending": pending, "decisions": decisions + [record]})
            return record
        result = self.result(entry)
        reports, (prepared, context) = self.candidate_checks(node, entry, result)
        checks.require_pass(reports)
        record = review_decision(entry | {"checks": reports}, decision, reason)
        updates = {"pending": pending, "decisions": decisions + [record]}
        outputs = files_for_result(self.store, result)
        if context is not None:
            self.overrides.resolve(node, context, "reapply", outputs["main"], **updates)
        else:
            self.runner.generated_missing(node, prepared.selected)
            self.runner.select(node, prepared.inputs, result, outputs, status="approved", **updates)
        return record

    def regenerate(self, node: Node) -> tuple[dict, bool]:
        self.runner.resume(node)
        prepared = self.prepared(node)
        self.store.ensure_index()
        with closing(self.store.connect(self.runner.graph.paths.database)) as connection, connection:
            if node.processor in EXTERNAL:
                result, prepared, _ = self.runner.execute_provider(node, prepared, connection, force=True)
            else:
                result = self.runner.execute(node, prepared, connection, persistent=True)
            action = self.runner.queue_candidate(node, prepared, result, forced=True)
        entry = next(
            item for item in pending_candidates(read_lock(node), node.key.step)
            if item["candidate"] == result.result_id
        )
        return self.report(node, entry), action.action == "failed"

    def conflicts(self, asset: str | None, step: str | None) -> list[dict]:
        conflicts = []
        for node in self.nodes(asset, step):
            if not self.overrides.metadata(node).base:
                continue
            result = self.selection(node)
            _, items = self.overrides.scan(
                node, result.descriptor.outputs, files_for_result(self.store, result)
            )
            conflicts.extend(conflict_report(item) for item in items)
        return conflicts

    def edit(self, node: Node, filename: str | None) -> list[str]:
        self.runner.resume(node)
        paths = self.overrides.edit(node, self.selection(node), [filename] if filename else [])
        return [str(path) for path in paths]

    def resolve(self, node: Node, strategy: str, filename: str | None, instructions: str) -> dict:
        self.runner.resume(node)
        result = self.selection(node)
        if strategy == "revert":
            contexts = self.overrides.contexts(node, result, filename, conflict=False)
            self.overrides.revert(node, contexts)
            return {"reverted": [context["file"] for context in contexts]}
        context = self.overrides.context(node, result, filename, conflict=True)
        if strategy != "reapply":
            self.overrides.resolve(node, context, strategy)
            return {"conflict": conflict_report(context), "strategy": strategy}
        prepared = self.prepared(node)
        if result.fingerprint not in prepared.compatible_fingerprints:
            raise BlockedError(f"{node.key}: current inputs require an accepted replacement before reapplication")
        filenames = result.descriptor.outputs
        effective, _ = self.overrides.scan(node, filenames, files_for_result(self.store, result))
        entry = self.overrides.propose(node, context, instructions, prepared.inputs, effective, filenames)
        lock = read_lock(node)
        lock.setdefault("pending", []).append(entry)
        write_json(lock_path(node), lock)
        return {"candidate": self.report(node, entry)}


def text_diff(old, new) -> list[str]:
    def lines(item):
        if item is None:
            return []
        if item.size > 64 * 1024:
            raise ValueError("binary or large file")
        data = item.path.read_bytes()
        if b"\x00" in data:
            raise ValueError("binary file")
        return data.decode("utf-8").splitlines()

    try:
        return list(unified_diff(lines(old), lines(new), fromfile="selected", tofile="candidate"))[:80]
    except ValueError:
        return []
