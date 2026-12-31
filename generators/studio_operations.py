"""Explicit recipe operations on the shared Studio MCP connection."""

import asyncio
import json
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import BaseModel, ConfigDict, Field

from generators import studio_mcp as studio
from generators.tripo import ProviderFailed, ProviderUnavailable, SubmissionUncertain
from processors.formats import glb

SMART_MESH = "tripo.studio.smart_mesh"
LOW_POLY = "tripo.studio.low_poly"
RIG = "tripo.studio.rig"
MOTION = "tripo.studio.text_to_motion"
RETARGET = "tripo.studio.retarget"
UV = "tripo.studio.uv_unwrap"
SEGMENT = "tripo.studio.segment"
TEXTURE = "tripo.studio.texture"
MODEL_GRANT = "tripo_create_model_upload_grant"
IMPORT = "tripo_import_model"
GET_MOTION = "tripo_get_motion_asset"

CREATION_TOOLS = {
    SMART_MESH: studio.GENERATE,
    LOW_POLY: "tripo_smart_low_poly_model",
    RIG: "tripo_rig_model",
    MOTION: "tripo_text_to_motion",
    RETARGET: "tripo_retarget_model",
    UV: "tripo_uv_unwrap",
    SEGMENT: "tripo_segment_model",
    TEXTURE: "tripo_texture_model",
}


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SmartMeshSettings(studio.StudioSettings):
    model: str = Field(default="Nexus-v1.0-20260214", min_length=1)
    face_limit: int = Field(default=5000, ge=500, le=50000)
    quad: bool = False


class LowPolySettings(Settings):
    model_version: Literal["P-v3.0-20260909", "P-v4.0-20261209"] = "P-v3.0-20260909"
    face_limit: int = Field(default=10000, ge=500, le=25000)
    quad: bool = False
    do_bake: bool = False


class RigSettings(Settings):
    topology: Literal["biped", "quadruped", "hexapod", "octopod", "avian",
                      "serpentine", "aquatic", "others"] = "biped"
    spec: Literal["tripo", "mixamo", "actorcore", "unity", "unreal", "vrm"] = "mixamo"


class MotionSegment(Settings):
    prompt: str = Field(min_length=1, max_length=1000)
    duration_seconds: float = Field(ge=1, le=10, allow_inf_nan=False)


class MotionSettings(Settings):
    segments: list[MotionSegment] = Field(min_length=1, max_length=5)


class RetargetSettings(Settings):
    preset: str | None = Field(default=None, pattern=r"^preset:[a-zA-Z0-9_:-]+$", max_length=128)


class SegmentSettings(Settings):
    segmentation_granularity: Literal["simple", "balanced", "detailed"] = "balanced"


class TextureSettings(Settings):
    prompt: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    texture_quality: Literal["standard", "detailed", "extreme"] = "standard"
    delight: bool = False


SCHEMAS = {
    SMART_MESH: SmartMeshSettings, LOW_POLY: LowPolySettings, RIG: RigSettings,
    MOTION: MotionSettings, RETARGET: RetargetSettings, UV: Settings,
    SEGMENT: SegmentSettings, TEXTURE: TextureSettings,
}
PHASES = {
    "import": ("studio_import_key", "studio_import_task_id"),
    "operation": ("studio_operation_key", "remote_id"),
    "export": ("studio_export_key", "studio_export_task_id"),
}


def fields(options):
    return [((name,), value) for name, value in options.items() if value is not None]


async def task(tools, job, phase, creation_tool, inputs, save):
    key_field, task_field = PHASES[phase]
    remote = job.get(task_field)
    if remote is None:
        key = job.get(key_field)
        if key is None:
            key = job["request_id"] if phase == "operation" else str(
                uuid5(NAMESPACE_URL, f"pipetool:tripo-studio:{phase}:{job['request_id']}")
            )
            args = tools.args(creation_tool, fields(inputs | {"idempotency_key": key}))
            save("submitting", **{key_field: key})
            try:
                reply = studio.envelope(await tools.call(creation_tool, args), "task", "model_task")
            except ProviderUnavailable as error:
                raise SubmissionUncertain(f"Studio {phase} response is unconfirmed: {error}") from None
        else:
            reply = await studio.recover_task(tools, key, creation_tool, phase)
        remote = reply.get("task_id", reply.get("id"))
        if not studio.identifier(remote):
            raise SubmissionUncertain(f"Studio did not return a task ID for {phase}")
        save("submitted", **{task_field: remote})
    return await studio.wait_for_task(tools, remote)


