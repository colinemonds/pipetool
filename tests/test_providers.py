import asyncio
from contextlib import asynccontextmanager
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
import zlib

import httpx
import portalocker
import pytest

from core.cli import main, workspace_lock
from core.config import Key
from core.jobs import Jobs
from core.paths import WorkspacePaths
from core.store import Store
from generators import codex, studio_mcp, studio_transport, tripo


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

class FakeStudio:
    def __init__(self):
        self.calls = []
        self.transfers = []
        self.connections = []
        self.lookups = {}
        self.interrupt = set()
        self.hide_lookup = False

    async def list_tools(self, cursor=None):
        schemas = {
            studio_mcp.UPLOAD: ("content_type", "size_bytes"),
            studio_mcp.GENERATE: ("model_version", "idempotency_key", "family", "texture"),
            studio_mcp.TASK: ("task_id",),
            studio_mcp.LOOKUP: ("creation_tool", "idempotency_key"),
            studio_mcp.EXPORT: ("source_model_id", "format", "idempotency_key"),
            studio_mcp.EXPORT_RECORD: ("export_id",),
        }
        return SimpleNamespace(
            nextCursor=None,
            tools=[
                SimpleNamespace(name=name, inputSchema={
                    "type": "object", "properties": {field: {} for field in fields} | (
                        {"image_key": {}, "pbr": {}} if name == studio_mcp.GENERATE else {}
                    ),
                    "required": list(fields),
                })
                for name, fields in schemas.items()
            ],
        )

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        data = {}
        if name == studio_mcp.UPLOAD:
            assert args == {"content_type": "image/png", "size_bytes": len(png())}
            data = {"upload_grant": {
                "upload_url": "https://uploads.example.net/image?token=private",
                "object_key": "temporary-object-key",
                "required_headers": {"Content-Type": "image/png"},
            }}
        elif name == studio_mcp.GENERATE:
            assert args["image_key"] == "temporary-object-key"
            assert args["family"] == "hd"
            assert args["model_version"] == "v3.1-20260211"
            assert args["texture"] is False
            assert "pbr" not in args
            data = {"task": {"task_id": "studio-model-task"}}
            self.lookups[args["idempotency_key"]] = (name, data)
        elif name == studio_mcp.TASK:
            if args["task_id"] == "studio-model-task":
                data = {"task": {
                    "task_id": "studio-model-task", "status": "success",
                    "model_ids": ["chest-model"], "credits_consumed": 15,
                }}
            else:
                assert args["task_id"] == "studio-export-task"
                data = {"task": {"task_id": "studio-export-task", "status": "success", "export_id": "chest-export"}}
        elif name == studio_mcp.LOOKUP:
            created_by, result = self.lookups[args["idempotency_key"]]
            assert args["creation_tool"] == created_by
            data = {"found": False} if self.hide_lookup else {"found": True, **result}
        elif name == studio_mcp.EXPORT:
            assert args["source_model_id"] == "chest-model" and args["format"] == "glb"
            data = {"task": {"task_id": "studio-export-task"}}
            self.lookups[args["idempotency_key"]] = (name, data)
        elif name == studio_mcp.EXPORT_RECORD:
            assert args["export_id"] == "chest-export"
            data = {"export": {
                "status": "success", "download_url": "https://downloads.example.net/glb?token=private",
            }}
        else:
            pytest.fail(f"unexpected Studio tool {name}")
        if name in self.interrupt:
            self.interrupt.remove(name)
            raise httpx.ReadTimeout("response contained a private URL")
        return SimpleNamespace(isError=False, structuredContent=data, content=[])

    def transfer(self, request):
        self.transfers.append((request.method, request.url.host))
        assert "Authorization" not in request.headers
        assert request.url.params["token"] == "private"
        if request.method == "PUT":
            assert request.content == png()
            return httpx.Response(200)
        return httpx.Response(200, stream=httpx.ByteStream(glb()))


