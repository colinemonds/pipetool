import io
import json
from pathlib import Path
import struct
import subprocess
import sys
from urllib.error import URLError
import zlib

import portalocker
import pytest

from core.cli import main, workspace_lock
from core.config import Key
from core.jobs import Jobs
from core.paths import WorkspacePaths
from core.store import Store
from generators import codex, tripo


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\0\0\0\0")) + chunk(b"IEND", b"")
    )


def glb():
    data = b'{"asset":{"version":"2.0"},"meshes":[{"primitives":[{"attributes":{"POSITION":0}}]}]}'
    data += b" " * (-len(data) % 4)
    return struct.pack("<4sIII4s", b"glTF", 2, 32 + len(data), len(data), b"JSON") + data + (
        struct.pack("<I4s", 4, b"BIN\0") + b"\0" * 4
    )


def define(root, processor, *, infile=None, output="output.glb", settings="", check="mesh_readable"):
    asset = root / "pipeline/assets/one"
    asset.mkdir(parents=True)
    (asset / "asset.yaml").write_text("version: 1\nid: one\ntype: sample\n", encoding="utf-8")
    binding = ""
    if infile is not None:
        (asset / "source").write_bytes(infile)
        binding = "    inputs: {main: {file: source}}\n"
    recipes = root / "pipeline/recipes"
    recipes.mkdir()
    (recipes / "sample.yaml").write_text(
        f"version: 1\ntype: sample\ntargets: [model]\nsteps:\n"
        f"  model:\n    uses: {processor}\n    outputs: {{main: {output}}}\n"
        f"    checks: [{check}]\n{binding}{settings}", encoding="utf-8",
    )
    return asset


