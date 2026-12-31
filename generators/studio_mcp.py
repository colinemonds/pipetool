"""Tripo Studio image-to-model, text-to-model and GLB export via MCP."""

import asyncio
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, ConfigDict, Field, model_validator

from generators.studio_transport import connect
from generators.tripo import ProviderFailed, ProviderUnavailable, SubmissionUncertain
from processors.formats import jpeg, png

UPLOAD = "tripo_create_image_upload_grant"
GENERATE = "tripo_image_to_model"
GENERATE_TEXT = "tripo_text_to_model"
GENERATE_MULTIVIEW = "tripo_multiview_to_model"
VIEWS = ("front", "left", "back", "right")
TASK = "tripo_get_model_task"
LOOKUP = "tripo_get_model_task_by_idempotency_key"
EXPORT = "tripo_export_model"
EXPORT_RECORD = "tripo_get_model_export"
MODEL_TOOLS = {TASK, LOOKUP, EXPORT, EXPORT_RECORD}
TOOLS = MODEL_TOOLS | {UPLOAD, GENERATE}
FAILED = {"fail", "failed", "error", "cancel", "cancelled", "canceled", "expire", "expired"}
SUCCEEDED = {"success", "succeeded", "completed"}
POLL_ATTEMPTS = 45


class StudioSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: str = Field(default="v3.1-20260211", min_length=1)
    texture: bool = False
    pbr: bool | None = None
    face_limit: int | None = Field(default=None, gt=0)
    prompt: str | None = Field(default=None, min_length=1, max_length=2000)
    delight: bool | None = None

    @model_validator(mode="after")
    def pbr_requires_texture(self):
        if self.pbr and not self.texture:
            raise ValueError("pbr requires texture=true")
        if self.delight and not self.texture:
            raise ValueError("delight requires texture=true")
        if self.prompt is not None and not self.prompt.strip():
            raise ValueError("prompt requires non-whitespace text")
        return self


class ToolError(ProviderUnavailable):
    """Studio returned a tool error. The raw payload may contain signed URLs."""


def identifier(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value) is not None


def task_status(data: dict) -> str:
    status = data.get("status", "")
    return status.lower() if isinstance(status, str) else ""


def envelope(data: dict, *keys: str) -> dict:
    for key in (*keys, "data", "result"):
        value = data.get(key)
        if isinstance(value, dict):
            return data | envelope(value, *keys)
    return data


class StudioTools:
    def __init__(self, session, schemas):
        self.session = session
        self.schemas = schemas

    @classmethod
    async def discover(cls, session):
        schemas = {}
        cursor = None
        seen = set()
        while True:
            page = await session.list_tools(cursor=cursor)
            schemas.update((tool.name, tool.inputSchema) for tool in page.tools)
            cursor = page.nextCursor
            if cursor is None:
                return cls(session, schemas)
            if cursor in seen:
                raise ProviderUnavailable("Tripo Studio repeated a tool catalogue page")
            seen.add(cursor)

    def args(self, tool, fields, optional=()):
        schema = self.schemas.get(tool)
        if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
            raise ProviderUnavailable(f"Tripo Studio did not advertise {tool}")
        properties = schema["properties"]
        values = {}
        for names, value in fields:
            name = next((name for name in names if name in properties), None)
            if name is None:
                raise ProviderUnavailable(f"{tool} does not advertise an input for {names[0]}")
            values[name] = value
        for name, value in optional:
            if name in properties:
                values[name] = value
        missing = set(schema.get("required", [])) - values.keys()
        if missing:
            raise ProviderUnavailable(f"{tool} requires additional inputs: {', '.join(sorted(missing))}")
        for key, value in values.items():
            allowed = properties[key].get("enum")
            if allowed is not None and value not in allowed:
                raise ProviderUnavailable(f"{tool} does not support the configured {key} value")
        return values

    async def call(self, tool, args):
        try:
            result = await self.session.call_tool(tool, args)
        except McpError as error:
            if error.error.code == -32602:
                raise ProviderFailed(f"Tripo Studio rejected the parameters for {tool}") from None
            raise ToolError(f"Tripo Studio returned MCP error {error.error.code} from {tool}") from None
        except (httpx.HTTPError, TimeoutError):
            raise ToolError(f"Tripo Studio could not complete {tool}") from None
        if result.isError:
            raise ToolError(f"Tripo Studio returned an error from {tool}")
        data = result.structuredContent
        if data is None:
            texts = [block.text for block in result.content if block.type == "text"]
            if len(texts) == 1:
                try:
                    data = json.loads(texts[0])
                except ValueError:
                    pass
        if not isinstance(data, dict):
            raise ToolError(f"Tripo Studio returned an unrecognized result from {tool}")
        return data

    async def read(self, tool, *fields):
        return await self.call(tool, self.args(tool, fields))


