"""Recipe settings and input contracts for production validation."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


Positive = Annotated[float, Field(gt=0)]
Nonnegative = Annotated[float, Field(ge=0)]
TriangleCount = Annotated[int, Field(gt=0)]


class WeaponSettings(Settings):
    length: Positive | None = None
    length_tolerance: Nonnegative = 0.02
    max_triangles: TriangleCount | None = None
    lod_levels: list[TriangleCount] | None = Field(default=None, min_length=1)
    require_grip: bool = True
    grip_tolerance: Nonnegative = 0.01
    collision_tolerance: Nonnegative = 0.002
    require_materials: bool = False


class SkeletonSettings(Settings):
    rest_tolerance: Nonnegative = 0.001
    bind_tolerance: Nonnegative = 0.002
    weight_tolerance: Nonnegative = 0.01
    allow_extra_joints: bool = False


class AnimationSettings(Settings):
    required_clips: list[str] = Field(default_factory=list)
    min_duration: Nonnegative = 0
    max_duration: Positive | None = None
    rest_tolerance: Nonnegative = 0.01

    @model_validator(mode="after")
    def duration_range(self):
        if self.max_duration is not None and self.max_duration < self.min_duration:
            raise ValueError("max_duration must be at least min_duration")
        return self


class FitSettings(Settings):
    samples_per_clip: int = Field(default=5, ge=2, le=60)
    min_clearance: Nonnegative = 0
    armor_objects: list[str] | None = None
    require_armor: bool = False


class Joint(Settings):
    parent: str | None
    matrix: list[float] | None = Field(default=None, min_length=16, max_length=16)


class SkeletonDefinition(Settings):
    version: Literal[1]
    units: Literal["meters"] = "meters"
    up_axis: Literal["Y"] = "Y"
    joints: dict[str, Joint] = Field(min_length=1)

    @model_validator(mode="after")
    def hierarchy(self):
        for name in self.joints:
            seen = set()
            parent = name
            while parent is not None:
                if parent in seen or parent not in self.joints:
                    raise ValueError(f"joint {name!r} has a missing parent or a hierarchy cycle")
                seen.add(parent)
                parent = self.joints[parent].parent
        return self


NATIVE = {
    "validate.skeleton": (SkeletonSettings, {"main", "skeleton"}, set(), {".json"}),
    "validate.animation": (AnimationSettings, {"main", "clips"}, set(), {".json"}),
}
BLENDER = {
    "validate.weapon": (WeaponSettings, {"main", "lod", "collision", "materials"}, set(), {".json"}),
    "validate.fit": (FitSettings, {"main", "clips"}, set(), {".json"}),
}
REPORT_PROCESSORS = NATIVE | BLENDER