def model_id(reply):
    models = reply.get("model_ids")
    value = models[0] if isinstance(models, list) and len(models) == 1 else reply.get("model_id")
    if not studio.identifier(value):
        raise ProviderUnavailable("Studio task did not identify a single model")
    return value


async def upload_model(tools, path):
    if path.stat().st_size > 100 * 1024 * 1024 or not glb(path):
        raise ProviderFailed("Studio model import requires a valid GLB of at most 100 MiB")
    result = await tools.read(
        MODEL_GRANT, (("format",), "glb"), (("size_bytes",), path.stat().st_size),
    )
    grant = studio.envelope(result, "upload_grant")
    key = grant.get("object_key")
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise ProviderUnavailable("Studio did not provide the uploaded model key")
    url = studio.https_url(grant.get("upload_url"))
    raw_headers = grant.get("required_headers", {})
    if not isinstance(raw_headers, dict) or any(
        not isinstance(value, str) or name.lower() in {"authorization", "cookie", "host"}
        for name, value in raw_headers.items()
    ):
        raise ProviderUnavailable("Studio supplied unsupported upload headers")
    headers = httpx.Headers(raw_headers)
    headers.setdefault("Content-Type", "application/octet-stream")
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as http:
            response = await http.put(url, headers=headers, content=path.read_bytes())
            response.raise_for_status()
    except (httpx.HTTPError, ValueError):
        raise ProviderUnavailable("Studio model upload failed") from None
    return key


async def source_model(tools, job, path, source, save):
    if job.get("studio_source_model_id"):
        return job["studio_source_model_id"]
    if source.get("model_id"):
        value = source["model_id"]
    elif source.get("model_task"):
        value = model_id(await studio.wait_for_task(tools, source["model_task"]))
    else:
        key = None if job.get("studio_import_key") else await upload_model(tools, path)
        reply = await task(tools, job, "import", IMPORT, {
            "resource_key": key, "skip_normalization": True, "use_original_uv": True,
        }, save)
        value = model_id(reply)
    save(job["state"], studio_source_model_id=value)
    return value


async def operation_inputs(tools, job, staged, sources, settings, save):
    processor = job["processor"]
    if processor == MOTION:
        return {"segments": settings["segments"]}
    if processor == SMART_MESH:
        if "front" in staged:
            reference = {
                view: await studio.upload(tools, staged[view]) for view in studio.VIEWS if view in staged
            }
        elif settings["prompt"] is not None:
            reference = {"prompt_text": settings["prompt"]}
        else:
            reference = {"image_key": await studio.upload(tools, staged["main"])}
        return {
            **reference, "family": "smart_mesh",
            "model_version": settings["model"], "face_limit": settings["face_limit"],
            "texture": settings["texture"], "quad": settings["quad"],
            "pbr": settings["pbr"] if settings["texture"] else None,
        }
    source = await source_model(tools, job, staged["main"], sources, save)
    payload = {"source_model_id": source}
    if processor in {LOW_POLY, RIG, SEGMENT}:
        payload.update(settings)
    if processor == TEXTURE:
        payload.update(prompt_text=settings["prompt"], texture_quality=settings["texture_quality"],
                       delight=settings["delight"])
    if processor == RETARGET:
        preset = settings["preset"]
        payload.update(
            motion_id=preset or sources["motion_id"],
            motion_source="preset" if preset else "user_generated",
        )
    return payload


async def deliver_export(tools, job, target, save):
    export_id = job.get("studio_export_id")
    if not export_id:
        if job["processor"] == RETARGET:
            reply = await task(tools, job, "export", studio.EXPORT, {
                "source_model_id": job["studio_model_id"], "format": "glb", "animations": [job["remote_id"]],
            }, save)
            export_id = reply.get("export_id")
            if not studio.identifier(export_id):
                raise ProviderUnavailable("Studio export task did not identify a GLB export")
            save("submitted", studio_export_id=export_id)
        else:
            export_id = await studio.export(tools, job, job["studio_model_id"], save)
    for attempt in range(studio.POLL_ATTEMPTS):
        reply = await tools.read(studio.EXPORT_RECORD, (("export_id", "id"), export_id))
        record = studio.envelope(reply, "export", "model_export")
        status = studio.task_status(record)
        if status in studio.FAILED:
            raise ProviderFailed(f"Studio GLB export ended with status {status}")
        if record.get("download_url"):
            await studio.download(studio.https_url(record["download_url"]), target)
            return
        if status in studio.SUCCEEDED or not status:
            raise ProviderUnavailable("Studio GLB export has no download URL")
        if attempt + 1 < studio.POLL_ATTEMPTS:
            await asyncio.sleep(min(2 + attempt, 10))
    raise ProviderUnavailable("Studio GLB export is still pending; rerun to resume")


