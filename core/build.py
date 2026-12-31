"""Plan and execute the reachable local graph without relying on materialized outputs."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from pydantic import ValidationError

from core import checks
from core.config import (
    IMAGE_PROCESSORS, PROCESSORS, ConfigError, Graph, Key, Node, OutputRef, confined, load_graph,
)
from core.jobs import EXTERNAL, Jobs, active_job
from core.overrides import Overrides, candidate_entry, files_for_result, output_hashes
from core.provider_config import ProviderConfig
from core.state import apply_updates, lock_path, pending_candidates, prepare_updates, read_lock, review_decision
from core.store import (
    ArtifactError, BlockedError, Descriptor, File, Output, RestoreRequired, Result, Store,
    fingerprint, hash_file, read_json, verified_copy, write_json,
)
from processors import local
from generators import codex, openrouter, studio_cache, studio_mcp, studio_operations, tripo
from processors import blender, blender_script, formats, gltf_bundle, meshopt
from validators import contract as validation_contract, gltf, native, report as validation_report

READY = {"source", "alias", "current", "reuse", "restore", "built"}
ISSUE_CODES = {"failed": 4, "invalid": 2, "blocked": 3}


@dataclass
class Action:
    action: str
    reason: str
    inputs: dict[str, dict] = field(default_factory=dict)
    outputs: dict[str, File] = field(default_factory=dict)
    fp: str | None = None
    result: Result | None = None
    input_files: dict[str, File] = field(default_factory=dict)
    receipts: list[dict] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)

    def report(self, node: Node) -> dict:
        return {
            "asset": node.key.asset, "step": node.key.step, "action": self.action,
            "reason": self.reason, "dependencies": [str(key) for key in sorted(node.dependencies)],
            "fingerprint": self.fp, "input_changes": self.inputs,
            "outputs": {port: output.digest for port, output in self.outputs.items()},
            "approval": node.approval,
            "candidate": self.result.result_id if self.result else None,
            "pending": self.candidates,
            "checks": self.receipts,
            **({"provider": EXTERNAL[node.processor]} if node.processor in EXTERNAL else {}),
            **({"task_id": self.result.task_id, "usage": self.result.usage}
               if self.result and self.result.provider else {}),
        }


@dataclass
class Prepared:
    descriptor: Descriptor
    fingerprint: str
    inputs: dict[str, File]
    changes: dict[str, dict]
    lock: dict
    selected: dict
    studio_sources: dict[str, str] = field(default_factory=dict)
    legacy_descriptors: dict[str, Descriptor] = field(default_factory=dict)

    @property
    def compatible_fingerprints(self) -> tuple[str, ...]:
        return (self.fingerprint, *self.legacy_descriptors)


def generated_path(node: Node, relative: str) -> Path:
    if not relative.startswith("generated/"):
        raise ConfigError(f"{node.key}: invalid generated path {relative!r}")
    path = confined(node.directory, f"{node.key.step}/{relative}")
    if path.resolve() != node.directory.resolve() / node.key.step / relative:
        raise ConfigError(f"{path}: generated paths cannot traverse links")
    return path


class Runner:
    def __init__(
        self, graph: Graph, *, offline=False, remote_wait=nullcontext,
        providers: ProviderConfig = ProviderConfig(),
    ):
        self.graph = graph
        self.store = Store(graph.paths)
        self.overrides = Overrides(self.store, receipts=self.receipts)
        self.jobs = Jobs(self.store, providers)
        self.providers = providers
        self.offline = offline
        self.remote_wait = remote_wait
        self.run_id = str(uuid4())
        self.actions: dict[Key, Action] = {}
        self.morph_reports: dict[tuple[str, str], dict] = {}

    @cached_property
    def script_hash(self) -> str:
        return hash_file(Path(local.__file__))[0]

    @cached_property
    def blender_version(self) -> str | blender.BlenderUnavailable:
        try:
            return blender.version(self.providers.blender_executable)
        except blender.BlenderUnavailable as error:
            return error

    @cached_property
    def validation_dependencies(self) -> dict[str, str]:
        return {
            "gltf_reader": hash_file(Path(gltf.__file__))[0],
            "report_writer": hash_file(Path(validation_report.__file__))[0],
            "validation_schema": hash_file(Path(validation_contract.__file__))[0],
        }

    @cached_property
    def blender_validation_dependencies(self) -> dict[str, str]:
        return self.validation_dependencies | {
            "blender_checks": hash_file(blender.VALIDATION_SCRIPT)[0],
            "blender_models": hash_file(blender.EXPORT_SCRIPT)[0],
            "blender_geometry": hash_file(blender.PROCESS_SCRIPT)[0],
            "blender_driver": hash_file(Path(blender.__file__))[0],
        }

    def require_blender(self) -> str:
        if isinstance(self.blender_version, blender.BlenderUnavailable):
            raise BlockedError(f"Blender unavailable: {self.blender_version}")
        return self.blender_version

    def inspect_morph(self, main: File, variant: File) -> tuple[dict, dict]:
        dependencies = self.blender_validation_dependencies | {"blender": self.require_blender()}
        key = (main.digest, variant.digest)
        if key not in self.morph_reports:
            scratch = confined(self.graph.paths.cache_root, "tmp")
            scratch.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=scratch) as temporary:
                root = Path(temporary)
                inputs = {}
                for port, item in {"main": main, "variant": variant}.items():
                    inputs[port] = root / port
                    verified_copy(item.path, inputs[port], (item.digest, item.size))
                output = root / "morph.json"
                blender.run("morph_compatible", inputs, {}, {"main": output}, self.providers.blender_executable)
                self.morph_reports[key] = checks.read_report(output)
        return self.morph_reports[key], dependencies

    def receipts(self, names, inputs, outputs):
        return checks.receipts(names, inputs, outputs, morph=self.inspect_morph)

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
            except (BlockedError, RestoreRequired) as error:
                action = Action("blocked", str(error))
            except (ConfigError, ValidationError) as error:
                action = Action("invalid", str(error))
            except checks.FailedChecks as error:
                action = Action("failed", str(error), receipts=error.reports)
            except (ArtifactError, OSError, ValueError, sqlite3.Error) as error:
                action = Action("failed", str(error))
            self.actions[key] = action

    def resume(self, node: Node) -> None:
        journal = self.journal_path(node)
        if journal.exists():
            self.materialize(node, journal)
        self.overrides.resume(node)

    def prepare(self, node: Node) -> Prepared | Action:
        if self.journal_path(node).exists() or self.overrides.journal(node).exists():
            return Action("blocked", "an interrupted operation needs a build to resume")
        settings = self.graph.resolve(node)
        processor = PROCESSORS.get(node.processor)
        if settings.get("ports") and node.processor in {"fixture.write", "fixture.generate"}:
            if settings["ports"].keys() - node.outputs.keys():
                raise ConfigError(f"{node.processor} settings name an undeclared output")
        lock = read_lock(node)
        selected = lock["steps"].get(node.key.step, {})
        if node.processor in ("source", "alias") and self.overrides.metadata(node).base:
            return Action("blocked", "the file source or alias has a recorded working copy")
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
        unavailable_checks = set(node.checks) - checks.AVAILABLE
        if unavailable_checks:
            return Action(
                "blocked", "unavailable checks: " + ", ".join(sorted(unavailable_checks)), changes
            )
        if "morph_compatible" in node.checks:
            self.require_blender()
        if node.processor in ("source", "alias"):
            outputs = {"main": inputs.get("source", inputs["main"])}
            reports = self.receipts(node.checks, inputs, outputs)
            checks.require_pass(reports)
            return Action(
                node.processor, "using input bytes directly", changes, outputs,
                input_files=inputs, receipts=reports,
            )
        external = node.processor in EXTERNAL
        studio_sources = {}
        studio_operation = None
        tools = {}
        if processor.run is None and not external:
            return Action("blocked", f"processor {node.processor} is unavailable", changes)
        if external:
            self.check_provider_contract(node, settings, inputs)
            if EXTERNAL[node.processor] == "tripo_studio":
                studio_operation = studio_cache.operation(node.processor, inputs, settings)
                dependencies = {}
                if node.processor in studio_operations.SCHEMAS:
                    studio_sources = self.studio_sources(node, inputs, settings)
                if studio_sources:
                    dependencies["studio_sources"] = fingerprint(studio_sources)
            else:
                script = {"tripo": tripo, openrouter.PROCESSOR: openrouter}.get(node.processor, codex)
                dependencies = {
                    "processor_script": hash_file(Path(script.__file__))[0],
                    "file_formats": hash_file(Path(formats.__file__))[0],
                }
        elif processor.run is blender.run:
            tools = {"blender": self.require_blender()}
            dependencies = {
                "processor_script": hash_file(Path(blender.__file__))[0],
                "blender_script": hash_file(blender.EXPORT_SCRIPT)[0],
                "file_formats": hash_file(Path(formats.__file__))[0],
            }
            if node.processor == "blender.lod" and "target_triangles" in settings:
                dependencies["blender_operation"] = hash_file(blender.LOD_SCRIPT)[0]
            elif node.processor != "blender.export":
                dependencies["blender_operation"] = hash_file(blender.PROCESS_SCRIPT)[0]
            if node.processor in validation_contract.BLENDER:
                dependencies |= self.blender_validation_dependencies
        elif node.processor in validation_contract.NATIVE:
            dependencies = self.validation_dependencies | {"processor_script": hash_file(Path(native.__file__))[0]}
        elif processor.run in (meshopt.run, gltf_bundle.run):
            dependencies = {}
        else:
            if node.processor == blender_script.PROCESSOR and (
                "script" not in inputs or inputs.keys() - {"script", "model"}
                or set(node.outputs) != {"main"}
                or Path(node.outputs["main"]).suffix.lower() not in blender_script.MESH_SUFFIXES
            ):
                raise ConfigError(f"{node.key}: expected script, optional model and one GLB or Blender output")
            dependencies = {"processor_script": self.script_hash}
        revision = processor.revision() if callable(processor.revision) else processor.revision
        if studio_operation is not None:
            revision = f"{studio_operation}:{studio_cache.CACHE_REVISIONS[studio_operation]}"
        descriptor = Descriptor(
            version=1, processor=node.processor, revision=revision, settings=settings,
            inputs={port: item.digest for port, item in inputs.items()}, outputs=node.outputs,
            dependencies=dependencies, tools=tools,
        )
        fp = fingerprint(descriptor.model_dump())
        legacy = {}
        if studio_operation is not None:
            for hashes in studio_cache.legacy_dependencies(studio_operation):
                old = descriptor.model_copy(update={"revision": "1", "dependencies": dependencies | hashes})
                legacy[fingerprint(old.model_dump())] = old
        return Prepared(descriptor, fp, inputs, changes, lock, selected, studio_sources, legacy)

    def visit(
        self, node: Node, *, connection: sqlite3.Connection | None = None,
        validate: bool = False,
    ) -> Action:
        if connection is not None:
            self.resume(node)
        prepared = self.prepare(node)
        if isinstance(prepared, Action):
            return prepared
        fp, selected = prepared.fingerprint, prepared.selected
        compatible = prepared.compatible_fingerprints
        selected_fp = selected.get("fingerprint")
        missing = self.generated_missing(node, selected)
        generative = PROCESSORS[node.processor].generative
        decisions = {
            entry["candidate"]: entry for entry in prepared.lock.get("decisions", [])
            if entry.get("step") == node.key.step and entry.get("fingerprint") in compatible
            and not entry.get("purpose")
        }
        pending = [
            entry for entry in pending_candidates(prepared.lock, node.key.step)
            if entry.get("fingerprint") in compatible and not entry.get("purpose")
        ]
        stored = (
            self.store.get(selected_fp, selected["candidate"]) if selected_fp in compatible else None
        )
        matching = stored[1] if stored else None
        if matching is not None and decisions.get(matching.result_id, {}).get("decision") == "rejected":
            raise ArtifactError("the active selection has been rejected")
        if validate:
            if selected_fp not in compatible:
                return Action("blocked", "no current selection to validate", prepared.changes, fp=fp)
            if matching is None or missing:
                raise ArtifactError("selected result or materialized output is missing")
        if matching is not None:
            if connection is not None:
                self.store.index_result(connection, stored[0], matching)
            self.check_reproducibility(selected, files_for_result(self.store, matching), node.outputs)
            action = "restore" if missing else "current"
            return self.accepted(
                node, prepared, matching, action, "selected result verified",
                select=missing and connection is not None, status=selected["status"],
                candidates=[entry["candidate"] for entry in pending],
            )
        for entry in reversed(tuple(decisions.values())):
            if entry.get("decision") != "approved":
                continue
            approved = self.store.get(entry["fingerprint"], entry["candidate"])
            if approved is None:
                raise RestoreRequired(f"restore approved candidate {entry['candidate']}")
            path, result = approved
            if output_hashes(result) != entry["outputs"]:
                raise ArtifactError("historically approved candidate bytes changed")
            if connection is not None:
                self.store.index_result(connection, path, result)
            return self.accepted(
                node, prepared, result, "reuse", "verified previously approved result",
                select=connection is not None,
                status="approved" if entry["policy"] == "manual" else "complete",
            )
        eligible = sorted((
            result for key in compatible for result in self.store.find(key, connection)
            if result.kind == ("generative" if generative else "deterministic")
            and (not generative or (result.origin.asset, result.origin.step) == (node.key.asset, node.key.step))
        ), key=lambda result: (result.created_at, result.result_id))
        if not generative and len({tuple(sorted(output_hashes(result).items())) for result in eligible}) > 1:
            raise ArtifactError("multiple results disagree for this deterministic fingerprint")
        by_id = {result.result_id: result for result in eligible}
        unreviewed = [
            result for result in eligible if result.result_id not in decisions
            and all(result.result_id != entry["candidate"] for entry in pending)
        ]
        if pending:
            reports = [
                report for entry in pending if entry.get("candidate") in by_id
                for report in self.receipts(
                    node.checks, prepared.inputs, files_for_result(self.store, by_id[entry["candidate"]])
                )
            ]
            failed = any(not report["passed"] for report in reports)
            return Action(
                "failed" if failed else "blocked",
                "pending candidate failed checks" if failed else "candidate awaiting review",
                prepared.changes, fp=fp, receipts=reports,
                candidates=[entry["candidate"] for entry in pending],
            )
        if unreviewed:
            result = unreviewed[-1]
            forced = result.provider and any(
                job.get("forced") and job["request_id"] == result.result_id
                for _, job in self.jobs.entries(node.key)
            )
            if node.approval == "automatic" and not forced:
                if selected.get("fingerprint") == fp and not generative:
                    self.check_reproducibility(selected, files_for_result(self.store, result), node.outputs)
                return self.accepted(
                    node, prepared, result, "reuse", "verified matching result",
                    select=connection is not None,
                )
            if connection is not None:
                return self.queue_candidate(node, prepared, result, forced=bool(forced))
            return Action("blocked", "a matching result needs approval", prepared.changes, fp=fp)
        if any(entry.get("decision") == "rejected" for entry in decisions.values()):
            return Action(
                "blocked", "matching candidates were rejected; use regenerate for a new candidate",
                prepared.changes, fp=fp,
            )
        reason = "no matching result" if not selected else (
            "selected result is missing from local storage" if selected_fp in compatible
            else "resolved inputs or processor contract changed"
        )
        if connection is None:
            if node.processor in EXTERNAL:
                active = [job for _, job in self.jobs.entries(node.key) if any(
                    active_job(job, key) for key in compatible
                )]
                if active:
                    job = active[-1]
                    states = {"prepared", "submitted", "downloaded"}
                    if job["provider"] == "tripo_studio":
                        states.update({"submitting", "uncertain"})
                    resumable = job["fingerprint"] in compatible and job["state"] in states
                    reason = f"provider job {job['request_id']} is {job['state']}"
                    return Action("build" if resumable else "blocked", reason, prepared.changes, fp=fp)
            return Action("build", reason, prepared.changes, fp=fp)
        forced = False
        if node.processor in EXTERNAL:
            result, prepared, forced = self.execute_provider(node, prepared, connection)
        else:
            result = self.execute(node, prepared, connection, persistent=node.approval == "manual")
        if node.approval == "manual" or forced:
            return self.queue_candidate(node, prepared, result, forced=forced)
        return self.accepted(node, prepared, result, "built", reason, select=True)

    @staticmethod
    def check_provider_contract(node: Node, settings: dict, inputs: dict[str, File]) -> None:
        suffix = Path(node.outputs["main"]).suffix.lower()
        if set(node.outputs) != {"main"}:
            raise ConfigError(f"{node.key}: provider requires a single main output")
        if node.processor in {"tripo.studio", studio_operations.SMART_MESH} and set(inputs) & set(studio_mcp.VIEWS):
            if (settings.get("prompt") is not None or "front" not in inputs or len(inputs) < 2
                    or set(inputs) - set(studio_mcp.VIEWS) or suffix != ".glb"):
                raise ConfigError(f"{node.key}: Studio multiview requires front and at least one of left, back, or right, no prompt, and GLB output")
            return
        if node.processor in {"tripo", "tripo.studio"}:
            text = node.processor == "tripo.studio" and settings.get("prompt") is not None
            expected = set() if text else {"main"}
            if set(inputs) != expected or suffix != ".glb":
                source = "a prompt with no input ports" if text else "a main image input"
                raise ConfigError(f"{node.key}: Tripo requires {source} and GLB output")
        if node.processor in studio_operations.SCHEMAS:
            if node.processor == studio_operations.MOTION:
                expected, extension = set(), ".motion"
            elif node.processor == studio_operations.SMART_MESH and settings["prompt"] is not None:
                expected, extension = set(), ".glb"
            elif node.processor == studio_operations.RETARGET and settings["preset"] is None:
                expected, extension = {"main", "motion"}, ".glb"
            else:
                expected, extension = {"main"}, ".glb"
            if set(inputs) != expected or suffix != extension:
                ports = ", ".join(sorted(expected)) or "no input ports"
                raise ConfigError(f"{node.key}: {node.processor} requires {ports} and a {extension} output")
        if node.processor in IMAGE_PROCESSORS and (suffix != ".png" or not settings["prompt"].strip()):
            raise ConfigError(f"{node.key}: image generation requires a prompt and PNG output")
        if node.processor == "astra":
            if not settings["instructions"].strip() or inputs.keys() - {"main", "reference"}:
                raise ConfigError(f"{node.key}: Astra requires a prompt and accepts only main and reference inputs")
            if suffix != ".py" and (suffix not in blender_script.MESH_SUFFIXES or "main" not in inputs):
                raise ConfigError(f"{node.key}: Astra requires a .py output or a main model with GLB or Blender output")

    def studio_sources(self, node: Node, inputs: dict[str, File], settings: dict) -> dict[str, str]:
        sources = {}
        for role, binding in node.inputs.items():
            if not isinstance(binding, OutputRef) or role not in {"main", "motion"}:
                continue
            result = self.actions[binding.key].result
            if (
                result is None or result.provider != "tripo_studio"
                or result.outputs[binding.port].sha256 != inputs[role].digest
            ):
                continue
            refs = result.provider_refs or {}
            if role == "motion" and refs.get("motion_id"):
                sources["motion_id"] = refs["motion_id"]
            elif role == "main" and node.processor != studio_operations.SMART_MESH:
                if refs.get("model_id"):
                    sources["model_id"] = refs["model_id"]
                elif result.descriptor.processor == "tripo.studio" and result.task_id:
                    sources["model_task"] = result.task_id
        if node.processor == studio_operations.RETARGET and not (settings["preset"] or sources.get("motion_id")):
            raise ConfigError(f"{node.key}: link the motion port to an accepted Studio text-to-motion result")
        return sources

    def execute_provider(self, node, prepared, connection, *, force=False):
        @contextmanager
        def wait():
            connection.commit()
            with self.remote_wait():
                yield

        referenced = {prepared.selected.get("candidate")}
        referenced.update(
            item.get("candidate") for name in ("pending", "decisions")
            for item in prepared.lock.get(name, []) if item.get("step") == node.key.step
        )
        (path, result), forced = self.jobs.execute(
            node.key, prepared.descriptor, prepared.inputs, force=force, offline=self.offline,
            referenced=referenced, run_id=self.run_id, wait=wait, studio_sources=prepared.studio_sources,
            legacy_descriptors=prepared.legacy_descriptors,
        )
        graph = load_graph(self.graph.paths)
        updated = graph.nodes.get(node.key)
        if updated is None or updated.checks != node.checks or updated.approval != node.approval:
            raise BlockedError("recipe changed during the provider job; review the new plan")
        verify = Runner(graph, offline=True, providers=self.providers)
        verify.process(graph.ancestors(updated.dependencies), validate=True)
        current = verify.prepare(updated)
        if (
            isinstance(current, Action) or current.fingerprint != prepared.fingerprint
            or current.selected != prepared.selected
        ):
            raise BlockedError("inputs or selection changed during the provider job; result retained")
        self.store.index_result(connection, path, result)
        return result, current, forced

    def accepted(
        self, node: Node, prepared: Prepared, result: Result, action: str, reason: str,
        *, select: bool = False, status: str = "complete", candidates: list[str] | None = None,
    ) -> Action:
        generated = files_for_result(self.store, result)
        generated_reports = self.receipts(node.checks, prepared.inputs, generated)
        checks.require_pass(generated_reports)
        outputs, conflicts = self.overrides.scan(node, result.descriptor.outputs, generated)
        reports = generated_reports
        if not conflicts and outputs != generated:
            reports = self.receipts(node.checks, prepared.inputs, outputs)
            checks.require_pass(reports)
        if select:
            if conflicts:
                self.store.persist_result(result)
                for conflict in conflicts:
                    edit = conflict["edit"]
                    self.store.persist_file(edit.path, edit.output(conflict["file"]))
            updates = {}
            if result.kind == "generative" and not any(
                item.get("candidate") == result.result_id and item.get("step") == node.key.step
                for item in prepared.lock.get("decisions", [])
            ):
                decision = review_decision(candidate_entry(node, result, generated_reports),
                                           "approved", policy="automatic")
                updates["decisions"] = prepared.lock.get("decisions", []) + [decision]
            self.select(node, prepared.inputs, result, generated, status=status, **updates)
        if conflicts:
            names = ", ".join(conflict["file"] for conflict in conflicts)
            return Action("blocked", f"manual base conflict: {names}", prepared.changes, fp=result.fingerprint)
        return Action(
            action, reason, prepared.changes, outputs, result.fingerprint, result, prepared.inputs,
            reports, candidates or [],
        )

    def queue_candidate(
        self, node: Node, prepared: Prepared, result: Result, *, forced: bool = False,
    ) -> Action:
        self.store.persist_result(result)
        reports = self.receipts(node.checks, prepared.inputs, files_for_result(self.store, result))
        lock = read_lock(node)
        pending = lock.setdefault("pending", [])
        if not any(item["candidate"] == result.result_id for item in pending):
            pending.append(candidate_entry(node, result, reports, forced=forced))
            write_json(lock_path(node), lock)
        failed = any(not report["passed"] for report in reports)
        return Action(
            "failed" if failed else "blocked",
            "candidate failed checks" if failed else "candidate awaiting review",
            prepared.changes, fp=result.fingerprint, result=result, receipts=reports,
            candidates=[result.result_id],
        )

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

    def execute(
        self, node: Node, prepared: Prepared, connection: sqlite3.Connection, *,
        persistent: bool = False,
    ) -> Result:
        processor = PROCESSORS[node.processor]
        descriptor = prepared.descriptor
        scratch = confined(self.graph.paths.cache_root, "tmp")
        scratch.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=scratch) as temporary:
            directory = Path(temporary)
            staged_inputs = {}
            for port, item in prepared.inputs.items():
                staged = directory / "inputs" / port
                verified_copy(item.path, staged, (item.digest, item.size))
                staged_inputs[port] = staged
            staged_outputs = {
                port: confined(directory, f"outputs/{filename}") for port, filename in node.outputs.items()
            }
            for path in staged_outputs.values():
                path.parent.mkdir(parents=True, exist_ok=True)
            if processor.run is blender.run:
                processor.run(node.processor, staged_inputs, descriptor.settings, staged_outputs, self.providers.blender_executable)
            elif node.processor in validation_contract.NATIVE:
                processor.run(node.processor, staged_inputs, descriptor.settings, staged_outputs)
            else:
                processor.run(staged_inputs, descriptor.settings, staged_outputs)
            outputs = {port: File.read(path) for port, path in staged_outputs.items()}
            if not processor.generative:
                previous = self.store.find(prepared.fingerprint)
                hashes = {f"generated/{node.outputs[port]}": item.digest for port, item in outputs.items()}
                if any(output_hashes(result) != hashes for result in previous if result.kind == "deterministic"):
                    raise ArtifactError("multiple results disagree for this deterministic fingerprint")
                if prepared.selected.get("fingerprint") == prepared.fingerprint:
                    self.check_reproducibility(prepared.selected, outputs, node.outputs)
            manifest, result = self.store.record(
                node.key, descriptor, staged_outputs,
                kind="generative" if processor.generative else "deterministic",
                persistent=persistent or processor.generative,
            )
            self.store.index_result(connection, manifest, result)
            return result

    def select(
        self, node: Node, inputs: dict[str, File], result: Result, outputs: dict[str, File],
        *, status: str = "complete", **updates,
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
            "status": status, "candidate": result.result_id,
        }
        journal = self.journal_path(node)
        write_json(journal, {
            "version": 1, "before": lock["steps"].get(node.key.step), "after": selection,
            "sizes": {relative: item.size for relative, item in paths.items()},
            "updates": prepare_updates(lock, **updates),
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
        apply_updates(lock, data.get("updates", {}), journal)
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