@pytest.fixture
def studio(monkeypatch, tmp_path):
    fake = FakeStudio()
    client = httpx.AsyncClient

    @asynccontextmanager
    async def connection(path, *, login=False, print_url=False):
        assert path == tmp_path / "pipetool/.cache/auth/tripo-studio"
        fake.connections.append((login, print_url))
        yield fake

    def transfers(**kwargs):
        return client(transport=httpx.MockTransport(fake.transfer), **kwargs)

    monkeypatch.setattr(studio_mcp, "connect", connection)
    monkeypatch.setattr(studio_mcp.httpx, "AsyncClient", transfers)
    return fake


def test_studio_discovers_tools_and_builds_without_rest_credentials(tmp_path, cli, studio):
    define(tmp_path, "tripo.studio", infile=png(), settings="    settings: {texture: false, pbr: false}\n")
    (tmp_path / ".pipetool.config").write_text("API_SECRETS_FILE=missing.fixture\n", encoding="utf-8")
    assert cli("studio", "login", "--print-url")["studio"]["missing_tools"] == []
    assert studio.connections[-1] == (True, True)
    assert studio_mcp.GENERATE in cli("studio", "tools")["studio"]["tools"]
    assert studio.connections[-1] == (False, False)
    plan = cli("plan")
    assert plan["actions"][0]["provider"] == "tripo_studio"
    cli("build", "--offline", expected=3)
    assert studio.calls == []
    cli("build", expected=3)
    candidate = cli("review")["candidates"][0]
    assert candidate["provider"] == "tripo_studio"
    assert candidate["task_id"] == "studio-model-task"
    assert candidate["usage"] == {"tripo_studio_credits": 15}
    job = cli("jobs")["jobs"][0]
    assert job["studio_export_id"] == "chest-export"
    assert "private" not in json.dumps(job)
    assert studio.transfers == [("PUT", "uploads.example.net"), ("GET", "downloads.example.net")]
    assert studio.lookups.keys() == {job["request_id"], job["studio_export_key"]}
    cli("approve", "one", "--step", "model", "--candidate", candidate["candidate"])
    calls = studio.calls.copy()
    release = cli("build", "--offline")["publications"][0]
    assert Path(release["path"], "model/output.glb").read_bytes() == glb()
    assert studio.calls == calls


@pytest.mark.parametrize("operation", [studio_mcp.GENERATE, studio_mcp.EXPORT])
def test_studio_recovers_both_writes_without_resubmitting(tmp_path, cli, studio, operation):
    define(tmp_path, "tripo.studio", infile=png())
    studio.interrupt.add(operation)
    cli("build", expected=3)
    assert cli("jobs")["jobs"][0]["state"] == "uncertain"
    studio.hide_lookup = True
    report = cli("build", expected=3)
    assert "found no" in report["issues"][0]["message"]
    assert [name for name, _ in studio.calls].count(operation) == 1
    assert cli("jobs")["jobs"][0]["state"] == "uncertain"
    studio.hide_lookup = False
    cli("build", expected=3)
    assert [name for name, _ in studio.calls].count(operation) == 1
    assert [name for name, _ in studio.calls].count(studio_mcp.GENERATE) == 1
    assert cli("jobs")["jobs"][0]["state"] == "recorded"


def test_studio_requires_explicit_login_for_online_build(tmp_path, cli):
    define(tmp_path, "tripo.studio", infile=png())
    report = cli("build", expected=3)
    assert "studio login" in report["issues"][0]["message"]
    assert cli("jobs")["jobs"][0]["state"] == "prepared"


def test_studio_supersedes_an_unsubmitted_rest_request(tmp_path, cli, studio):
    define(tmp_path, "tripo", infile=png())
    cli("build", expected=3)
    original = cli("jobs")["jobs"][0]
    assert original["state"] == "prepared"
    recipe = tmp_path / "pipeline/recipes/sample.yaml"
    recipe.write_text(recipe.read_text().replace("uses: tripo", "uses: tripo.studio"), encoding="utf-8")
    assert cli("plan")["actions"][0]["action"] == "build"
    assert cli("jobs")["jobs"][0]["state"] == "prepared"
    cli("build", expected=3)
    jobs = {entry["provider"]: entry["state"] for entry in cli("jobs")["jobs"]}
    assert jobs == {"tripo": "abandoned", "tripo_studio": "recorded"}


