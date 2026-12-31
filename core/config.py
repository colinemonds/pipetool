"""Load versioned YAML and compile the asset dependency graph."""

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import heapq
from pathlib import Path, PureWindowsPath
import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.tokens import AliasToken, AnchorToken, TagToken

from core.paths import WorkspacePaths
from generators.codex import AstraSettings, ImageSettings
from generators.openrouter import PROCESSOR as OPENROUTER_IMAGEGEN, OpenRouterImageSettings
from generators.studio_mcp import StudioSettings
from generators.studio_operations import SCHEMAS as STUDIO_OPERATIONS
from generators.tripo import TripoSettings
from processors import blender, blender_script, gltf_bundle, meshopt
from processors.local import PROCESSORS as LOCAL_PROCESSORS, Processor
from validators.contract import NATIVE as NATIVE_VALIDATORS, REPORT_PROCESSORS

PROCESSORS = LOCAL_PROCESSORS | {
    name: Processor(generative=True) for name in (OPENROUTER_IMAGEGEN, "tripo.studio", *STUDIO_OPERATIONS)
} | {
    gltf_bundle.PROCESSOR: Processor(
        revision=gltf_bundle.revision, settings=gltf_bundle.Settings, run=gltf_bundle.run,
    ),
    meshopt.PROCESSOR: Processor(
        revision=meshopt.revision, settings=meshopt.MeshoptLodSettings,
        inputs=frozenset({"main"}), run=meshopt.run,
    ),
    blender_script.PROCESSOR: Processor(
        revision=blender_script.revision, settings=blender_script.ScriptSettings,
        run=blender_script.run,
    ),
}
IMAGE_PROCESSORS = {"imagegen", OPENROUTER_IMAGEGEN}
PROVIDER_SETTINGS = {
    "imagegen": ImageSettings, "astra": AstraSettings,
    OPENROUTER_IMAGEGEN: OpenRouterImageSettings,
    "tripo": TripoSettings, "tripo.studio": StudioSettings,
} | STUDIO_OPERATIONS


class ConfigError(ValueError):
    """Invalid workspace configuration."""


def identifier(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", value) or PureWindowsPath(value).is_reserved():
        raise ConfigError(f"invalid identifier {value!r}")
    return value


def asset_id(value: str) -> str:
    for part in value.split("/"):
        identifier(part)
    return value


def relative_parts(value: str) -> list[str]:
    parts = value.split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or part.endswith((".", " "))
            or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
            or PureWindowsPath(part).is_reserved()
        ):
            raise ConfigError(f"unsafe relative path {value!r}")
    return parts


def confined(root: Path, value: str) -> Path:
    path = root.joinpath(*relative_parts(value))
    if not path.resolve().is_relative_to(root.resolve()):
        raise ConfigError(f"path escapes {root}: {value}")
    return path


def json_value(value):
    if isinstance(value, dict):
        return all(type(key) is str and json_value(item) for key, item in value.items())
    if isinstance(value, list):
        return all(json_value(item) for item in value)
    if type(value) is float:
        return math.isfinite(value)
    return type(value) in (str, int, bool, type(None))


