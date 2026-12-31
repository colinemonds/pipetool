"""Generate multiple static GLB levels of detail with meshoptimizer."""
import hashlib
import json
from pathlib import Path
import subprocess

from pydantic import BaseModel, ConfigDict, Field

PROCESSOR = "meshopt.lod"


class MeshoptLevel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ratio: float = Field(gt=0, lt=1)
    error: float = Field(default=0.01, gt=0, le=1)
    lock_border: bool = False


class MeshoptLodSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    levels: dict[str, MeshoptLevel] = Field(min_length=1)


DRIVER = Path(__file__).with_name("meshopt_lod.mjs")


def run(inputs, settings, outputs):
    levels = settings["levels"]
    if levels.keys() != outputs.keys() or any(path.suffix != ".glb" for path in outputs.values()):
        raise ValueError("Meshopt LOD needs one GLB output port per configured level")
    specification = [dict(level, output=str(outputs[name])) for name, level in levels.items()]
    result = subprocess.run(
        ["node", str(DRIVER), str(inputs["main"]), json.dumps(specification)],
        capture_output=True, text=True, timeout=180,
    )
    if result.returncode:
        raise ValueError(result.stderr[-3000:])


def revision() -> str:
    sources = (Path(__file__), DRIVER, DRIVER.parent.parent / "package-lock.json")
    return hashlib.sha256(b"".join(source.read_bytes() for source in sources)).hexdigest()
