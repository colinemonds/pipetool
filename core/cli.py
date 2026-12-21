"""Parse CLI requests and render pipeline reports."""

import argparse
import asyncio
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

import portalocker
from pydantic import ValidationError

from core.build import ISSUE_CODES, READY, Runner
from core.config import ConfigError, Graph, Key, asset_id, confined, identifier, load_graph
from core.jobs import Jobs
from core.paths import WorkspacePaths
from core.provider_config import ProviderConfig
from core.release import Releases
from core.review import Review
from core.store import ArtifactError, BlockedError, RestoreRequired, Store
from generators import studio_mcp
from generators.tripo import ProviderUnavailable


REVIEW_COMMANDS = {"regenerate", "review", "approve", "reject", "edit", "conflicts", "resolve", "revert"}
WRITE_COMMANDS = (REVIEW_COMMANDS - {"review", "conflicts"}) | {"build", "cache", "restore", "reconcile"}


@dataclass(frozen=True)
class Request:
    command: str
    targets: tuple[str, ...]
    json: bool
    dot: bool
    cache_command: str | None
    step: str | None
    candidate: str | None
    filename: str | None
    strategy: str | None
    instructions: str
    reason: str | None
    revision: str | None
    offline: bool
    job: str | None
    task: str | None
    recovered: Path | None
    config: Path | None
    studio_command: str | None
    print_url: bool
    open_port: str | None


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ConfigError(message)


