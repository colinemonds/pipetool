"""Validate local Blender recipes and run them in a staged subprocess."""

from functools import cached_property
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from processors import formats
from validators.contract import BLENDER as VALIDATION_OPERATIONS


EXPORT_SCRIPT = Path(__file__).with_name("blender_export.py")
LOD_SCRIPT = Path(__file__).with_name("blender_lod.py")
PROCESS_SCRIPT = Path(__file__).with_name("blender_process.py")
VALIDATION_SCRIPT = Path(__file__).parent.parent / "validators" / "blender_checks.py"
BLEND_INPUT_PORTS = frozenset({"body", "face", "materials"})


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ExportSettings(Settings):
    format: Literal["glb"] = "glb"


class CleanupSettings(Settings):
    length: float | None = Field(default=None, gt=0)
    pivot: Literal["original", "center", "grip"] = "original"
    merge_distance: float = Field(default=0, ge=0)


class LodSettings(Settings):
    target_triangles: int = Field(default=200_000, gt=0)


class Blender:
    @cached_property
    def search_path(self):
        path = os.environ.get("PATH", os.defpath)
        if sys.prefix == sys.base_prefix:
            return path
        # A system Blender can otherwise pick up the uv environment's Python.
        venv_bin = Path(sys.executable).parent.resolve()
        return os.pathsep.join(entry for entry in path.split(os.pathsep)
                               if Path(entry).resolve() != venv_bin)

    @cached_property
    def executable(self):
        return shutil.which(os.environ.get("BLENDER_EXECUTABLE") or "blender", path=self.search_path)

    @cached_property
    def version(self):
        if not self.executable:
            raise ValueError("Blender is unavailable. Install it on PATH or set BLENDER_EXECUTABLE.")
        try:
            result = subprocess.run([self.executable, "-v"], capture_output=True, check=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError(f"Could not inspect Blender: {error}") from None
        if not result.stdout.strip():
            raise ValueError("Blender did not report its version")
        return result.stdout.splitlines()[0]

    def run(self, script, output, *args, cwd=None):
        if not self.executable:
            raise ValueError("Blender is unavailable. Install it on PATH or set BLENDER_EXECUTABLE.")
        env = {key: os.environ[key] for key in (
            "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
        ) if key in os.environ}
        env.update(PATH=self.search_path, ALSOFT_DRIVERS="null", XDG_CONFIG_HOME=str(output.parent),
                   XDG_CACHE_HOME=str(output.parent))
        try:
            result = subprocess.run(
                [self.executable, "-b", "-noaudio", "--factory-startup", "--disable-autoexec", "--threads", "1",
                 "--python-exit-code", "1", "--python", str(script), "--", *map(str, args)],
                cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Blender timed out") from None
        if result.returncode:
            raise ValueError(result.stdout[-2000:] + result.stderr[-1000:])


blender = Blender()


class LodLevelsSettings(Settings):
    levels: list[int] = Field(default_factory=lambda: [15000, 7500, 2500], min_length=1)

    @model_validator(mode="after")
    def descending_budgets(self):
        if self.levels[-1] < 1 or any(a <= b for a, b in zip(self.levels, self.levels[1:])):
            raise ValueError("levels must be strictly descending positive triangle counts")
        return self


class CollisionSettings(Settings):
    type: Literal["convex_hull"] = "convex_hull"


class MaterialSettings(Settings):
    roughness: float | None = Field(default=None, ge=0, le=1)
    metallic: float | None = Field(default=None, ge=0, le=1)


class CharacterSettings(Settings):
    muscularity: float = Field(default=0, ge=0, le=1)
    jaw_width: float = Field(default=0, ge=0, le=1)


class PreviewSettings(Settings):
    resolution: int = Field(default=512, ge=32, le=2048)
    azimuth: float = 35
    elevation: float = Field(default=20, ge=-89, le=89)
    light_energy: float = Field(default=1, gt=0)


# Each value declares settings, required inputs, optional inputs and output extensions.
OPERATIONS = {
    "blender.export": (ExportSettings, {"main"}, {"lod", "collision", "materials"}, {".glb"}),
    "blender.cleanup": (CleanupSettings, {"main"}, set(), {".blend", ".glb"}),
    "blender.lod": (LodLevelsSettings, {"main"}, set(), {".blend", ".glb"}),
    "blender.collision": (CollisionSettings, {"main"}, set(), {".glb"}),
    "blender.materials": (MaterialSettings, {"main"}, set(), {".blend"}),
    "blender.character": (CharacterSettings, {"main", "body", "face"}, {"armor"}, {".blend"}),
    "blender.preview": (PreviewSettings, {"main"}, set(), {".png"}),
} | VALIDATION_OPERATIONS


class BlenderUnavailable(ValueError):
    """Blender cannot be launched."""


def version(executable: str) -> str:
    try:
        result = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, errors="replace", timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BlenderUnavailable("install Blender or set BLENDER_EXECUTABLE") from error
    lines = result.stdout.splitlines()
    release = next((line.strip() for line in lines if re.match(r"^Blender \d", line)), "")
    build = next((line.strip() for line in lines if line.strip().startswith("build hash:")), "")
    if result.returncode or not release:
        raise BlenderUnavailable("BLENDER_EXECUTABLE did not report a Blender version")
    return " ".join(filter(None, (release, build)))


def environment(user_directory: Path) -> dict[str, str]:
    env = {**os.environ, "ALSOFT_DRIVERS": "null", "BLENDER_USER_RESOURCES": str(user_directory)}
    if sys.prefix != sys.base_prefix:
        # System Blender builds may otherwise resolve Python inside Pipetool's virtualenv.
        virtual_bin = Path(sys.executable).parent.resolve()
        env["PATH"] = os.pathsep.join(
            entry for entry in os.get_exec_path() if Path(entry).resolve() != virtual_bin
        )
        env.pop("VIRTUAL_ENV", None)
    return env


def export_glb(inputs: dict[str, Path], outputs: dict[str, Path], executable: str) -> None:
    run("blender.export", inputs, {}, outputs, executable)


def run(processor: str, inputs: dict[str, Path], settings: dict, outputs: dict[str, Path], executable: str) -> None:
    validation = processor in VALIDATION_OPERATIONS or processor == "morph_compatible"
    sources = {}
    for port, path in inputs.items():
        with path.open("rb") as stream:
            header = stream.read(8)
        if port == "clips" and header.startswith(b"glTF"):
            suffix = ".glb"
        elif port not in BLEND_INPUT_PORTS and header.startswith(b"glTF") and formats.glb(path):
            suffix = ".glb"
        elif header.startswith((b"BLENDER", b"\x1f\x8b", b"\x28\xb5\x2f\xfd")):
            suffix = ".blend"
        else:
            expected = "a Blender file" if port in BLEND_INPUT_PORTS else "a Blender file or a GLB"
            raise ValueError(f"{processor} input {port} requires {expected}")
        source = path.with_suffix(suffix)
        path.rename(source)
        sources[port] = str(source)
    target = outputs["main"]
    # Blender may append a suffix if the declared extension is uppercase.
    suffix = target.suffix.lower()
    exported = target.parent / f"result{suffix}"
    script, arguments = (
        (EXPORT_SCRIPT, [json.dumps(sources), str(exported)]) if processor == "blender.export" else
        (VALIDATION_SCRIPT if validation else PROCESS_SCRIPT,
         [processor, json.dumps(sources), json.dumps(settings), str(exported)])
    )
    if processor == "blender.lod" and "target_triangles" in settings:
        script = LOD_SCRIPT
        arguments = [sources["main"], str(exported), str(settings["target_triangles"])]
    executable = shutil.which(executable) or executable
    try:
        result = subprocess.run(
            [executable, "--background", "--factory-startup", "--disable-autoexec", "-noaudio", "--threads", "1",
             "--python-exit-code", "1", "--python", str(script), "--", *arguments],
            cwd=target.parent,
            env=environment(target.parent / "blender-user"),
            capture_output=True, text=True, errors="replace", timeout=600,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{processor} timed out after 10 minutes") from error
    if result.returncode or not exported.is_file() or (
        not validation and not formats.valid_output(exported, exported.name)
    ):
        details = (result.stdout + "\n" + result.stderr).strip().splitlines()
        raise ValueError(f"{processor} did not produce a valid {suffix} file" + (
            "\n" + "\n".join(details[-15:]) if details else ""
        ))
    exported.replace(target)
