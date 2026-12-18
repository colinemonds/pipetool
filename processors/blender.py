"""Run the bundled GLB exporter in a local Blender process."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict

from processors import formats


EXPORT_SCRIPT = Path(__file__).with_name("blender_export.py")
MODEL_PORTS = frozenset({"main", "lod", "collision"})
INPUT_PORTS = MODEL_PORTS | {"materials"}


class ExportSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    format: Literal["glb"] = "glb"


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
    sources = {}
    for port, path in inputs.items():
        with path.open("rb") as stream:
            header = stream.read(8)
        if port in MODEL_PORTS and header.startswith(b"glTF") and formats.glb(path):
            suffix = ".glb"
        elif header.startswith((b"BLENDER", b"\x1f\x8b", b"\x28\xb5\x2f\xfd")):
            suffix = ".blend"
        else:
            expected = "a Blender file" if port == "materials" else "a Blender file or a GLB"
            raise ValueError(f"blender.export input {port} requires {expected}")
        source = path.with_suffix(suffix)
        path.rename(source)
        sources[port] = str(source)
    target = outputs["main"]
    # Blender may append a suffix if the declared extension is uppercase.
    exported = target.parent / "export.glb"
    executable = shutil.which(executable) or executable
    try:
        result = subprocess.run(
            [executable, "--background", "--factory-startup", "--disable-autoexec", "-noaudio", "--threads", "1",
             "--python-exit-code", "1", "--python", str(EXPORT_SCRIPT), "--",
             json.dumps(sources), str(exported)],
            cwd=target.parent,
            env=environment(target.parent / "blender-user"),
            capture_output=True, text=True, errors="replace", timeout=600,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("Blender export timed out after 10 minutes") from error
    if result.returncode or not exported.is_file() or not formats.glb(exported):
        details = (result.stdout + "\n" + result.stderr).strip().splitlines()
        raise ValueError("Blender did not produce a valid GLB" + (
            "\n" + "\n".join(details[-15:]) if details else ""
        ))
    exported.replace(target)
