from base64 import b64decode
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from review_gui import Dashboard, Handler, TOOL_ROOT


def test_dashboard_review_build_and_image_round_trip(tmp_path, monkeypatch):
    recipe = tmp_path / "pipeline/recipes/fixture.yaml"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(
        "version: 1\ntype: fixture\ntargets: [image]\nsteps:\n"
        "  image:\n    uses: fixture.copy\n    approval: manual\n"
        "    inputs: {main: {file: assets/example/source.png}}\n    outputs: {main: test.png}\n",
        encoding="utf-8",
    )
    asset = tmp_path / "pipeline/assets/example/asset.yaml"
    asset.parent.mkdir(parents=True)
    asset.write_text("version: 1\nid: example\ntype: fixture\n", encoding="utf-8")
    image = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0voAAAAASUVORK5CYII=")
    asset.with_name("source.png").write_bytes(image)
    # Use the real CLI and preview transport against a separate workspace.
    shim = tmp_path / "pipeline_cli.py"
    shim.write_text(
        "from pathlib import Path\n"
        "from core.cli import main\n"
        "raise SystemExit(main(Path(__file__).parent))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(TOOL_ROOT))
    monkeypatch.chdir(tmp_path)
    dashboard = Dashboard()
    dashboard.command = [sys.executable, str(shim), "--json"]

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, ThreadPoolExecutor(1) as pool:
        server.host = f"127.0.0.1:{server.server_port}"
        server.prefix = "/test/"
        server.dashboard = dashboard
        origin = f"http://{server.host}"
        base = origin + server.prefix
        task = pool.submit(server.serve_forever)
        try:
            def get(path):
                with urlopen(base + path, timeout=15) as response:
                    return response.read()

            def act(action, sent_from=origin, **fields):
                request = Request(
                    base + "action", json.dumps({
                        "action": action, "asset": "example", "offline": True, **fields,
                    }).encode(), {"Origin": sent_from, "Content-Type": "application/json"},
                )
                with urlopen(request, timeout=15) as response:
                    return json.load(response)

            assert b"Pipetool Review" in get("")
            assert json.loads(get("state"))["stages"][0]["action"] == "build"
            try:
                act("build", sent_from="https://example.test")
            except HTTPError as error:
                assert error.code == 404
            else:
                raise AssertionError("Cross-origin action was accepted")

            assert act("build")["status"] == "blocked"
            pending = json.loads(get("state"))["candidates"][0]
            assert pending["step"] == "image"
            output = pending["outputs"][0]
            assert output["filename"] == "test.png"
            assert get("image/" + output["preview"]) == image

            assert act("approve", step="image", candidate=pending["candidate"])["status"] == "ok"
            assert act("build")["status"] == "ok"
            assert act("regenerate", step="image")["candidates"][0]["candidate"] != pending["candidate"]
        finally:
            server.shutdown()
            task.result()