async def catalogue(auth: Path, *, login: bool = False, print_url: bool = False) -> dict:
    async with connect(auth, login=login, print_url=print_url) as session:
        tools = await StudioTools.discover(session)
        return {
            "tools": sorted(tools.schemas),
            "missing_tools": sorted(TOOLS - tools.schemas.keys()),
            "input_schemas": {
                name: tools.schemas[name]
                for name in sorted((TOOLS | {GENERATE_TEXT, GENERATE_MULTIVIEW}) & tools.schemas.keys())
            },
        }


def https_url(value) -> str:
    if isinstance(value, str):
        try:
            parts = urlsplit(value)
            if parts.scheme == "https" and parts.hostname and parts.username is None and parts.port in (None, 443):
                return value
        except ValueError:
            pass
    raise ProviderUnavailable("Tripo Studio did not provide a valid signed file URL")


async def upload(tools: StudioTools, reference: Path) -> str:
    size = reference.stat().st_size
    if not 0 < size < 20 * 1024 * 1024:
        raise ProviderFailed("Tripo Studio reference must be smaller than 20 MiB")
    content_type = "image/png" if png(reference) else "image/jpeg" if jpeg(reference) else None
    if content_type is None:
        raise ProviderFailed("Tripo Studio requires a PNG or JPEG reference")
    data = await tools.read(UPLOAD, (("content_type",), content_type), (("size_bytes",), size))
    grant = envelope(data, "upload_grant")
    key = grant.get("object_key", data.get("object_key"))
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise ProviderUnavailable("Tripo Studio did not provide the uploaded image key")
    url = https_url(grant.get("upload_url"))
    headers = grant.get("required_headers", {})
    if not isinstance(headers, dict) or any(
        not isinstance(value, str) or name.lower() in {"authorization", "cookie", "host"}
        for name, value in headers.items()
    ):
        raise ProviderUnavailable("Tripo Studio supplied unsupported upload headers")
    headers = httpx.Headers(headers)
    headers.setdefault("Content-Type", content_type)
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as http:
            response = await http.put(url, headers=headers, content=reference.read_bytes())
            response.raise_for_status()
    except (httpx.HTTPError, ValueError):
        raise ProviderUnavailable("Tripo Studio image upload failed") from None
    return key


async def download(url: str, destination: Path) -> None:
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=False, http2=True) as http:
            async with http.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                response.raise_for_status()
                size = 0
                expected = response.headers.get("Content-Length")
                with destination.open("wb") as file:
                    async for chunk in response.aiter_raw():
                        size += len(chunk)
                        if size > 200 * 1024 * 1024:
                            raise ProviderFailed("Tripo Studio GLB exceeds 200 MiB")
                        file.write(chunk)
                if expected is not None and int(expected) != size:
                    raise ProviderUnavailable("Tripo Studio GLB download was incomplete")
    except (httpx.HTTPError, ValueError):
        raise ProviderUnavailable("Tripo Studio GLB download failed; rerun to resume") from None


async def recover_task(tools, key, creation_tool, phase):
    try:
        result = await tools.read(LOOKUP, (("creation_tool",), creation_tool), (("idempotency_key",), key))
    except ProviderUnavailable as error:
        raise SubmissionUncertain(f"Studio {phase} lookup could not confirm the original request: {error}") from None
    if result.get("found") is False:
        raise SubmissionUncertain(f"Studio found no {phase} task for the original request; no retry was submitted")
    return envelope(result, "task", "model_task")


async def wait_for_task(tools, task_id):
    for attempt in range(POLL_ATTEMPTS):
        data = await tools.read(TASK, (("task_id",), task_id))
        task = envelope(data, "task", "model_task")
        if task.get("task_id", task.get("id", task_id)) != task_id:
            raise ProviderUnavailable("Studio returned a different task ID")
        status = task_status(task)
        if status in FAILED:
            raise ProviderFailed(f"Studio task ended with status {status}")
        if status in SUCCEEDED:
            return task
        if status == "wait_for_service":
            raise ProviderUnavailable("Studio is waiting for service; rerun to resume")
        if attempt + 1 < POLL_ATTEMPTS:
            await asyncio.sleep(min(2 + attempt, 10))
    raise ProviderUnavailable("Studio task still pending; rerun to resume")


