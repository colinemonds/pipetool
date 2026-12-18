"""Local processors and identifiers for planned integrations."""

from dataclasses import dataclass
from pathlib import Path
import shutil
from typing import Callable
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from processors.blender import LodSettings, lod, lod_revision

class CopySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    revision_hint: str = ""


class WriteSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = ""
    ports: dict[str, str] = Field(default_factory=dict)


def copy_input(inputs: dict[str, Path], settings: dict, outputs: dict[str, Path]) -> None:
    for path in outputs.values():
        shutil.copyfile(inputs["main"], path)


def write_text(inputs: dict[str, Path], settings: dict, outputs: dict[str, Path]) -> None:
    unknown = settings["ports"].keys() - outputs.keys()
    if unknown:
        raise ValueError(f"unknown output settings: {', '.join(sorted(unknown))}")
    for port, path in outputs.items():
        path.write_bytes(settings["ports"].get(port, settings["text"]).encode("utf-8"))


def generate_variant(inputs: dict[str, Path], settings: dict, outputs: dict[str, Path]) -> None:
    variant = uuid4().hex.encode("ascii")
    for port, path in outputs.items():
        text = settings["ports"].get(port, settings["text"])
        path.write_bytes(text.encode("utf-8") + b"\n" + variant)


@dataclass(frozen=True)
class Processor:
    revision: str | Callable[[], str] = "1"
    settings: type[BaseModel] | None = None
    inputs: frozenset[str] = frozenset()
    run: Callable | None = None
    generative: bool = False


PROCESSORS = {
    "fixture.copy": Processor(settings=CopySettings, inputs=frozenset({"main"}), run=copy_input),
    "fixture.write": Processor(settings=WriteSettings, run=write_text),
    "fixture.generate": Processor(settings=WriteSettings, run=generate_variant, generative=True),
    "blender.lod": Processor(
        revision=lod_revision, settings=LodSettings, inputs=frozenset({"main"}), run=lod,
    ),
    **{name: Processor(generative=True) for name in ("imagegen", "tripo", "tripo.rig", "astra")},
    **{name: Processor() for name in (
        "blender.cleanup", "blender.collision", "blender.materials",
        "blender.export", "blender.preview", "blender.character", "validate.weapon",
        "validate.skeleton", "validate.animation", "validate.fit",
    )},
}