def test_studio_oauth_discovers_registers_and_reuses_login(tmp_path, monkeypatch):
    endpoint = studio_transport.ENDPOINT
    issuer = "https://oauth.tripo3d.ai"
    resource_metadata = "https://msapi.tripo3d.ai/.well-known/oauth-protected-resource/mcp"
    opened = {}
    exchanges = []
    client = httpx.AsyncClient

    def handle(request):
        url = str(request.url)
        if url == endpoint:
            if request.headers.get("Authorization") == "Bearer mock-studio-access":
                return httpx.Response(200, json={})
            challenge = f'Bearer resource_metadata="{resource_metadata}"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        if url == resource_metadata:
            return httpx.Response(200, json={"resource": endpoint, "authorization_servers": [issuer]})
        if url == f"{issuer}/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={
                "issuer": issuer, "authorization_endpoint": f"{issuer}/oauth2/authorize",
                "token_endpoint": f"{issuer}/oauth2/token", "registration_endpoint": f"{issuer}/oauth2/register",
                "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
            })
        if url == f"{issuer}/oauth2/register":
            registration = json.loads(request.content)
            assert registration["token_endpoint_auth_method"] == "none"
            return httpx.Response(201, json=registration | {"client_id": "mock-pipetool"})
        if url == f"{issuer}/oauth2/token":
            exchanges.append(parse_qs(request.content.decode()))
            assert exchanges[-1]["resource"] == [endpoint]
            assert exchanges[-1]["code_verifier"]
            return httpx.Response(200, json={"access_token": "mock-studio-access", "token_type": "Bearer"})
        pytest.fail(f"unexpected OAuth request {request.method} {request.url.host}")

    async def open_browser(self, url):
        query = parse_qs(urlsplit(url).query)
        assert query["code_challenge_method"] == ["S256"]
        assert query["resource"] == [endpoint]
        opened["state"] = query["state"][0]

    async def callback(self):
        return "mock-auth-code", opened["state"]

    @asynccontextmanager
    async def transport(url, *, http_client):
        response = await http_client.post(url, json={}, headers={"MCP-Protocol-Version": "2025-11-25"})
        response.raise_for_status()
        yield None, None, None

    class Session:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def initialize(self):
            pass

    monkeypatch.setattr(studio_transport.httpx, "AsyncClient",
                        lambda **opts: client(transport=httpx.MockTransport(handle), **opts))
    monkeypatch.setattr(studio_transport, "streamable_http_client", transport)
    monkeypatch.setattr(studio_transport, "ClientSession", Session)
    monkeypatch.setattr(studio_transport.OAuthCallback, "open", open_browser)
    monkeypatch.setattr(studio_transport.OAuthCallback, "receive", callback)

    async def connect_twice():
        async with studio_transport.connect(tmp_path, login=True):
            pass
        async with studio_transport.connect(tmp_path):
            pass

    asyncio.run(connect_twice())
    assert len(exchanges) == 1
    assert exchanges[0]["code"] == ["mock-auth-code"]


@pytest.mark.parametrize("print_url", [False, True])
def test_studio_oauth_callback_supports_manual_browser(print_url, monkeypatch, capsys):
    url = "https://oauth.tripo3d.ai/oauth2/authorize?state=mock-state"
    callback = studio_transport.OAuthCallback(print_url=print_url)
    opened = []

    class Server:
        def __init__(self, address, handler):
            assert address == ("127.0.0.1", studio_transport.CALLBACK_PORT)
            self.closed = False

        def handle_request(self):
            callback.result = ("mock-code", "mock-state")

        def server_close(self):
            self.closed = True

    def open_browser(url):
        opened.append(url)
        return True

    monkeypatch.setattr(studio_transport, "HTTPServer", Server)
    monkeypatch.setattr(studio_transport.webbrowser, "open", open_browser)

    async def authorize():
        try:
            await callback.open(url)
            assert await callback.receive() == ("mock-code", "mock-state")
        finally:
            callback.close()

    asyncio.run(authorize())
    output = capsys.readouterr()
    assert callback.server.closed
    assert not output.out
    assert (url in output.err) == print_url
    assert opened == ([] if print_url else [url])
