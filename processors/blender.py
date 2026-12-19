"""Invoke Blender for local processors without using Pipetool's Python environment."""

from functools import cached_property
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys

from pydantic import BaseModel, ConfigDict, Field

from processors import formats


class LodSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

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
        env.update(PATH=self.search_path, XDG_CONFIG_HOME=str(output.parent),
                   XDG_CACHE_HOME=str(output.parent))
        try:
            result = subprocess.run(
                [self.executable, "-b", "-noaudio", "--factory-startup", "--disable-autoexec",
                 "--python-exit-code", "1", "--python", str(script), "--", *map(str, args)],
                cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Blender timed out") from None
        if result.returncode:
            raise ValueError(result.stdout[-2000:] + result.stderr[-1000:])


blender = Blender()
LOD_SCRIPT = Path(__file__).with_name("blender_lod.py")


def lod_revision():
    return sha256(Path(__file__).read_bytes() + LOD_SCRIPT.read_bytes() + blender.version).hexdigest()


def lod(inputs, settings, outputs):
    if set(inputs) != {"main"} or set(outputs) != {"main"}:
        raise ValueError("blender.lod requires a single main input and output")
    output = outputs["main"]
    if output.suffix.lower() not in {".glb", ".blend"}:
        raise ValueError("blender.lod requires a .glb or .blend output")
    if formats.glb(inputs["main"]):
        extension = ".glb"
    elif formats.blend(inputs["main"]):
        extension = ".blend"
    else:
        raise ValueError("blender.lod requires a GLB 2.0 or Blender mesh input")
    # Pipetool stages local inputs without an extension.
    source = output.parent.parent / f"source{extension}"
    shutil.copyfile(inputs["main"], source)
    blender.run(LOD_SCRIPT, output, source, output, settings["target_triangles"])