async def model(tools, job, reference, settings, save):
    prompt = settings.get("prompt")
    multiview = isinstance(reference, dict)
    generation_tool = GENERATE_MULTIVIEW if multiview else GENERATE_TEXT if prompt else GENERATE
    task_id = job.get("remote_id")
    if task_id is None:
        key = job["request_id"]
        if job["state"] == "prepared":
            fields = [
                (("model_version", "model"), settings["model"]),
                (("idempotency_key",), key),
                (("texture",), settings["texture"]),
            ]
            if settings["texture"] and settings.get("pbr") is not None:
                fields.append((("pbr",), settings["pbr"]))
            if settings["texture"] and settings.get("delight") is not None:
                fields.append((("delight",), settings["delight"]))
            if settings.get("face_limit") is not None:
                fields.append((("face_limit",), settings["face_limit"]))
            if multiview:
                for view in VIEWS:
                    if view in reference:
                        fields.append(((view,), await upload(tools, reference[view])))
                fields.append((("family",), "hd"))
            elif prompt:
                fields.append((("prompt_text",), prompt))
            else:
                image = await upload(tools, reference)
                fields.append((("image_key", "object_key", "image_object_key"), image))
            args = tools.args(generation_tool, fields, () if multiview else (("family", "hd"),))
            save("submitting")
            try:
                task = envelope(await tools.call(generation_tool, args), "task", "model_task")
            except ProviderUnavailable as error:
                raise SubmissionUncertain(f"Studio generation result is unconfirmed: {error}; rerun to look it up") from None
        else:
            task = await recover_task(tools, key, generation_tool, "generation")
        task_id = task.get("task_id", task.get("id"))
        if not identifier(task_id):
            raise SubmissionUncertain("Studio generation did not return a task ID")
        save("submitted", remote_id=task_id)
    if job.get("studio_model_id"):
        return job["studio_model_id"]
    task = await wait_for_task(tools, task_id)
    models = task.get("model_ids")
    model_id = models[0] if isinstance(models, list) and len(models) == 1 else task.get("model_id")
    if not identifier(model_id):
        raise ProviderUnavailable("Studio task did not identify a single model")
    credits = task.get("credits_consumed")
    usage = {"tripo_studio_credits": credits} if type(credits) in (int, float) and 0 <= credits < float("inf") else {}
    save("submitted", studio_model_id=model_id, usage=usage)
    return model_id


async def export(tools, job, model_id, save):
    if job.get("studio_export_id"):
        return job["studio_export_id"]
    task_id = job.get("studio_export_task_id")
    if task_id is None:
        key = job.get("studio_export_key")
        if key is None:
            key = str(uuid5(NAMESPACE_URL, f"pipetool:tripo-studio:export:{job['request_id']}"))
            args = tools.args(EXPORT, [
                (("model_id", "source_model_id"), model_id),
                (("format",), "glb"),
                (("idempotency_key",), key),
            ])
            save("submitted", studio_export_key=key)
            try:
                task = envelope(await tools.call(EXPORT, args), "task", "model_task", "export")
            except ProviderUnavailable as error:
                raise SubmissionUncertain(f"Studio export result is unconfirmed: {error}; rerun to look it up") from None
        else:
            task = await recover_task(tools, key, EXPORT, "export")
        export_id = task.get("export_id")
        if identifier(export_id):
            save("submitted", studio_export_id=export_id)
            return export_id
        task_id = task.get("task_id", task.get("id"))
        if not identifier(task_id):
            raise SubmissionUncertain("Studio export did not return a task or export ID")
        save("submitted", studio_export_task_id=task_id)
    task = await wait_for_task(tools, task_id)
    export_id = task.get("export_id")
    if not identifier(export_id):
        raise ProviderUnavailable("Studio export task did not identify a GLB export")
    save("submitted", studio_export_id=export_id)
    return export_id


async def run(auth, job, reference, output, settings, save):
    async with connect(auth) as session:
        tools = await StudioTools.discover(session)
        if isinstance(reference, dict):
            required = MODEL_TOOLS | {UPLOAD, GENERATE_MULTIVIEW}
        else:
            required = MODEL_TOOLS | {GENERATE_TEXT} if settings.get("prompt") else TOOLS
        missing = required - tools.schemas.keys()
        if missing:
            raise ProviderUnavailable("Tripo Studio is missing required tools: " + ", ".join(sorted(missing)))
        model_id = await model(tools, job, reference, settings, save)
        export_id = await export(tools, job, model_id, save)
        for attempt in range(POLL_ATTEMPTS):
            data = await tools.read(EXPORT_RECORD, (("export_id", "id"), export_id))
            record = envelope(data, "export", "model_export")
            status = task_status(record)
            if status in FAILED:
                raise ProviderFailed(f"Studio GLB export ended with status {status}")
            if record.get("download_url"):
                await download(https_url(record["download_url"]), output)
                return job.get("usage", {})
            if status in SUCCEEDED or not status:
                raise ProviderUnavailable("Studio GLB export has no download URL")
            if attempt + 1 < POLL_ATTEMPTS:
                await asyncio.sleep(min(2 + attempt, 10))
        raise ProviderUnavailable("Studio GLB export is still pending; rerun to resume")
