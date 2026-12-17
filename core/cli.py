"""Parse CLI requests and render pipeline reports."""

import argparse
from contextlib import closing, nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

import portalocker

from core.build import ISSUE_CODES, Runner
from core.config import ConfigError, Graph, confined, load_graph
from core.paths import WorkspacePaths
from core.store import Store


@dataclass(frozen=True)
class Request:
    command: str
    targets: tuple[str, ...]
    json: bool
    dot: bool
    cache_command: str | None


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ConfigError(message)


def parse(argv: list[str]) -> Request:
    parser = Parser(prog="pipeline.py")
    parser.add_argument("--json", action="store_true", help="emit a versioned JSON report")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("status", "inspect the workspace and current results"),
        ("plan", "show definite and conditional work"),
        ("explain", "show the reasons and input changes for an asset"),
        ("dependents", "list downstream assets"),
        ("graph", "show the dependency graph"),
        ("build", "build local deterministic results"),
        ("validate", "check existing effective results"),
        ("cache", "manage the derived index"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name == "cache":
            cache_commands = command.add_subparsers(dest="cache_command", required=True)
            rebuild = cache_commands.add_parser("rebuild", help="verify manifests and replace the index")
            rebuild.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        elif name in ("explain", "dependents"):
            command.add_argument("targets", nargs=1, metavar="ID")
        else:
            command.add_argument("targets", nargs="*", metavar="ID")
        if name == "graph":
            command.add_argument("--dot", action="store_true")
        if name == "build":
            command.add_argument("--offline", action="store_true", help="run local steps only")
    args = parser.parse_args(argv)
    if getattr(args, "dot", False) and args.json:
        raise ConfigError("--json and --dot are mutually exclusive")
    return Request(
        args.command, tuple(getattr(args, "targets", ())), args.json,
        getattr(args, "dot", False), getattr(args, "cache_command", None),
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


def run_graph(request: Request, graph: Graph, report: dict) -> int:
    targets = request.targets or tuple(sorted(graph.targets))
    unknown = set(targets) - graph.targets.keys()
    if unknown:
        raise ConfigError(f"unknown assets: {', '.join(sorted(unknown))}")
    report["targets"] = list(dict.fromkeys(targets))
    runner = Runner(graph)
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
    actions = {item["action"] for item in report["actions"]}
    if "failed" in actions and command in ("build", "validate"):
        return 4
    if "invalid" in actions:
        return 2
    if "blocked" in actions and command in ("build", "validate"):
        return 3
    return 0


def run(request: Request, paths: WorkspacePaths, report: dict) -> int:
    confined(paths.repo_root, "pipeline")
    confined(paths.repo_root, "pipetool/.cache")
    write = request.command in ("build", "cache")
    with workspace_lock(paths) if write else nullcontext():
        if request.command == "cache":
            count, issues = Store(paths).rebuild()
            report["indexed_results"] = count
            report["issues"] = [{"kind": "failed", "message": issue} for issue in issues]
            return 4 if issues else 0
        return run_graph(request, load_graph(paths), report)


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
    for item in report["actions"]:
        print(f"{item['asset']}:{item['step']} {item['action']} ({item['reason']})")
        for port, change in item["input_changes"].items():
            print(f"  {port}: {change['old'] or '(none)'} -> {change['new'] or '(none)'}")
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
    command = f"cache {request.cache_command}" if request.cache_command else request.command
    report = report_for(command, request.targets)
    try:
        code = run(request, WorkspacePaths(repo_root=repo_root.resolve()), report)
    except ConfigError as error:
        report["issues"].append({"kind": "invalid", "message": str(error)})
        code = 2
    except portalocker.exceptions.LockException as error:
        report["issues"].append({"kind": "blocked", "message": f"workspace lock unavailable: {error}"})
        code = 3
    except (OSError, sqlite3.Error) as error:
        report["issues"].append({"kind": "failed", "message": str(error)})
        code = 4
    finish(report, code)
    render(report, as_json=request.json, dot=request.dot)
    return code