@pytest.fixture
def cli(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    def invoke(*args, expected=0):
        status = main(tmp_path, [*args, "--json"])
        report = json.loads(capsys.readouterr().out)
        assert status == expected, report
        return report
    return invoke


class FakeTripo:
    def __init__(self):
        self.routes = []
        self.submit_error = False
        self.download_error = False
        self.before_poll = None

    def open(self, request, timeout):
        path = request.full_url.removeprefix(tripo.Tripo.base)
        self.routes.append(path)
        if path.startswith("https://cdn.tripo3d.ai/"):
            assert request.get_header("Authorization") is None
            if self.download_error:
                raise URLError("redacted=download-secret")
            return io.BytesIO(glb())
        assert request.get_header("Authorization") == "Bearer private-key"
        if path == "/files":
            assert request.get_header("Content-type").startswith("multipart/form-data; boundary=")
            assert png() in request.data
            data = {"file_token": "private-file-token"}
        elif path == "/generation/image-to-model":
            assert json.loads(request.data)["input"] == "private-file-token"
            if self.submit_error:
                raise URLError("redacted=submit-secret")
            data = {"task_id": "task-123"}
        else:
            assert path == "/tasks/task-123"
            if self.before_poll:
                self.before_poll()
            data = {
                "task_id": "task-123", "status": "success", "credits_consumed": 10,
                "cost_amount": "0.10", "currency": "USD",
                "output": {"model_url": "https://cdn.tripo3d.ai/model.glb?signature=secret"},
            }
        return io.BytesIO(json.dumps({"code": 0, "data": data}).encode())


@pytest.fixture
def tripo_api(tmp_path, monkeypatch):
    fake = FakeTripo()
    (tmp_path / ".pipetool.config").write_text("API_SECRETS_FILE=providers.fixture\n", encoding="utf-8")
    (tmp_path / "providers.fixture").write_text("TRIPO_API_KEY=private-key\n", encoding="utf-8")
    monkeypatch.setenv("TRIPO_API_KEY", "ignored-environment-key")
    monkeypatch.setattr(tripo, "build_opener", lambda handler: fake)
    return fake


def test_tripo_download_recovery_and_offline_reuse(tmp_path, cli, tripo_api):
    asset = define(tmp_path, "tripo", infile=png())
    cli("plan")
    cli("build", "--offline", expected=3)
    assert tripo_api.routes == []

    def competing_checkout_call():
        paths = WorkspacePaths(tmp_path)
        with workspace_lock(paths):
            with pytest.raises(portalocker.exceptions.LockException):
                with Jobs(Store(paths)).guard(Key("one", "model")):
                    pytest.fail("another invocation acquired the same provider job")

    tripo_api.before_poll = competing_checkout_call
    tripo_api.download_error = True
    failed = cli("build", expected=3)
    assert "private" not in json.dumps(failed)
    assert cli("jobs")["jobs"][0]["state"] == "submitted"
    tripo_api.download_error = False
    cli("build", "--offline", expected=3)
    assert tripo_api.routes.count("/tasks/task-123") == 1
    cli("build", expected=3)
    assert tripo_api.routes.count("/generation/image-to-model") == 1
    candidate = cli("review")["candidates"][0]
    assert candidate["provider"] == "tripo"
    assert candidate["task_id"] == "task-123"
    assert candidate["usage"] == {"tripo_credits": 10, "USD": "0.10"}
    assert cli("jobs")["jobs"][0]["request_id"] == candidate["candidate"]
    assert cli("jobs")["jobs"][0]["state"] == "recorded"
    cli("approve", "one", "--step", "model", "--candidate", candidate["candidate"])
    routes = tripo_api.routes.copy()
    release = cli("build", "--offline")["publications"][0]
    assert Path(release["path"], "model/output.glb").read_bytes() == glb()
    assert (asset / "model/generated/output.glb").read_bytes() == glb()
    assert tripo_api.routes == routes


def test_lost_submission_requires_reconciliation(tmp_path, cli, tripo_api):
    define(tmp_path, "tripo", infile=png())
    tripo_api.submit_error = True
    cli("build", expected=3)
    job = cli("jobs")["jobs"][0]
    assert job["state"] == "uncertain"
    tripo_api.submit_error = False
    cli("build", expected=3)
    assert tripo_api.routes.count("/generation/image-to-model") == 1
    cli("reconcile", "one", "--step", "model", "--job", job["request_id"], "--task", "task-123")
    cli("build", expected=3)
    assert cli("review")["candidates"][0]["candidate"] == job["request_id"]
    assert tripo_api.routes.count("/generation/image-to-model") == 1


def test_explicit_config_resolves_credentials_relative_to_its_directory(tmp_path, cli, tripo_api, monkeypatch):
    define(tmp_path, "tripo", infile=png())
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    (caller / ".pipetool.config").write_text("API_SECRETS_FILE=unused\n", encoding="utf-8")
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "settings.conf").write_text('API_SECRETS_FILE="../providers.fixture"\n', encoding="utf-8")
    config = "../profile/settings.conf"
    cli("--config", config, "plan")
    assert not tripo_api.routes
    cli("build", "--config", config, expected=3)
    assert cli("review")["candidates"][0]["provider"] == "tripo"


def test_inspection_and_offline_do_not_open_credentials(tmp_path, cli, monkeypatch):
    define(tmp_path, "tripo", infile=png())
    (tmp_path / ".pipetool.config").write_text("API_SECRETS_FILE=missing.fixture\n", encoding="utf-8")
    monkeypatch.setenv("TRIPO_API_KEY", "ignored-environment-key")
    cli("plan")
    cli("build", "--offline", expected=3)
    unavailable = cli("build", expected=2)
    assert "missing.fixture: settings file does not exist" in unavailable["issues"][0]["message"]


def test_config_diagnostics_do_not_echo_file_values(tmp_path, cli):
    config = tmp_path / ".pipetool.config"
    config.write_text("CODEX_HOME=placeholder\nsecret-without-an-assignment\n", encoding="utf-8")
    report = cli("status", expected=2)
    assert ":2: expected KEY=VALUE" in report["issues"][0]["message"]
    assert "secret-without-an-assignment" not in json.dumps(report)
    cli("status", "--config", "missing.config", expected=2)