def load_yaml(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
        yaml = YAML(typ="safe", pure=True)
        for token in yaml.scan(text):
            if isinstance(token, (AliasToken, AnchorToken, TagToken)):
                raise ConfigError(f"unsupported YAML token on line {token.start_mark.line + 1}")
        data = yaml.load(text)
        if not isinstance(data, dict) or not json_value(data):
            raise ConfigError("expected a mapping with JSON-compatible values and string keys")
        return data
    except (OSError, ValueError, YAMLError, TypeError) as error:
        raise ConfigError(f"{path}: {error}") from error


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @model_validator(mode="before")
    @classmethod
    def strict_version(cls, value):
        if isinstance(value, dict) and "version" in value and "version" in cls.model_fields:
            if type(value["version"]) is not int:
                raise ValueError("version must be an integer")
        return value


class Binding(Model):
    file: str | None = None
    step: str | None = None
    output: str | None = None
    asset: str | None = None

    @model_validator(mode="after")
    def check_form(self):
        keys = self.model_fields_set
        if keys == {"file"} and self.file is not None:
            relative_parts(self.file)
        elif keys in ({"step", "output"}, {"asset", "step", "output"}) and (
            self.step is not None and self.output is not None
            and ("asset" not in keys or self.asset is not None)
        ):
            identifier(self.step)
            identifier(self.output)
            if self.asset is not None:
                asset_id(self.asset)
        else:
            raise ValueError("expected file alone, or step and output with an optional asset")
        return self


Approval = Literal["automatic", "manual"]


class Step(Model):
    uses: str
    outputs: dict[str, str]
    inputs: dict[str, Binding] = Field(default_factory=dict)
    settings: dict = Field(default_factory=dict)
    preset: str | None = None
    approval: Approval | None = None
    checks: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    optional: bool = False

    @model_validator(mode="after")
    def check_contract(self):
        if self.uses not in PROCESSORS:
            raise ValueError(f"unknown processor {self.uses!r}")
        if "main" not in self.outputs:
            raise ValueError("missing main output")
        filenames = set()
        for port, filename in self.outputs.items():
            identifier(port)
            parts = relative_parts(filename)
            output = tuple(part.casefold() for part in parts)
            if any(
                other[:len(output)] == output or output[:len(other)] == other
                for other in filenames
            ):
                raise ValueError(f"conflicting output path {filename!r}")
            filenames.add(output)
        for port in self.inputs:
            identifier(port)
        for name in self.requires:
            identifier(name)
        return self


class Recipe(Model):
    version: Literal[1]
    type: str
    targets: list[str] = Field(min_length=1)
    steps: dict[str, Step]


class Asset(Model):
    version: Literal[1]
    id: str
    type: str
    approval: dict[str, Approval] = Field(default_factory=dict)


class Override(Model):
    file: str | None = None
    generator: str | None = None
    preset: str | None = None
    inputs: dict[str, Binding] = Field(default_factory=dict)
    settings: dict = Field(default_factory=dict)


class Preset(Model):
    version: Literal[1]
    processor: str
    settings: dict


def merge_settings(base: dict, changes: dict) -> dict:
    result = base.copy()
    for key, value in changes.items():
        previous = result.get(key)
        result[key] = (
            merge_settings(previous, value)
            if isinstance(previous, dict) and isinstance(value, dict)
            else value
        )
    return result


@dataclass(frozen=True, order=True)
class Key:
    asset: str
    step: str

    def __str__(self):
        return f"{self.asset}:{self.step}"


@dataclass(frozen=True)
class OutputRef:
    key: Key
    port: str


@dataclass
class Node:
    key: Key
    directory: Path
    processor: str
    inputs: dict[str, Path | OutputRef]
    outputs: dict[str, str]
    requires: tuple[Key, ...]
    settings: dict
    preset: str | None
    approval: Approval
    checks: tuple[str, ...]

    @property
    def dependencies(self) -> set[Key]:
        return set(self.requires) | {
            binding.key for binding in self.inputs.values() if isinstance(binding, OutputRef)
        }


@dataclass
class Graph:
    paths: WorkspacePaths
    targets: dict[str, tuple[Key, ...]]
    nodes: dict[Key, Node]
    order: tuple[Key, ...]

    def scope(self, assets: tuple[str, ...]) -> set[Key]:
        return self.ancestors({key for asset in assets for key in self.targets[asset]})

    def ancestors(self, keys: set[Key]) -> set[Key]:
        pending = list(keys)
        reachable = set()
        while pending:
            key = pending.pop()
            if key not in reachable:
                reachable.add(key)
                pending.extend(self.nodes[key].dependencies)
        return reachable

    def resolve(self, node: Node) -> dict:
        if node.processor in ("source", "alias"):
            return {}
        settings = node.settings["recipe"]
        if node.preset is not None:
            path = confined(
                self.paths.data_root, f"presets/{node.processor}/{identifier(node.preset)}.yaml"
            )
            preset = Preset.model_validate(load_yaml(path))
            if preset.processor != node.processor:
                raise ConfigError(f"{path}: expected preset for {node.processor}")
            settings = merge_settings(settings, preset.settings)
        settings = merge_settings(settings, node.settings["asset"])
        if node.processor in IMAGE_PROCESSORS and "style" in settings:
            style = settings["style"]
            if not isinstance(style, str):
                raise ConfigError("style must name a style definition")
            path = confined(self.paths.data_root, f"art/styles/{identifier(style)}.yaml")
            definition = Style.model_validate(load_yaml(path))
            settings = settings.copy()
            settings["style"] = definition.brief
            for index, reference in enumerate(definition.references):
                confined(path.parent, reference)
                node.inputs[f"style_reference_{index}"] = confined(
                    self.paths.data_root, f"art/styles/{reference}"
                )
        processor = PROCESSORS[node.processor]
        schema = PROVIDER_SETTINGS.get(node.processor) or processor.settings
        if node.processor == "blender.lod" and processor.run is blender.run:
            if Path(node.outputs["main"]).suffix.lower() == ".glb" or "target_triangles" in settings:
                schema = blender.LodSettings
        return schema.model_validate(settings).model_dump() if schema else settings


class Style(Model):
    version: Literal[1]
    brief: str
    references: list[str] = Field(default_factory=list)


def parse_override(raw: dict) -> Override:
    if not isinstance(raw, dict):
        raise ConfigError("expected a mapping for step override")
    fields = Override.model_fields
    data = {key: value for key, value in raw.items() if key in fields}
    settings = data.get("settings", {})
    if not isinstance(settings, dict):
        raise ConfigError("step settings must be a mapping")
    shorthand = {key: value for key, value in raw.items() if key not in fields}
    if shorthand.keys() & settings.keys():
        raise ConfigError("settings declared in both short and long forms")
    data["settings"] = settings | shorthand
    override = Override.model_validate(data)
    if "file" in raw and (set(raw) != {"file"} or override.file is None):
        raise ConfigError("a file override must contain only a file path")
    return override


def compile_asset(paths: WorkspacePaths, file: Path, recipes: dict) -> tuple[Asset, Recipe, dict]:
    raw = load_yaml(file)
    definition = Asset.model_validate({key: value for key, value in raw.items() if key in Asset.model_fields})
    name = asset_id(definition.id)
    if name != file.parent.relative_to(paths.assets_root).as_posix():
        raise ConfigError("asset ID must match its directory")
    recipe_id = identifier(definition.type)
    if recipe_id not in recipes:
        path = confined(paths.data_root, f"recipes/{recipe_id}.yaml")
        try:
            recipe = Recipe.model_validate(load_yaml(path))
            if recipe.type != recipe_id:
                raise ConfigError("recipe type must match its filename")
            for step_name in recipe.steps:
                identifier(step_name)
            if set(recipe.targets) - recipe.steps.keys():
                raise ConfigError("unknown recipe target")
            for step in recipe.steps.values():
                if set(step.requires) - recipe.steps.keys():
                    raise ConfigError("unknown recipe prerequisite")
                for binding in step.inputs.values():
                    if binding.step and binding.asset is None:
                        producer = recipe.steps.get(binding.step)
                        if producer is None or binding.output not in producer.outputs:
                            raise ConfigError(f"unknown source port {binding.step}:{binding.output}")
            recipes[recipe_id] = recipe
        except (ConfigError, ValidationError) as error:
            raise ConfigError(f"{path}: {error}") from error
    recipe = recipes[recipe_id]
    overrides = {key: parse_override(value) for key, value in raw.items() if key not in Asset.model_fields}
    unknown = (overrides.keys() | definition.approval.keys()) - recipe.steps.keys()
    if unknown:
        raise ConfigError(f"unknown steps: {', '.join(sorted(unknown))}")
    return definition, recipe, overrides


def input_path(paths: WorkspacePaths, directory: Path, file: str) -> Path:
    project_path = confined(paths.data_root, file)
    if project_path.is_file():
        return project_path
    asset_path = confined(directory, file)
    return asset_path if asset_path.is_file() else project_path


def compile_node(paths: WorkspacePaths, directory: Path, key: Key, step: Step, override: Override | None, approval) -> Node:
    bindings = step.inputs | (override.inputs if override else {})
    processor = step.uses
    if override and override.generator:
        generator = override.generator
        if generator != processor and not {generator, processor} <= IMAGE_PROCESSORS:
            raise ConfigError(f"incompatible processor {generator!r}")
        processor = generator
    inputs = {}
    for port, binding in bindings.items():
        identifier(port)
        inputs[port] = (
            input_path(paths, directory, binding.file) if binding.file is not None
            else OutputRef(Key(binding.asset or key.asset, binding.step), binding.output)
        )
    if override and override.file is not None:
        if len(step.outputs) != 1:
            raise ConfigError("a file source requires exactly one output")
        processor = "source"
        source = input_path(paths, directory, override.file)
        if "morph_compatible" in step.checks:
            if "main" not in inputs:
                raise ConfigError("a morph source requires a main base input")
            inputs = {"main": inputs["main"], "source": source}
        else:
            inputs = {"main": source}
        approval = "automatic"
    elif step.optional and override is None:
        if set(inputs) != {"main"} or len(step.outputs) != 1:
            raise ConfigError("an optional alias requires a single main input and output")
        processor = "alias"
        approval = "automatic"
    checks = tuple(step.checks)
    if step.uses in REPORT_PROCESSORS and "validation_report" not in checks:
        checks += ("validation_report",)
    return Node(
        key, directory, processor, inputs, step.outputs,
        tuple(Key(key.asset, name) for name in step.requires),
        {"recipe": step.settings, "asset": override.settings if override else {}},
        (override.preset if override and override.preset else step.preset),
        approval or step.approval or ("manual" if PROCESSORS[step.uses].generative else "automatic"),
        () if processor == "alias" else checks,
    )


def load_graph(paths: WorkspacePaths) -> Graph:
    targets = {}
    nodes = {}
    recipes = {}
    for file in sorted(paths.assets_root.rglob("asset.yaml")):
        try:
            confined(paths.data_root, file.relative_to(paths.data_root).as_posix())
            definition, recipe, overrides = compile_asset(paths, file, recipes)
            targets[definition.id] = tuple(Key(definition.id, step) for step in recipe.targets)
            for name, step in recipe.steps.items():
                key = Key(definition.id, name)
                nodes[key] = compile_node(
                    paths, file.parent, key, step, overrides.get(name), definition.approval.get(name)
                )
        except (ConfigError, ValidationError) as error:
            raise ConfigError(f"{file}: {error}") from error
    contracts = {
        name: contract for name, contract in blender.OPERATIONS.items() if PROCESSORS[name].run is blender.run
    } | NATIVE_VALIDATORS
    for node in nodes.values():
        for port, binding in node.inputs.items():
            if isinstance(binding, OutputRef):
                producer = nodes.get(binding.key)
                if producer is None or binding.port not in producer.outputs:
                    raise ConfigError(f"{node.key} input {port}: unknown output {binding.key}:{binding.port}")
        if node.processor.startswith("fixture."):
            required = PROCESSORS[node.processor].inputs
            if set(node.inputs) != required:
                raise ConfigError(f"{node.key}: expected inputs {', '.join(sorted(required)) or '(none)'}")
        if node.processor in contracts:
            _, required, optional, extensions = contracts[node.processor]
            if required - node.inputs.keys() or node.inputs.keys() - (required | optional):
                allowed = ", ".join(sorted(required | optional))
                raise ConfigError(f"{node.key}: expected inputs {', '.join(sorted(required))}; allowed: {allowed}")
            if set(node.outputs) != {"main"} or Path(node.outputs["main"]).suffix.lower() not in extensions:
                raise ConfigError(f"{node.key}: expected a single main output ({', '.join(sorted(extensions))})")
        for filename in node.outputs.values():
            confined(node.directory, f"{node.key.step}/generated/{filename}")
    sorter = TopologicalSorter({key: sorted(nodes[key].dependencies) for key in sorted(nodes)})
    try:
        sorter.prepare()
    except CycleError as error:
        chain = []
        for producer, consumer in zip(error.args[1], error.args[1][1:]):
            ports = [
                f"{binding.port} → {port}" for port, binding in nodes[consumer].inputs.items()
                if isinstance(binding, OutputRef) and binding.key == producer
            ]
            chain.append(f"{producer} → {consumer} ({', '.join(ports) or 'requires'})")
        raise ConfigError("dependency cycle: " + "; ".join(chain)) from error
    ready = list(sorter.get_ready())
    heapq.heapify(ready)
    order = []
    while ready:
        key = heapq.heappop(ready)
        order.append(key)
        sorter.done(key)
        for successor in sorter.get_ready():
            heapq.heappush(ready, successor)
    return Graph(paths, targets, nodes, tuple(order))
