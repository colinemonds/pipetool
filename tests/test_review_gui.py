from base64 import b64decode
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from review_gui import Dashboard, Handler, TOOL_ROOT


def test_dashboard_review_build_and_image_round_trip(tmp_path, monkeypatch):
    recipe = tmp_path / "pipeline/recipes/fixture.yaml"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(
        "version: 1\ntype: fixture\ntargets: [image, copy]\nsteps:\n"
        "  image:\n    uses: fixture.copy\n    approval: manual\n"
        "    inputs: {main: {file: assets/example/source.png}}\n    outputs: {main: test.png}\n"
        "  copy:\n    uses: fixture.copy\n"
        "    inputs: {main: {step: image, output: main}}\n    outputs: {main: copy.png}\n",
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
    dashboard = Dashboard(repo_root=tmp_path)
    dashboard.command = [sys.executable, str(shim), "--json"]
    opened = []
    monkeypatch.setattr("review_gui.open_in_default_app", opened.append)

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
            initial = json.loads(get("state"))
            assert initial["stages"][0]["action"] == "build"
            assert all(not stage["open_outputs"] for stage in initial["stages"])
            with pytest.raises(HTTPError) as error:
                act("open-stage", step="image", output="main")
            assert error.value.code == 400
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
            approved = json.loads(get("state"))["stages"][0]
            assert approved["open_outputs"] == [{"action": "open-stage", "output": "main", "filename": "test.png"}]
            assert "output_files" not in approved
            result = act("open-stage", step="image", output="main")
            stage_copy = Path(result["opened"])
            assert stage_copy.name == "test.png"
            assert stage_copy.read_bytes() == image
            assert opened == [stage_copy]
            with pytest.raises(HTTPError) as error:
                act("open-stage", step="image", output="../asset.yaml")
            assert error.value.code == 400

            build = act("build")
            assert build["status"] == "ok"
            release = Path(build["publications"][0]["path"])
            assert act("regenerate", step="image")["candidates"][0]["candidate"] != pending["candidate"]
            assert json.loads(get("state"))["stages"][0]["open_outputs"] == approved["open_outputs"]

            recipe.write_text(recipe.read_text(encoding="utf-8").replace("copy.png", "new.png"), encoding="utf-8")
            copy = json.loads(get("state"))["stages"][1]
            assert copy["open_outputs"] == [
                {"action": "open-build", "output": "copy/copy.png", "filename": "copy.png"},
            ]
            result = act("open-build", step="copy", output="copy/copy.png")
            assert result["status"] == "ok"
            assert result["opened"] == str(release / "copy/copy.png")
            assert opened == [stage_copy, release / "copy/copy.png"]

            (release / "copy/copy.png").unlink()
            for unavailable in ("snapshot.json", "../asset.yaml", "copy/copy.png"):
                with pytest.raises(HTTPError) as error:
                    act("open-build", output=unavailable)
                assert error.value.code == 400
            assert opened == [stage_copy, release / "copy/copy.png"]
            assert json.loads(get("state"))["stages"][1]["open_outputs"] == []
        finally:
            server.shutdown()
            task.result()
