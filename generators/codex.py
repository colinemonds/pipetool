"""Run Astra and Codex image generation in an isolated job directory."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Thread

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from generators.tripo import ProviderFailed, ProviderUnavailable, SubmissionUncertain
from processors.formats import valid_output


ASTRA_MODEL = "gpt-6.3-astra"
SOL_MODEL = "gpt-6.2-sol"


class ImageSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: str = Field(default=SOL_MODEL, min_length=1)
    prompt: str = ""
    style: str | None = None


class AstraSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: str = Field(default=ASTRA_MODEL, min_length=1)
    instructions: str = Field(default="", validation_alias=AliasChoices("instructions", "prompt"))


def astra_prompt(directory, staged, target, instructions):
    source = staged.get("main")
    if source is not None and (
        source.suffix not in {".glb", ".blend"} or not valid_output(source, source.name)
    ):
        raise ProviderFailed("Astra requires a valid staged GLB or Blender file on main")

    relative = target.relative_to(directory).as_posix()
    brief = json.dumps(instructions, ensure_ascii=False)
    reference = "Use the attached image as visual guidance. " if "reference" in staged else ""
    if target.suffix.lower() == ".py":
        goal = (
            f"Edit the staged model {source.relative_to(directory).as_posix()}."
            if source is not None else "Create a new mesh in a clean Blender scene."
        )
        model = (
            "The output path is followed by --model and the path to the input GLB or Blender file. "
            "Import or open that file from the supplied path. "
            if source is not None else ""
        )
        return (
            f"{goal} {reference}Write the Blender Python script that produces the mesh to "
            f"{relative} and report that script path in the response. "
            "The script will run in background Blender with factory startup settings. Read "
            "arguments from sys.argv after the -- separator. The first argument is the absolute "
            "output path. Save an uncompressed .blend or export a self-contained .glb according "
            f"to that path's suffix. {model}"
            "Use Blender's bundled Python and bpy. Pack any external data in the result. "
            "Use only declared inputs and make the result deterministic. Preserve staged inputs "
            "and keep any testing inside this job directory. "
            f"Mesh brief: {brief}"
        )

    if source is None:
        raise ProviderFailed("Astra requires a staged model for direct mesh output")
    return (
        f"Use Blender to edit the staged model {source.relative_to(directory).as_posix()}. "
        f"{reference}Write the result to {relative} and report that path in the response. Preserve the staged "
        "input and keep all changes inside this job directory. For a .blend output save an "
        f"uncompressed Blender file. Edit instructions: {brief}"
    )


class Codex:
    name = "codex"
    timeout = 900

    def __init__(self, executable: str, home: Path | None):
        self.executable = shutil.which(executable)
        if not self.executable:
            raise ProviderUnavailable("install Codex CLI or set CODEX_EXECUTABLE in the pipetool config")
        names = {
            "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMDATA", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "CODEX_CA_CERTIFICATE",
        }
        self.env = {k: v for k, v in os.environ.items() if k.upper() in names}
        if home is not None:
            if not home.is_dir():
                raise ProviderUnavailable("configured Codex home directory does not exist")
            self.env["CODEX_HOME"] = str(home)

    def run(self, processor, directory, staged, target, settings, acknowledge):
        relative = target.relative_to(directory).as_posix()
        schema = directory / "response.schema.json"
        response = directory / "response.json"
        schema.write_text(json.dumps({
            "type": "object", "properties": {"output": {"type": "string", "enum": [relative]}},
            "required": ["output"], "additionalProperties": False,
        }), encoding="utf-8")
        args = [
            self.executable, "-a", "never", "exec", "--json", "--color", "never",
            "--skip-git-repo-check", "--sandbox", "workspace-write", "-C", str(directory),
            "--model", settings["model"], "--output-schema", str(schema),
            "--output-last-message", str(response),
        ]
        if processor == "imagegen":
            args.extend(["--enable", "image_generation"])
            def reference_order(role: str):
                tail = role.removeprefix("style_reference_")
                return ("style_reference_", int(tail)) if tail != role and tail.isdecimal() else (role, -1)

            for role in sorted(staged, key=reference_order):
                path = staged[role]
                if path.suffix not in {".png", ".jpg", ".webp"}:
                    raise ProviderFailed(f"image reference {role} has an unsupported format")
                args.extend(["--image", str(path)])
            brief = {"prompt": settings["prompt"], "style": settings.get("style")}
            prompt = (
                "Use the built-in \u0024imagegen skill to generate the reference image described by the "
                "JSON brief. Use the attached images as style references when present. Save the actual "
                f"PNG to {relative} and report that path in the response. "
                "If image generation is unavailable, report the failure without creating a placeholder. "
                f"Image brief: {json.dumps(brief, ensure_ascii=False)}"
            )
        else:
            if reference := staged.get("reference"):
                if reference.suffix not in {".png", ".jpg", ".webp"}:
                    raise ProviderFailed("Astra reference must be PNG, JPEG or WebP")
                args.extend(["--image", str(reference)])
            prompt = astra_prompt(directory, staged, target, settings["instructions"])
        # Codex's --image accepts multiple values and would consume the prompt.
        args.extend(["--", prompt])
        try:
            process = subprocess.Popen(
                args, cwd=directory, env=self.env, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace",
            )
        except OSError:
            raise ProviderUnavailable("could not start Codex CLI") from None
        events = {"complete": False, "failed": False, "usage": {}}
        errors = []

        def consume():
            try:
                for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("type")
                    if kind == "thread.started":
                        acknowledge(event.get("thread_id"))
                    elif kind == "turn.completed":
                        events["complete"] = True
                        usage = event.get("usage")
                        if isinstance(usage, dict):
                            events["usage"] = {
                                name: usage[name] for name in (
                                    "input_tokens", "cached_input_tokens", "output_tokens",
                                ) if type(usage.get(name)) is int
                            }
                    elif kind == "turn.failed":
                        events["failed"] = True
            except Exception as error:
                errors.append(error)

        reader = Thread(target=consume, daemon=True)
        reader.start()
        try:
            code = process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise SubmissionUncertain("Codex run timed out; reconcile its session before retrying") from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            reader.join(timeout=5)
        if reader.is_alive() or errors:
            raise SubmissionUncertain("could not capture the Codex job outcome")
        process.stdout.close()
        if code or events["failed"] or not events["complete"]:
            raise SubmissionUncertain("Codex did not complete successfully; reconcile its session before retrying")
        try:
            result = json.loads(response.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = None
        if result != {"output": relative}:
            raise SubmissionUncertain("Codex did not confirm the requested output")
        return events["usage"]
