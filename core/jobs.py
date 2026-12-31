"""Checkout-local journal for external generation and interrupted downloads."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

import portalocker

from core.config import ConfigError, Key, asset_id, confined, identifier
from core.provider_config import ProviderConfig
from core.state import timestamp
from core.store import (
    ArtifactError, BlockedError, Descriptor, File, RestoreRequired, Store, atomic_file,
    fingerprint, hash_file, read_json, verified_copy, write_json,
)
from generators.codex import Codex
from generators.openrouter import PROCESSOR as OPENROUTER_IMAGEGEN, OpenRouter
from generators import studio_mcp, studio_operations
from generators.tripo import ProviderFailed, ProviderUnavailable, SubmissionUncertain, Tripo
from processors.blender_script import valid_script
from processors.formats import valid_output


EXTERNAL = {
    "tripo": "tripo", "astra": "codex", "imagegen": "codex", OPENROUTER_IMAGEGEN: "openrouter",
    **dict.fromkeys(("tripo.studio", *studio_operations.SCHEMAS), "tripo_studio"),
}
ACTIVE = {"prepared", "submitting", "submitted", "downloaded", "uncertain"}
JOB_STATES = ACTIVE | {"failed", "recorded", "abandoned"}


def remote_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value) is not None


def active_job(job: dict, fp: str) -> bool:
    return job["state"] in ACTIVE and (job["state"] != "prepared" or job["fingerprint"] == fp)


def valid_provider_output(processor: str, path: Path, filename: str) -> bool:
    if processor == "astra" and Path(filename).suffix.lower() == ".py":
        return valid_script(path)
    if processor in studio_operations.SCHEMAS:
        return studio_operations.valid_result(processor, path, filename)
    return valid_output(path, filename)


class Jobs:
    def __init__(self, store: Store, providers: ProviderConfig = ProviderConfig()):
        self.store = store
        self.providers = providers
        self.root = confined(store.paths.cache_root, "jobs/providers")
        self.studio_auth = confined(store.paths.cache_root, "auth/tripo-studio")

    def directory(self, key: Key) -> Path:
        return confined(self.root, f"{asset_id(key.asset)}/{identifier(key.step)}")

    def entries(self, key: Key | None = None) -> list[tuple[Path, dict]]:
        root = self.directory(key) if key else self.root
        paths = root.glob("*/job.json") if key else root.rglob("job.json")
        entries = []
        for path in sorted(paths):
            data = read_json(confined(self.root, path.relative_to(self.root).as_posix()))
            if (
                not isinstance(data, dict) or data.get("version") != 1
                or data.get("state") not in JOB_STATES
                or data.get("request_id") != path.parent.name
                or not re.fullmatch(r"[a-f0-9-]{36}", path.parent.name)
                or data.get("provider") not in EXTERNAL.values()
                or any(not isinstance(data.get(field), str) for field in (
                    "asset", "step", "fingerprint", "created_at", "processor",
                ))
                or (data.get("remote_id") is not None and not remote_id(data["remote_id"]))
            ):
                raise ConfigError(f"{path}: invalid provider job journal")
            directory = self.directory(Key(data["asset"], data["step"]))
            if path.parent.parent != directory:
                raise ConfigError(f"{path}: provider journal does not match its asset and step")
            entries.append((path, data))
        return sorted(entries, key=lambda item: (item[1]["created_at"], item[1]["request_id"]))

    def guard(self, key: Key):
        directory = self.directory(key)
        directory.mkdir(parents=True, exist_ok=True)
        return portalocker.Lock(confined(directory, "step.lock"), mode="a", timeout=0)

    @staticmethod
    def transition(path: Path, job: dict, state: str, **fields) -> None:
        updated = job | fields | {"state": state, "updated_at": timestamp()}
        write_json(path, updated)
        job.update(updated)

    def reconcile(self, key: Key, request: str, task: str | None, recovered: Path | None) -> dict:
        try:
            with self.guard(key):
                matches = [(p, j) for p, j in self.entries(key) if j["request_id"].startswith(request)]
                if len(matches) != 1:
                    raise ConfigError("provide a unique provider job ID")
                path, job = matches[0]
                if job["state"] not in ACTIVE:
                    raise ConfigError("provider job is no longer active")
                if task is not None:
                    if job["provider"] not in {"tripo", "tripo_studio"} or job["state"] not in {"submitting", "uncertain"}:
                        raise ConfigError("only an uncertain Tripo submission can attach a task ID")
                    if not remote_id(task):
                        raise ConfigError("invalid Tripo task ID")
                    if job.get("studio_export_key"):
                        if job.get("studio_export_task_id") or job.get("studio_export_id"):
                            raise ConfigError("this Studio export already has a remote ID")
                        self.transition(path, job, "submitted", studio_export_task_id=task)
                    elif job.get("studio_import_key") and not job.get("studio_source_model_id"):
                        if job.get("studio_import_task_id"):
                            raise ConfigError("this Studio import already has a remote ID")
                        self.transition(path, job, "submitted", studio_import_task_id=task)
                    elif job.get("remote_id"):
                        raise ConfigError("this job already has a remote ID")
                    else:
                        self.transition(path, job, "submitted", remote_id=task)
                elif recovered is not None:
                    if job["provider"] != "codex" or job["state"] not in {
                        "submitting", "submitted", "uncertain",
                    }:
                        raise ConfigError("only an interrupted Codex job can import a recovered file")
                    filename = job.get("output_filename")
                    if not filename or not valid_provider_output(job["processor"], recovered, filename):
                        raise ArtifactError("the recovered file does not match the provider output format")
                    output = confined(path.parent, f"outputs/{filename}")
                    item = File.read(recovered)
                    verified_copy(recovered, output, (item.digest, item.size))
                    self.transition(
                        path, job, "downloaded", output_sha256=item.digest, output_size=item.size,
                    )
                else:
                    self.transition(path, job, "abandoned")
                return job
        except portalocker.exceptions.LockException:
            raise BlockedError("provider job is active in another invocation") from None

    def execute(
        self, key: Key, descriptor: Descriptor, inputs: dict[str, File], *,
        force: bool, offline: bool, referenced: set[str], run_id: str, wait=nullcontext,
        studio_sources: dict[str, str] | None = None,
        legacy_descriptors: dict[str, Descriptor] | None = None,
    ):
        lock = self.guard(key)
        try:
            lock.acquire()
        except portalocker.exceptions.LockException as error:
            raise BlockedError("provider job is active in another invocation") from error
        try:
            return self._execute(
                key, descriptor, inputs, force, offline, referenced, run_id, wait,
                studio_sources or {}, legacy_descriptors or {},
            )
        finally:
            lock.release()

    def _execute(self, key, descriptor, inputs, force, offline, referenced, run_id, wait, studio_sources,
                 legacy_descriptors):
        fp = fingerprint(descriptor.model_dump())
        entries = self.entries(key)
        compatible = {fp, *legacy_descriptors}
        for path, job in entries:
            if job["state"] == "prepared" and job["fingerprint"] not in compatible and not offline:
                self.transition(path, job, "abandoned")
        active = [(path, job) for path, job in entries if any(active_job(job, value) for value in compatible)]
        if len(active) > 1:
            raise BlockedError("multiple active provider jobs need reconciliation")
        if active:
            path, job = active[0]
            if job["fingerprint"] not in compatible:
                raise BlockedError(f"provider job {job['request_id']} has stale inputs; reconcile it first")
            fp = job["fingerprint"]
            descriptor = legacy_descriptors.get(fp, descriptor)
            if force and not job.get("forced"):
                raise BlockedError(f"resume existing provider job {job['request_id']} with build first")
        else:
            for path, job in reversed(entries):
                if job["fingerprint"] not in compatible or job["request_id"] in referenced:
                    continue
                if job["state"] == "recorded" and (not force or job.get("forced")):
                    recorded = self.store.get(job["fingerprint"], job["request_id"])
                    if recorded is None:
                        raise RestoreRequired(f"restore recorded provider result {job['request_id']}")
                    return recorded, job.get("forced", False)
                if job["state"] == "failed" and not force:
                    raise BlockedError(f"provider job {job['request_id']} failed; use regenerate to retry")
            if offline:
                raise BlockedError("offline mode requires an existing provider result")
            request_id = str(uuid4())
            path = confined(self.directory(key), f"{request_id}/job.json")
            job = {
                "version": 1, "request_id": request_id, "run_id": run_id, "asset": key.asset,
                "step": key.step, "processor": descriptor.processor, "fingerprint": fp,
                "output_filename": descriptor.outputs["main"],
                "provider": EXTERNAL[descriptor.processor], "forced": force, "created_at": timestamp(),
            }
            if job["provider"] == "tripo_studio":
                job["provenance"] = {"studio_tools": hash_file(Path(studio_mcp.__file__))[0]}
                if descriptor.processor in studio_operations.SCHEMAS:
                    job["provenance"]["studio_operations"] = hash_file(Path(studio_operations.__file__))[0]
            self.transition(path, job, "prepared")
        if job["state"] == "submitting" and job["provider"] != "tripo_studio":
            self.transition(path, job, "uncertain")
        if job["state"] == "uncertain" and job["provider"] != "tripo_studio":
            raise BlockedError(f"provider job {job['request_id']} needs reconciliation")
        output = confined(path.parent, f"outputs/{descriptor.outputs['main']}")
        if job["state"] != "downloaded":
            if offline:
                raise BlockedError("offline mode cannot start or poll a provider job")
            with wait():
                self.work(path, job, descriptor, inputs, output, studio_sources)
        if (
            not output.is_file() or output.is_symlink() or output.resolve() != output
            or not valid_provider_output(descriptor.processor, output, descriptor.outputs["main"])
        ):
            self.transition(path, job, "failed")
            raise ArtifactError(f"provider job {job['request_id']} produced an invalid output")
        item = File.read(output)
        if item.digest != job["output_sha256"] or item.size != job["output_size"]:
            raise ArtifactError(f"provider job {job['request_id']} staged output changed")
        existing = self.store.get(fp, job["request_id"])
        if existing is None:
            provider_refs = {
                name: job[f"studio_{name}"] for name in ("model_id", "motion_id", "export_id")
                if job.get(f"studio_{name}")
            }
            existing = self.store.record(
                key, descriptor, {"main": output}, kind="generative", persistent=True,
                result_id=job["request_id"], provider=job["provider"],
                task_id=job.get("remote_id"), usage=job.get("usage"), provider_refs=provider_refs or None,
                provenance=job.get("provenance"),
            )
        elif existing[1].outputs["main"].integrity != (item.digest, item.size):
            raise ArtifactError(f"provider job {job['request_id']} disagrees with its stored result")
        self.transition(path, job, "recorded")
        return existing, job.get("forced", False)

    def work(self, path, job, descriptor, inputs, target, studio_sources):
        provider = job["provider"]
        try:
            if provider == "tripo":
                client = Tripo(self.providers.tripo_api_key())
                if job["state"] == "prepared":
                    token = client.upload(self.stage(path.parent, inputs, provider)["main"])
                    self.transition(path, job, "submitting")
                    task = client.submit(token, descriptor.settings)
                    self.acknowledge(path, job, task)
                with atomic_file(target) as staged_download:
                    usage = client.retrieve(job["remote_id"], staged_download)
            elif provider == "tripo_studio":
                def save(state, **fields):
                    self.transition(path, job, state, **fields)

                with atomic_file(target) as staged_download:
                    if descriptor.processor in studio_operations.SCHEMAS:
                        staged = self.stage(path.parent, inputs, provider)
                        usage = asyncio.run(studio_operations.run(
                            self.studio_auth, job, staged, staged_download, descriptor.settings,
                            studio_sources, save,
                        ))
                    else:
                        staged = self.stage(path.parent, inputs, provider) if job["state"] == "prepared" else {}
                        if "front" in inputs:
                            # Keep the multiview route during recovery without re-uploading images.
                            reference = staged
                        else:
                            reference = staged.get("main")
                        usage = asyncio.run(studio_mcp.run(
                            self.studio_auth, job, reference, staged_download, descriptor.settings, save,
                        ))
            elif provider == "openrouter":
                client = OpenRouter(self.providers.openrouter_api_key())
                staged = self.stage(path.parent, inputs, provider)
                with atomic_file(target) as staged_download:
                    self.transition(path, job, "submitting")
                    usage = client.run(staged, staged_download, descriptor.settings)
            else:
                if job["state"] == "submitted":
                    raise SubmissionUncertain("interrupted Codex session has no confirmed output")
                client = Codex(self.providers.codex_executable, self.providers.codex_home)
                with TemporaryDirectory(prefix="pipetool-codex-") as workdir:
                    workspace = Path(workdir).resolve()
                    staged = self.stage(workspace, inputs, provider)
                    relative = target.relative_to(path.parent).as_posix()
                    candidate = confined(workspace, relative)
                    candidate.parent.mkdir(parents=True)
                    self.transition(path, job, "submitting")
                    usage = client.run(
                        descriptor.processor, workspace, staged, candidate, descriptor.settings,
                        lambda task: self.acknowledge(path, job, task),
                    )
                    if not candidate.is_file() or candidate.resolve() != candidate:
                        raise ProviderFailed("Codex did not produce the requested regular output file")
                    file = File.read(candidate)
                    verified_copy(candidate, target, (file.digest, file.size))
            if not target.is_file() or target.is_symlink() or target.resolve() != target:
                raise ProviderFailed("provider output must be a regular file inside the job directory")
            item = File.read(target)
            self.transition(path, job, "downloaded", usage=usage, output_sha256=item.digest, output_size=item.size)
        except ProviderUnavailable as error:
            if job["state"] == "submitting" and provider != "tripo_studio":
                # A known local preflight failure or explicit transient rejection is safe to retry.
                self.transition(path, job, "prepared")
            raise BlockedError(str(error)) from error
        except SubmissionUncertain as error:
            self.transition(path, job, "uncertain")
            raise BlockedError(f"provider job {job['request_id']}: {error}") from error
        except (ProviderFailed, FileNotFoundError) as error:
            self.transition(path, job, "failed")
            raise ArtifactError(f"provider job {job['request_id']}: {error}") from error

    def acknowledge(self, path, job, task):
        if not remote_id(task):
            raise SubmissionUncertain("provider returned no usable task or session ID")
        if job.get("remote_id") not in (None, task):
            raise SubmissionUncertain("provider returned conflicting task or session IDs")
        self.transition(path, job, "submitted", remote_id=task)

    @staticmethod
    def stage(directory, inputs, provider):
        staged = {}
        for role, item in sorted(inputs.items()):
            extension = ""
            if provider in {"codex", "openrouter"}:
                with item.path.open("rb") as stream:
                    header = stream.read(16)
                if header.startswith(b"glTF"):
                    extension = ".glb"
                elif header.startswith((b"BLENDER", b"\x1f\x8b")):
                    extension = ".blend"
                elif header.startswith(b"\x89PNG"):
                    extension = ".png"
                elif header.startswith(b"\xff\xd8\xff"):
                    extension = ".jpg"
                elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
                    extension = ".webp"
            path = confined(directory, f"inputs/{role}{extension}")
            verified_copy(item.path, path, (item.digest, item.size))
            staged[role] = path
        return staged