def test_changed_source_during_provider_wait_retains_result_without_approval(tmp_path, cli, tripo_api):
    asset = define(tmp_path, "tripo", infile=png())

    def change_source():
        definition = asset / "asset.yaml"
        definition.write_text(definition.read_text() + "model: {model_seed: 42}\n", encoding="utf-8")

    tripo_api.before_poll = change_source
    report = cli("build", expected=3)
    assert "changed during the provider job" in report["issues"][0]["message"]
    assert not (asset / "asset.lock.json").exists()
    assert cli("jobs")["jobs"][0]["state"] == "recorded"


def test_downloaded_job_can_finish_recording_offline(tmp_path, cli, tripo_api, monkeypatch):
    define(tmp_path, "tripo", infile=png())
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise OSError("interrupted before writing manifest")

        patch.setattr(Store, "record", interrupted)
        cli("build", expected=4)
    job = cli("jobs")["jobs"][0]
    assert job["state"] == "downloaded"
    routes = tripo_api.routes.copy()
    cli("build", "--offline", expected=3)
    assert cli("review")["candidates"][0]["candidate"] == job["request_id"]
    assert tripo_api.routes == routes


@pytest.mark.parametrize("processor, suffix, raw, interrupted", [
    ("imagegen", "png", None, False), ("astra", "glb", glb(), False),
    ("astra", "glb", glb(), True),
])
def test_codex_adapter_uses_explicit_home_and_tracks_session(
    tmp_path, cli, monkeypatch, processor, suffix, raw, interrupted,
):
    settings = ("    settings: {prompt: Example concept}\n" if processor == "imagegen"
                else "    settings: {instructions: Edit the staged asset}\n")
    define(tmp_path, processor, infile=raw, output=f"output.{suffix}", settings=settings,
           check="image" if suffix == "png" else "mesh_readable")

    home = tmp_path / "codex-profile"
    home.mkdir()
    (tmp_path / ".pipetool.config").write_text(
        f'CODEX_HOME="codex-profile"\nCODEX_EXECUTABLE="{sys.executable}"\n'
        "API_SECRETS_FILE=unused.fixture\n", encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "wrong-home"))
    monkeypatch.setenv("TRIPO_API_KEY", "tripo-secret")
    monkeypatch.setenv("CODEX_API_KEY", "different-account")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "different-account")
    spawn = subprocess.Popen
    calls = []

    def fake(args, **kwargs):
        calls.append(args)
        assert kwargs["env"]["CODEX_HOME"] == str(home)
        assert not {"TRIPO_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"} & kwargs["env"].keys()
        assert "workspace-write" in args
        response = args[args.index("--output-last-message") + 1]
        directory = kwargs["cwd"]
        target = directory / "outputs" / f"output.{suffix}"
        source = directory / "inputs/main.glb"
        if processor == "astra":
            assert source.is_file()
        code = (
            "from pathlib import Path; import json;"
            "print(json.dumps({'type':'thread.started','thread_id':'session-1'}),flush=True);"
            f"Path({str(target)!r}).write_bytes({(png() if suffix == 'png' else glb())!r});"
            f"Path({response!r}).write_text(json.dumps({{'output':'outputs/output.{suffix}'}}));"
            "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':7}}),flush=True)"
        )
        if interrupted:
            code = (
                "import json; print(json.dumps({'type':'thread.started','thread_id':'session-1'}),flush=True);"
                "raise SystemExit(1)"
            )
        return spawn([sys.executable, "-c", code], **kwargs)

    monkeypatch.setattr(codex.subprocess, "Popen", fake)
    cli("build", "--offline", expected=3)
    assert not calls
    cli("build", expected=3)
    if interrupted:
        cli("build", expected=3)
        job = cli("jobs")["jobs"][0]
        assert job["state"] == "uncertain" and job["remote_id"] == "session-1"
        recovered = tmp_path / "recovered.glb"
        recovered.write_bytes(glb())
        cli("reconcile", "one", "--step", "model", "--job", job["request_id"], "--output", str(recovered))
        cli("build", "--offline", expected=3)
    record = cli("review")["candidates"][0]
    assert record["provider"] == "codex" and record["task_id"] == "session-1"
    assert record["usage"] == (None if interrupted else {"input_tokens": 7})
    cli("approve", "one", "--step", "model", "--candidate", record["candidate"])
    cli("build", "--offline")
    assert len(calls) == 1
