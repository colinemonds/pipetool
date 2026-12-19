"""Run the pipetool review dashboard on the local loopback interface."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import sys
from threading import Lock
from urllib.parse import urlsplit
import webbrowser

from core.config import ConfigError, asset_id, confined, identifier
from core.paths import WorkspacePaths
from core.release import Releases
from core.review import open_in_default_app, review_copy
from core.store import ArtifactError, File

TOOL_ROOT = Path(__file__).resolve().parent
STATIC = {
    "": ("index.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "text/javascript; charset=utf-8"),
    "style.css": ("style.css", "text/css; charset=utf-8"),
}
IMAGES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp", ".avif": "image/avif",
}


class Dashboard:
    def __init__(self, config=None, *, repo_root=TOOL_ROOT.parent):
        self.command = [sys.executable, str(TOOL_ROOT / "pipeline.py"), "--json"]
        if config is not None:
            self.command.extend(["--config", str(config)])
        self.paths = WorkspacePaths(repo_root)
        self.releases = Releases(self.paths)
        self.operation = Lock()
        self.previews = {}

    def built_outputs(self, asset: str) -> dict[str, Path]:
        release = self.releases.metadata(asset)
        if release is None:
            return {}
        root = self.releases.snapshot_path(asset, release["revision"])
        return {
            filename: path for filename in release["targets"]
            if (path := confined(root, filename)).is_file()
        }

    def cli(self, *args):
        process = subprocess.run(
            [*self.command, *args], capture_output=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        try:
            return json.loads(process.stdout)
        except ValueError:
            raise OSError(process.stderr.strip() or f"pipetool exited with code {process.returncode}") from None

    def snapshot(self):
        with ThreadPoolExecutor(max_workers=3) as executor:
            review, plan, jobs = executor.map(self.cli, ("review", "plan", "jobs"))
        previews = {}
        candidates = []
        for candidate in review.get("candidates", ()):
            outputs = []
            for port, filename in candidate["descriptor"]["outputs"].items():
                mime = IMAGES.get(Path(filename).suffix.lower())
                digest = candidate["differences"][port]["new"]
                if mime:
                    previews[digest] = (Path(candidate["candidate_paths"][port]), mime)
                outputs.append({"port": port, "filename": filename, "preview": digest if mime else None})
            candidates.append({
                key: candidate.get(key) for key in
                ("asset", "step", "candidate", "kind", "created_at", "stale", "comparison_issue",
                 "checks", "current_checks", "selected", "input_changes")
            } | {"outputs": outputs})
        published = {}
        issues = review["issues"] + plan["issues"] + jobs["issues"]
        for publication in plan.get("publications", ()):
            asset = publication["asset"]
            try:
                for output in self.built_outputs(asset):
                    step, filename = output.split("/", 1)
                    published.setdefault((asset, step), []).append({
                        "action": "open-build", "output": output, "filename": filename,
                    })
            except (ArtifactError, ConfigError, OSError) as error:
                issues.append({"asset": asset, "message": str(error)})
        stages = plan["actions"]
        for stage in stages:
            files = stage.pop("output_files", {})
            stage["open_outputs"] = [
                {"action": "open-stage", "output": port, "filename": file["filename"]}
                for port, file in files.items()
            ] or published.get((stage["asset"], stage["step"]), [])
        self.previews = previews
        return {
            "candidates": candidates, "stages": stages, "jobs": jobs.get("jobs", []), "issues": issues,
        }

    def act(self, data):
        command = data.get("action")
        if command not in ("open", "open-build", "open-stage", "approve", "reject", "build", "regenerate"):
            raise ConfigError("Unknown dashboard action.")
        if not isinstance(data.get("asset"), str):
            raise ConfigError("Select an asset.")
        asset = asset_id(data["asset"])
        if command in ("open-build", "open-stage"):
            output = data.get("output")
            if not isinstance(output, str):
                raise ConfigError("Select a built output.")
            if command == "open-build":
                path = self.built_outputs(asset).get(output)
                if path is None:
                    raise ConfigError("The published output is unavailable.")
            else:
                step = identifier(data.get("step"))
                plan = self.cli("plan", asset)
                files = next((
                    entry.get("output_files", {}) for entry in plan["actions"]
                    if entry["asset"] == asset and entry["step"] == step
                ), {})
                if output not in files:
                    raise ConfigError("The current stage output is unavailable.")
                path = review_copy(self.paths.cache_root, {
                    port: (file["filename"], File(Path(file["path"]), file["sha256"], file["size"]))
                    for port, file in files.items()
                }, output)
            open_in_default_app(path)
            return {"status": "ok", "issues": [], "opened": str(path)}
        if command in ("build", "regenerate"):
            args = [command, asset]
            if command == "regenerate":
                args.extend(["--step", identifier(data.get("step"))])
            if data.get("offline") is True:
                args.append("--offline")
        else:
            step = identifier(data.get("step"))
            candidate = data.get("candidate")
            if not isinstance(candidate, str) or not candidate or candidate.startswith("-"):
                raise ConfigError("Select a candidate.")
            if command == "open":
                return self.cli(
                    "review", asset, "--step", step, "--candidate", candidate,
                    "--open", "--port", identifier(data.get("port")),
                )
            args = [command, asset, "--step", step, "--candidate", candidate]
            reason = data.get("reason")
            if isinstance(reason, str) and reason.strip():
                args.append(f"--reason={reason.strip()}")
        if not self.operation.acquire(blocking=False):
            raise ConfigError("A dashboard operation is already in progress.")
        try:
            return self.cli(*args)
        finally:
            self.operation.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # The URL contains a per-session access token.
        pass

    def send_data(self, code, body, mime):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, code=HTTPStatus.OK):
        self.send_data(code, json.dumps(data).encode("utf-8"), "application/json")

    def route(self):
        path = urlsplit(self.path).path
        if self.headers.get("Host") == self.server.host and path.startswith(self.server.prefix):
            return path[len(self.server.prefix):]
        return None

    def do_GET(self):
        route = self.route()
        try:
            if route in STATIC:
                filename, mime = STATIC[route]
                self.send_data(HTTPStatus.OK, (TOOL_ROOT / "review_ui" / filename).read_bytes(), mime)
            elif route == "state":
                self.json(self.server.dashboard.snapshot())
            elif route and route.startswith("image/"):
                item = self.server.dashboard.previews.get(route.removeprefix("image/"))
                if item:
                    path, mime = item
                    image = path.read_bytes()
                    if sha256(image).hexdigest() == route.removeprefix("image/"):
                        self.send_data(HTTPStatus.OK, image, mime)
                        return
                self.json({"error": "Image artifact is unavailable."}, HTTPStatus.NOT_FOUND)
            else:
                self.json({"error": "Page not found."}, HTTPStatus.NOT_FOUND)
        except OSError as error:
            self.json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self):
        if self.route() != "action" or self.headers.get("Origin") != f"http://{self.server.host}":
            self.json({"error": "Page not found."}, HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384 or self.headers.get_content_type() != "application/json":
                raise ConfigError("Expected a dashboard action.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ConfigError("Expected an action object.")
            self.json(self.server.dashboard.act(data))
        except (ValueError, TypeError) as error:
            self.json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
        except OSError as error:
            self.json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="provider settings file")
    parser.add_argument("--print-url", action="store_true", help="print the URL without opening the default browser")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.host = f"127.0.0.1:{server.server_port}"
        server.prefix = f"/{token_urlsafe(24)}/"
        server.dashboard = Dashboard(args.config)
        url = f"http://{server.host}{server.prefix}"
        print(f"Pipetool review: {url}", flush=True)
        if not args.print_url:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