def parse(argv: list[str]) -> Request:
    parser = Parser(prog="pipeline.py")
    parser.add_argument("--json", action="store_true", help="emit a versioned JSON report")
    parser.add_argument("--config", type=Path, help="provider settings file (default: .pipetool.config in the working directory)")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("status", "inspect the workspace and current results"),
        ("plan", "show definite and conditional work"),
        ("explain", "show the reasons and input changes for an asset"),
        ("dependents", "list downstream assets"),
        ("graph", "show the dependency graph"),
        ("build", "build local results and publish passing asset snapshots"),
        ("validate", "check existing effective results"),
        ("regenerate", "generate one fresh candidate for review"),
        ("review", "inspect pending candidates and their checks"),
        ("approve", "accept one reviewed candidate"),
        ("reject", "reject one reviewed candidate"),
        ("edit", "materialize working copies for human edits"),
        ("conflicts", "inspect working copies with changed bases"),
        ("resolve", "reconcile a working copy with its new base"),
        ("revert", "remove a working copy's active override"),
        ("restore", "materialize an accepted release from versioned artifacts"),
        ("jobs", "show provider jobs recorded by this checkout"),
        ("reconcile", "record the verified outcome of an interrupted provider job"),
        ("studio", "authorize or inspect the Tripo Studio MCP connection"),
        ("cache", "manage the derived index"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        command.add_argument("--config", type=Path, default=argparse.SUPPRESS)
        if name == "studio":
            studio_commands = command.add_subparsers(dest="studio_command", required=True)
            for operation, description in (
                ("login", "authorize Tripo Studio in the browser"),
                ("tools", "list the connected Studio tools without submitting work"),
            ):
                option = studio_commands.add_parser(operation, help=description)
                option.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
                option.add_argument("--config", type=Path, default=argparse.SUPPRESS)
                if operation == "login":
                    option.add_argument(
                        "--print-url", action="store_true", help="print the authorization URL and wait for sign-in",
                    )
        elif name == "cache":
            cache_commands = command.add_subparsers(dest="cache_command", required=True)
            rebuild = cache_commands.add_parser("rebuild", help="verify manifests and replace the index")
            rebuild.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
            rebuild.add_argument("--config", type=Path, default=argparse.SUPPRESS)
        elif name in ("explain", "dependents"):
            command.add_argument("targets", nargs=1, metavar="ID")
        elif name == "reconcile":
            command.add_argument("targets", nargs=1, metavar="ID")
            command.add_argument("--step", required=True)
            command.add_argument("--job", required=True)
            choice = command.add_mutually_exclusive_group(required=True)
            choice.add_argument("--task")
            choice.add_argument("--output", dest="recovered", type=Path)
            choice.add_argument("--abandon", action="store_true")
        elif name in REVIEW_COMMANDS:
            optional = name in ("review", "conflicts")
            command.add_argument("target", nargs="?" if optional else None, metavar="ID")
            command.add_argument("--step", required=not optional)
            if name in ("review", "approve", "reject"):
                command.add_argument("--candidate", required=name != "review")
            if name == "review":
                command.add_argument("--open", action="store_true", help="open a candidate output in the default application")
                command.add_argument("--port", help="output to open (default: main)")
            if name in ("approve", "reject"):
                command.add_argument("--reason")
            if name in ("edit", "resolve", "revert"):
                command.add_argument("--file", dest="filename")
            if name == "resolve":
                strategies = command.add_mutually_exclusive_group(required=True)
                for strategy in ("discard", "keep", "replace", "reapply"):
                    strategies.add_argument(f"--{strategy}", action="store_const", const=strategy, dest="strategy")
                command.add_argument("--instructions", default="")
        else:
            command.add_argument("targets", nargs="*", metavar="ID")
        if name == "graph":
            command.add_argument("--dot", action="store_true")
        if name in ("build", "regenerate", "restore"):
            command.add_argument("--offline", action="store_true", help="run local steps only")
        if name == "restore":
            command.add_argument("--revision", help="materialize a specific retained revision")
    args = parser.parse_args(argv)
    if getattr(args, "dot", False) and args.json:
        raise ConfigError("--json and --dot are mutually exclusive")
    targets = tuple(getattr(args, "targets", ()))
    if getattr(args, "target", None):
        targets = (args.target,)
    if getattr(args, "revision", None) is not None and len(targets) != 1:
        raise ConfigError("--revision requires exactly one asset ID")
    if getattr(args, "candidate", None) == "":
        raise ConfigError("--candidate requires a candidate ID or unique prefix")
    if getattr(args, "job", None) == "":
        raise ConfigError("--job requires a job ID or unique prefix")
    open_port = getattr(args, "port", None)
    if getattr(args, "open", False):
        open_port = identifier(open_port) if open_port is not None else "main"
    elif open_port is not None:
        raise ConfigError("--port requires --open")
    return Request(
        args.command, targets, args.json,
        getattr(args, "dot", False), getattr(args, "cache_command", None),
        getattr(args, "step", None), getattr(args, "candidate", None),
        getattr(args, "filename", None), getattr(args, "strategy", None),
        getattr(args, "instructions", ""), getattr(args, "reason", None), getattr(args, "revision", None),
        getattr(args, "offline", False), getattr(args, "job", None), getattr(args, "task", None),
        getattr(args, "recovered", None),
        args.config,
        getattr(args, "studio_command", None),
        getattr(args, "print_url", False),
        open_port,
    )


def report_for(command: str, targets: tuple[str, ...] = ()) -> dict:
    return {
        "version": 1, "command": command, "targets": list(targets), "actions": [],
        "cost_bounds": {"credits": {"min": 0, "max": 0}}, "issues": [], "status": "ok",
    }


def finish(report: dict, code: int) -> int:
    report["status"] = {0: "ok", 2: "invalid", 3: "blocked", 4: "failed"}[code]
    return code


def workspace_lock(paths: WorkspacePaths):
    paths.cache_root.mkdir(parents=True, exist_ok=True)
    return portalocker.Lock(confined(paths.cache_root, "workspace.lock"), mode="a", timeout=10)


def run_review(request: Request, runner: Runner, report: dict) -> int:
    asset = request.targets[0] if request.targets else None
    review = Review(runner)
    command = request.command
    if command in ("review", "approve", "reject"):
        candidates = review.candidates(asset, request.step, request.candidate)
        if command == "review":
            if request.open_port is not None and len(candidates) != 1:
                if not candidates:
                    raise BlockedError("No pending candidates match this review.")
                raise ConfigError("Multiple pending candidates match. Use --candidate to select one.")
            report["candidates"] = []
            for node, entry in candidates:
                try:
                    report["candidates"].append(review.report(node, entry, open_port=request.open_port))
                except (ArtifactError, BlockedError, OSError) as error:
                    report["issues"].append(issue(node.key.asset, error))
            return issue_exit(report)
        node, entry = candidates[0]
        decision = "approved" if command == "approve" else "rejected"
        report["decision"] = {"asset": node.key.asset, **review.decide(node, entry, decision, request.reason)}
    elif command == "conflicts":
        report["conflicts"] = review.conflicts(asset, request.step)
    else:
        node = review.node(asset, request.step)
        if command == "regenerate":
            candidate, failed = review.regenerate(node)
            report["candidates"] = [candidate]
            return 4 if failed else 0
        if command == "edit":
            report["working_copies"] = review.edit(node, request.filename)
        else:
            strategy = request.strategy if command == "resolve" else "revert"
            result = review.resolve(node, strategy, request.filename, request.instructions)
            if "candidate" in result:
                report["candidates"] = [result["candidate"]]
                return 4 if any(not check["passed"] for check in result["candidate"]["checks"]) else 0
            if "reverted" in result:
                report["reverted"] = result["reverted"]
            else:
                report["resolution"] = result
    return 0


def issue(asset: str, error: Exception) -> dict:
    kind = (
        "blocked" if isinstance(error, (BlockedError, RestoreRequired))
        else "invalid" if isinstance(error, (ConfigError, ValidationError))
        else "failed"
    )
    return {"asset": asset, "kind": kind, "message": str(error)}


def issue_exit(report: dict, *, execution: bool = True) -> int:
    kinds = {item["kind"] for item in report["issues"]}
    if execution and "failed" in kinds:
        return 4
    if "invalid" in kinds:
        return 2
    return 3 if execution and "blocked" in kinds else 0


def publish(runner: Runner, targets: tuple[str, ...], report: dict) -> None:
    releases = Releases(runner.graph.paths)
    graph = runner.graph
    ready = tuple(asset for asset in targets if all(
        runner.actions[key].action in READY for key in graph.scope((asset,))
    ))
    verified = None
    if ready:
        try:
            verified = Runner(load_graph(graph.paths), providers=runner.providers)
            verified.process(verified.graph.scope(ready), validate=True)
        except (ConfigError, KeyError) as error:
            report["issues"].append(issue("", BlockedError(f"workspace changed during build: {error}")))
            verified = None
    publications = []
    for asset in targets:
        try:
            if verified is not None and asset in ready:
                old_scope = graph.scope((asset,))
                new_scope = verified.graph.scope((asset,))
                unchanged = old_scope == new_scope and all(
                    verified.actions[key].action in READY
                    and runner.actions[key].outputs == verified.actions[key].outputs
                    and runner.actions[key].receipts == verified.actions[key].receipts
                    and runner.actions[key].fp == verified.actions[key].fp
                    for key in new_scope
                )
                if not unchanged:
                    raise BlockedError(f"{asset}: build snapshot changed before publication")
                publications.append(releases.publish(verified, asset))
                continue
        except (ArtifactError, BlockedError, ConfigError, OSError, ValidationError) as error:
            report["issues"].append(issue(asset, error))
        try:
            previous = releases.restore(asset, optional=True)
            if previous is not None:
                publications.append(previous | {"previous": True})
        except (ArtifactError, BlockedError, ConfigError, OSError, ValidationError) as error:
            report["issues"].append(issue(asset, error))
    report["publications"] = publications


def run_graph(request: Request, graph: Graph, report: dict, providers: ProviderConfig, remote_wait=nullcontext) -> int:
    runner = Runner(graph, offline=request.offline, remote_wait=remote_wait, providers=providers)
    if request.command in REVIEW_COMMANDS:
        return run_review(request, runner, report)
    targets = request.targets or tuple(sorted(graph.targets))
    unknown = set(targets) - graph.targets.keys()
    if unknown:
        raise ConfigError(f"unknown assets: {', '.join(sorted(unknown))}")
    report["targets"] = list(dict.fromkeys(targets))
    scope = graph.scope(targets)
    if request.command == "status":
        report["workspace"] = {
            "repository": str(graph.paths.repo_root), "data": str(graph.paths.data_root),
            "tool": str(graph.paths.tool_root), "cache": str(graph.paths.cache_root),
        }
    if request.command == "dependents":
        seed = {key for key in graph.nodes if key.asset in targets}
        report["dependents"] = sorted({key.asset for key in runner.downstream(seed)} - set(targets))
        return 0
    if request.command == "graph":
        report["graph"] = [
            {"step": str(key), "dependencies": [str(item) for item in sorted(graph.nodes[key].dependencies)]}
            for key in graph.order if key in scope
        ]
        return 0

    command = request.command
    if command == "build":
        runner.store.ensure_index()
        with closing(runner.store.connect(graph.paths.database)) as connection:
            runner.process(scope, connection=connection)
    else:
        runner.process(scope, validate=command == "validate")
    report["actions"] = [
        runner.actions[key].report(graph.nodes[key]) for key in graph.order if key in scope
    ]
    if command == "plan" and request.json:
        for entry in report["actions"]:
            key = Key(entry["asset"], entry["step"])
            action = runner.actions[key]
            if action.action in {"current", "source", "alias"}:
                entry["output_files"] = {
                    port: file.output(graph.nodes[key].outputs[port]).model_dump() | {"path": str(file.path)}
                    for port, file in action.outputs.items()
                }
    if not request.offline and any(
        entry.get("provider") and (
            entry["action"] in {"build", "conditional", "built"}
            or entry["action"] in {"blocked", "failed"} and entry.get("candidate")
        )
        for entry in report["actions"]
    ):
        report["cost_bounds"]["credits"]["max"] = None
    report["issues"] = [
        {"asset": item["asset"], "step": item["step"], "kind": item["action"], "message": item["reason"]}
        for item in report["actions"] if item["action"] in ISSUE_CODES
    ]
    if request.targets and command in ("plan", "explain", "build"):
        downstream = runner.downstream(scope)
        outside = graph.ancestors(downstream)
        runner.process(outside)
        report["downstream_stale"] = sorted({
            key.asset for key in downstream if key.asset not in targets
            and runner.actions[key].action not in ("current", "source", "alias")
        })
    if command == "build":
        publish(runner, tuple(report["targets"]), report)
    elif command in ("status", "plan", "explain"):
        releases = Releases(graph.paths)
        report["publications"] = [
            {"asset": asset, "revision": release["revision"]}
            for asset in report["targets"] if (release := releases.metadata(asset))
        ]
    return issue_exit(report, execution=command in ("build", "validate"))


def run(request: Request, paths: WorkspacePaths, report: dict) -> int:
    confined(paths.repo_root, "pipeline")
    confined(paths.repo_root, "pipetool/.cache")
    providers = ProviderConfig.load(request.config)
    if request.command == "studio":
        jobs = Jobs(Store(paths))
        try:
            report["studio"] = asyncio.run(
                studio_mcp.catalogue(
                    jobs.studio_auth, login=request.studio_command == "login", print_url=request.print_url,
                )
            )
        except ProviderUnavailable as error:
            raise BlockedError(str(error)) from error
        if report["studio"]["missing_tools"]:
            report["issues"].append({
                "kind": "blocked",
                "message": "Tripo Studio is missing required tools: " + ", ".join(report["studio"]["missing_tools"]),
            })
            return 3
        return 0
    lock = workspace_lock(paths) if request.command in WRITE_COMMANDS else None

    @contextmanager
    def remote_wait():
        lock.release()
        try:
            yield
        finally:
            lock.acquire()

    with lock if lock is not None else nullcontext():
        if request.command == "cache":
            count, issues = Store(paths).rebuild()
            report["indexed_results"] = count
            report["issues"] = [{"kind": "failed", "message": issue} for issue in issues]
            return 4 if issues else 0
        if request.command == "restore":
            releases = Releases(paths)
            targets = request.targets or tuple(sorted(
                path.parent.relative_to(paths.assets_root).as_posix()
                for path in paths.assets_root.rglob("asset.lock.json")
            ))
            report["targets"] = list(targets)
            report["publications"] = []
            for asset in targets:
                try:
                    restored = releases.restore(asset, request.revision, optional=not request.targets)
                    if restored is not None:
                        report["publications"].append(restored)
                except (ArtifactError, BlockedError, ConfigError, OSError, ValidationError) as error:
                    report["issues"].append(issue(asset, error))
            return issue_exit(report)
        if request.command in ("jobs", "reconcile"):
            jobs = Jobs(Store(paths))
            if request.command == "reconcile":
                key = Key(asset_id(request.targets[0]), identifier(request.step))
                report["jobs"] = [jobs.reconcile(key, request.job, request.task, request.recovered)]
            else:
                targets = {asset_id(item) for item in request.targets}
                report["jobs"] = [job for _, job in jobs.entries() if not targets or job["asset"] in targets]
            return 0
        return run_graph(request, load_graph(paths), report, providers, remote_wait if lock else nullcontext)


def render(report: dict, *, as_json: bool, dot: bool = False) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=True))
        return
    if dot and "graph" in report:
        print("digraph pipeline {")
        for entry in report["graph"]:
            name = json.dumps(entry["step"])
            print(f"  {name};")
            for dependency in entry["dependencies"]:
                print(f"  {json.dumps(dependency)} -> {name};")
        print("}")
        return
    for name, value in report.get("workspace", {}).items():
        print(f"{name.capitalize()}: {value}")
    if report["command"] == "status" and "workspace" in report:
        print(f"Assets: {len(report['targets'])}")
        for asset in report["targets"]:
            print(f"  {asset}")
    for item in report.get("graph", []):
        print(f"{item['step']} <- {', '.join(item['dependencies']) or '(none)'}")
    if "dependents" in report:
        print("Dependents: " + (", ".join(report["dependents"]) or "(none)"))
    if "indexed_results" in report:
        print(f"Indexed results: {report['indexed_results']}")
    if "studio" in report:
        print("Tripo Studio tools:")
        for tool in report["studio"]["tools"]:
            print(f"  {tool}")
    for job in report.get("jobs", []):
        remote = f" ({job['remote_id']})" if job.get("remote_id") else ""
        print(f"{job['asset']}:{job['step']} {job['request_id']} {job['provider']} {job['state']}{remote}")
    if report.get("jobs") == []:
        print("No provider jobs.")
    for item in report["actions"]:
        print(f"{item['asset']}:{item['step']} {item['action']} ({item['reason']})")
        if item["pending"]:
            print(f"  Pending: {', '.join(item['pending'])}")
        for port, change in item["input_changes"].items():
            print(f"  {port}: {change['old'] or '(none)'} -> {change['new'] or '(none)'}")
    for candidate in report.get("candidates", []):
        print(f"{candidate['asset']}:{candidate['step']} {candidate['candidate']} ({candidate['kind']})")
        origin = candidate["origin"]
        print(f"  Origin: {origin['asset']}:{origin['step']} at {candidate['created_at']}")
        print(f"  Processor: {candidate['descriptor']['processor']}")
        if candidate["provider"]:
            print(f"  Provider: {candidate['provider']} ({candidate['task_id'] or 'no task ID'})")
        print(f"  Selected: {candidate['selected'] or '(none)'}")
        if candidate["stale"]:
            print(f"  Stale: {candidate['stale']}")
        if candidate["comparison_issue"]:
            print(f"  Selected comparison unavailable: {candidate['comparison_issue']}")
        for port, change in candidate["input_changes"].items():
            print(f"  Input {port}: {change['old'] or '(none)'} -> {change['new'] or '(none)'}")
        latest_checks = candidate["current_checks"]
        if latest_checks is not None and latest_checks != candidate["checks"]:
            print("  Checks recomputed for the current recipe")
        for check in candidate["checks"] if latest_checks is None else latest_checks:
            print(f"  {check['validator']}: {'passed' if check['passed'] else 'failed'}")
            for finding in check["findings"]:
                print(f"    {finding['message']}")
        for port, diff in candidate["differences"].items():
            print(f"  {port}: {diff['old'] or '(none)'} -> {diff['new'] or '(none)'}")
            if port in candidate["selected_paths"]:
                print(f"    Selected path: {candidate['selected_paths'][port]}")
            if port in candidate["candidate_paths"]:
                print(f"    Candidate path: {candidate['candidate_paths'][port]}")
            for line in diff["diff"]:
                print(f"    {line}")
        if opened := candidate.get("opened"):
            print(f"  Review copy ({opened['port']}): {opened['path']}")
    if "candidates" in report and not report["candidates"] and not report["issues"]:
        print("No pending candidates.")
    if decision := report.get("decision"):
        print(f"{decision['asset']}:{decision['step']} {decision['candidate']} {decision['decision']}")
    for path in report.get("working_copies", []):
        print(path)
    if resolution := report.get("resolution"):
        print(f"{resolution['strategy']}: {resolution['conflict']['file']}")
    for filename in report.get("reverted", []):
        print(f"Reverted: {filename}")
    for item in report.get("conflicts", []):
        print(f"{item['asset']}:{item['step']} {item['file']}")
        for name in ("old_base", "edit", "new_base"):
            version = item[name]
            print(f"  {name}: {version['path'] if version else '(removed output)'}")
    if "conflicts" in report and not report["conflicts"]:
        print("No manual base conflicts.")
    for release in report.get("publications", []):
        label = "Previous release" if release.get("previous") else "Published release"
        print(f"{label} for {release['asset']}: {release['revision']}")
        if "path" in release:
            print(f"  {release['path']}")
    if report.get("downstream_stale"):
        print("Downstream work outside scope: " + ", ".join(report["downstream_stale"]))
    for issue in report["issues"]:
        if "step" not in issue:
            print(issue["message"])
    if not report["actions"] and report["command"] in ("plan", "build", "validate") and not report["issues"]:
        print("No steps in scope.")