async def run(auth, job, staged, target, settings, sources, save):
    async with studio.connect(auth) as session:
        tools = await studio.StudioTools.discover(session)
        processor = job["processor"]
        creation = CREATION_TOOLS[processor]
        required = {creation, studio.TASK, studio.LOOKUP}
        if processor == SMART_MESH:
            if "front" in staged:
                required.remove(creation)
                creation = studio.GENERATE_MULTIVIEW
                required.update({creation, studio.UPLOAD})
            elif settings["prompt"] is None:
                required.add(studio.UPLOAD)
            else:
                required.remove(creation)
                creation = studio.GENERATE_TEXT
                required.add(creation)
        elif processor != MOTION and not (sources.get("model_id") or sources.get("model_task")):
            required.update((MODEL_GRANT, IMPORT))
        required.update({GET_MOTION} if processor == MOTION else {studio.EXPORT, studio.EXPORT_RECORD})
        missing = required - tools.schemas.keys()
        if missing:
            raise ProviderUnavailable("Tripo Studio is missing required tools: " + ", ".join(sorted(missing)))
        if not (job.get("studio_model_id") or job.get("studio_motion_id")):
            inputs = {} if job.get("studio_operation_key") else await operation_inputs(
                tools, job, staged, sources, settings, save,
            )
            reply = await task(tools, job, "operation", creation, inputs, save)
            credits = reply.get("credits_consumed")
            usage = {"tripo_studio_credits": credits} if type(credits) in (int, float) and 0 <= credits < float("inf") else {}
            if processor == MOTION:
                motion_id = reply.get("motion_id")
                if not studio.identifier(motion_id):
                    raise ProviderUnavailable("Studio task did not identify the generated motion")
                save("submitted", studio_motion_id=motion_id, usage=usage)
            else:
                value = (
                    studio.envelope(reply, "retarget_result").get("model_id")
                    if processor == RETARGET else model_id(reply)
                )
                if not studio.identifier(value):
                    raise ProviderUnavailable("Studio retarget task did not identify its rigged model")
                save("submitted", studio_model_id=value, usage=usage)
        if processor == MOTION:
            reply = await tools.read(GET_MOTION, (("motion_id",), job["studio_motion_id"]))
            motion = studio.envelope(reply, "motion")
            if motion.get("motion_id") != job["studio_motion_id"]:
                raise ProviderUnavailable("Studio returned a different motion asset")
            try:
                await studio.download(studio.https_url(motion.get("download_url")), target)
            except ProviderUnavailable as error:
                raise ProviderUnavailable("Studio motion download is unavailable; rerun to resume") from error
        else:
            await deliver_export(tools, job, target, save)
        return job.get("usage", {})


def valid_result(processor, path, filename):
    if processor == MOTION:
        # Studio delivers the native standalone clip; the wire format isn't part
        # of its advertised contract. Retargeting uses the recorded motion ID.
        with path.open("rb") as stream:
            header = stream.read(1024).lstrip().lower()
        return Path(filename).suffix.lower() == ".motion" and bool(header) and not header.startswith((
            b"<!doctype html", b"<html",
        ))
    if not glb(path):
        return False
    if processor not in {RIG, RETARGET, UV}:
        return True
    with path.open("rb") as stream:
        header = stream.read(20)
        document = json.loads(stream.read(int.from_bytes(header[12:16], "little")))
    if processor == RETARGET:
        return all(isinstance(document.get(key), list) and document[key] for key in ("skins", "animations"))
    if processor == RIG:
        return isinstance(document.get("skins"), list) and bool(document["skins"])
    meshes = document.get("meshes")
    if not isinstance(meshes, list):
        return False
    return any(
        isinstance(primitive, dict) and isinstance(primitive.get("attributes"), dict)
        and "TEXCOORD_0" in primitive["attributes"]
        for mesh in meshes if isinstance(mesh, dict) and isinstance(mesh.get("primitives"), list)
        for primitive in mesh["primitives"]
    )
