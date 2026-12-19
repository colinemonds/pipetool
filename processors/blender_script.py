"""Rebuild a mesh from an approved Blender Python script."""

from hashlib import sha256
from pathlib import Path
import shutil

from pydantic import BaseModel, ConfigDict

from processors import formats
from processors.blender import blender


PROCESSOR = "blender.run_script"
MESH_SUFFIXES = {".glb", ".blend"}


class ScriptSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def valid_script(path: Path) -> bool:
    source = path.read_bytes()
    if not source.strip():
        return False
    try:
        compile(source, str(path), "exec", dont_inherit=True)
    except (SyntaxError, ValueError):
        return False
    return True


def revision():
    return sha256(
        Path(__file__).read_bytes() + Path(formats.__file__).read_bytes()
        + Path(__file__).with_name("blender.py").read_bytes() + blender.version
    ).hexdigest()


def run(inputs, settings, outputs):
    script = inputs["script"]
    if not valid_script(script):
        raise ValueError(f"{PROCESSOR} requires a valid Python script")
    output = outputs["main"]
    args = [output]
    if source := inputs.get("model"):
        if formats.glb(source):
            extension = ".glb"
        elif formats.blend(source):
            extension = ".blend"
        else:
            raise ValueError(f"{PROCESSOR} requires a GLB or Blender file on model")
        model = source.with_suffix(extension)
        shutil.copyfile(source, model)
        args.extend(["--model", model])

    staged_script = script.with_suffix(".py")
    shutil.copyfile(script, staged_script)
    blender.run(staged_script, output, *args, cwd=script.parent.parent)
    if not output.is_file() or output.resolve() != output or not formats.valid_output(output, output.name):
        raise ValueError(f"{PROCESSOR} did not produce the requested {output.suffix} mesh")