def main(repo_root: Path, argv: list[str] | None = None) -> int:
    import sys

    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        request = parse(arguments)
    except ConfigError as error:
        command = next((arg for arg in arguments if not arg.startswith("-")), "")
        report = report_for(command)
        report["issues"].append({"kind": "invalid", "message": str(error)})
        finish(report, 2)
        render(report, as_json="--json" in arguments)
        return 2
    subcommand = request.cache_command or request.studio_command
    command = f"{request.command} {subcommand}" if subcommand else request.command
    report = report_for(command, request.targets)
    try:
        code = run(request, WorkspacePaths(repo_root=repo_root.resolve()), report)
    except (ConfigError, ValidationError) as error:
        report["issues"].append({"kind": "invalid", "message": str(error)})
        code = 2
    except (BlockedError, RestoreRequired) as error:
        report["issues"].append({"kind": "blocked", "message": str(error)})
        code = 3
    except portalocker.exceptions.LockException as error:
        report["issues"].append({"kind": "blocked", "message": f"workspace lock unavailable: {error}"})
        code = 3
    except (ArtifactError, OSError, sqlite3.Error) as error:
        report["issues"].append({"kind": "failed", "message": str(error)})
        code = 4
    finish(report, code)
    render(report, as_json=request.json, dot=request.dot)
    return code
