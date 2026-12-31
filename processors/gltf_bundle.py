"""Put self-contained GLBs into one scene under nodes named by input port."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess

from pydantic import BaseModel, ConfigDict

PROCESSOR = "gltf.bundle"
DRIVER = Path(__file__).with_suffix(".mjs")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def revision():
    files = (Path(__file__), DRIVER, DRIVER.parent.parent / "package-lock.json")
    return sha256(b"".join(path.read_bytes() for path in files)).hexdigest()


def run(inputs, settings, outputs):
    if not inputs or set(outputs) != {"main"} or outputs["main"].suffix != ".glb":
        raise ValueError(f"{PROCESSOR} needs at least one GLB input and a single main GLB output")
    result = subprocess.run(
        ["node", str(DRIVER), str(outputs["main"]), json.dumps({k: str(v) for k, v in inputs.items()})],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode:
        raise ValueError(result.stderr[-3000:])
