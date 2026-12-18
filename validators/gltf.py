"""Read embedded glTF matrices, skin attributes and animation samplers."""

import json
import math
import struct


IDENTITY = ((1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1))
COMPONENTS = {5120: "b", 5121: "B", 5122: "h", 5123: "H", 5125: "I", 5126: "f"}
WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


def product(a, b):
    return tuple(tuple(sum(x * y for x, y in zip(row, col)) for col in zip(*b)) for row in a)


def columns(values):
    return tuple(tuple(values[col * 4 + row] for col in range(4)) for row in range(4))


def distance(a, b):
    return max(abs(x - y) for row_a, row_b in zip(a, b) for x, y in zip(row_a, row_b))


def transform(translation=(0, 0, 0), rotation=(0, 0, 0, 1), scale=(1, 1, 1)):
    x, y, z, w = rotation
    norm = math.hypot(x, y, z, w)
    if abs(norm - 1) > 0.002 or not all(math.isfinite(v) for v in (*translation, *rotation, *scale)):
        raise ValueError("node transform contains a nonfinite value or a non-unit rotation")
    x, y, z, w = (value / norm for value in rotation)
    rows = (
        (1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w)),
        (2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w)),
        (2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y)),
    )
    return tuple(tuple(value * s for value, s in zip(row, scale)) + (t,)
                 for row, t in zip(rows, translation, strict=True)) + (IDENTITY[3],)


class GLB:
    def __init__(self, path):
        data = path.read_bytes()
        if len(data) < 20:
            raise ValueError("incomplete GLB header")
        magic, version, total, length, kind = struct.unpack_from("<4sIII4s", data)
        end = 20 + length
        if (magic, version, total, kind) != (b"glTF", 2, len(data), b"JSON") or (
            end > total or length % 4 or length > 32 * 1024 * 1024
        ):
            raise ValueError("expected glTF 2.0 binary data")
        self.doc = json.loads(data[20:end])
        if self.doc["asset"]["version"] != "2.0":
            raise ValueError("expected a glTF 2.0 document")
        self.binary = memoryview(b"")
        if end != total:
            if end + 8 > total:
                raise ValueError("incomplete GLB binary chunk")
            size, kind = struct.unpack_from("<I4s", data, end)
            if kind != b"BIN\0" or size % 4 or end + 8 + size != total:
                raise ValueError("invalid GLB binary chunk")
            self.binary = memoryview(data)[end + 8:]
        self.nodes = self.doc.get("nodes", [])
        self.parents = {}
        self.locals = []
        for index, node in enumerate(self.nodes):
            if "matrix" in node and len(node["matrix"]) != 16:
                raise ValueError(f"node {index} needs a 16-component matrix")
            matrix = columns(node["matrix"]) if "matrix" in node else transform(
                node.get("translation", (0, 0, 0)), node.get("rotation", (0, 0, 0, 1)),
                node.get("scale", (1, 1, 1)),
            )
            if not all(math.isfinite(value) for row in matrix for value in row):
                raise ValueError(f"node {index} has a nonfinite matrix")
            self.locals.append(matrix)
            for child in node.get("children", []):
                self.node(child)
                if child in self.parents:
                    raise ValueError(f"node {child} has multiple parents")
                self.parents[child] = index
        self.worlds = self.world_matrices(self.locals)

    def node(self, index):
        return self.at(self.nodes, index)

    @staticmethod
    def at(items, index):
        if type(index) is not int or index < 0:
            raise ValueError(f"invalid glTF index {index!r}")
        return items[index]

    def world_matrices(self, locals_):
        worlds = {}
        for index in range(len(self.nodes)):
            unresolved = []
            seen = set()
            next_index = index
            while next_index is not None and next_index not in worlds:
                if next_index in seen:
                    raise ValueError(f"node {index} has a hierarchy cycle")
                seen.add(next_index)
                unresolved.append(next_index)
                next_index = self.parents.get(next_index)
            parent_world = worlds.get(next_index, IDENTITY)
            for item in reversed(unresolved):
                parent_world = product(parent_world, locals_[item])
                if not all(math.isfinite(value) for row in parent_world for value in row):
                    raise ValueError(f"node {item} produces a nonfinite world transform")
                worlds[item] = parent_world
        return worlds

    def nearest_parent(self, index, allowed):
        parent = self.parents.get(index)
        while parent is not None and parent not in allowed:
            parent = self.parents.get(parent)
        return parent

    def skeleton(self, joints):
        by_name = {}
        for index in joints:
            name = self.node(index).get("name")
            if not name or name in by_name:
                raise ValueError("skin joints must have unique nonempty names")
            by_name[name] = index
        return by_name

    def skin_joints(self):
        return {joint for skin in self.doc.get("skins", []) for joint in skin["joints"]}

    def elements(self, view_index, offset, count, component, width, *, strided=False):
        view = self.at(self.doc["bufferViews"], view_index)
        buffer = self.at(self.doc["buffers"], view["buffer"])
        if view["buffer"] != 0 or "uri" in buffer:
            raise ValueError("validation requires embedded GLB buffers")
        layout = struct.Struct("<" + COMPONENTS[component] * width)
        stride = view.get("byteStride", layout.size) if strided else layout.size
        start = view.get("byteOffset", 0)
        end = start + view["byteLength"]
        if start < 0 or offset < 0 or count < 0 or stride < layout.size or (
            end > min(buffer["byteLength"], len(self.binary)) or
            start + offset + (stride * (count - 1) + layout.size if count else 0) > end
        ):
            raise ValueError("accessor exceeds its embedded buffer view")
        return [layout.unpack_from(self.binary, start + offset + i * stride) for i in range(count)]

    def accessor(self, index, expected_type, allowed_components):
        accessor = self.at(self.doc["accessors"], index)
        component = accessor["componentType"]
        count = accessor["count"]
        if accessor["type"] != expected_type or component not in allowed_components or type(count) is not int or count < 1:
            raise ValueError(f"accessor {index} has unexpected type, count or components")
        width = WIDTHS[expected_type]
        if "bufferView" in accessor:
            values = self.elements(accessor["bufferView"], accessor.get("byteOffset", 0), count, component, width, strided=True)
        else:
            values = [(0,) * width] * count
        if sparse := accessor.get("sparse"):
            indices, replacements = sparse["indices"], sparse["values"]
            if indices["componentType"] not in (5121, 5123, 5125) or not 1 <= sparse["count"] <= count:
                raise ValueError(f"accessor {index} has invalid sparse indices")
            offsets = self.elements(indices["bufferView"], indices.get("byteOffset", 0), sparse["count"],
                                    indices["componentType"], 1)
            patches = self.elements(replacements["bufferView"], replacements.get("byteOffset", 0),
                                     sparse["count"], component, width)
            last = -1
            for (position,), row in zip(offsets, patches):
                if not last < position < count:
                    raise ValueError(f"accessor {index} sparse indices are unordered or out of range")
                values[position] = row
                last = position
        if component in (5121, 5123) and accessor.get("normalized"):
            numerator = {5121: 255, 5123: 65535}[component]
            values = [tuple(value / numerator for value in row) for row in values]
        if not all(math.isfinite(value) for row in values for value in row):
            raise ValueError(f"accessor {index} contains nonfinite data")
        return values


def animations(model):
    used_names = set()
    for animation in model.doc.get("animations", []):
        name = animation.get("name")
        if not name or name in used_names:
            raise ValueError("animations must have unique nonempty names")
        used_names.add(name)
        tracks = {}
        for channel in animation["channels"]:
            target = channel["target"]
            index, path = target["node"], target["path"]
            node = model.node(index)
            sampler = model.at(animation["samplers"], channel["sampler"])
            interpolation = sampler.get("interpolation", "LINEAR")
            if (index, path) in tracks or interpolation not in {"STEP", "LINEAR", "CUBICSPLINE"}:
                raise ValueError(f"{name}: duplicate channel or invalid interpolation")
            if path not in {"translation", "rotation", "scale"} or "matrix" in node:
                raise ValueError(f"{name}: unsupported channel {path} on {node.get('name', index)}")
            times = [time for (time,) in model.accessor(sampler["input"], "SCALAR", {5126})]
            width = "VEC4" if path == "rotation" else "VEC3"
            values = model.accessor(sampler["output"], width, {5126})
            factor = 3 if interpolation == "CUBICSPLINE" else 1
            if times[0] < 0 or any(a >= b for a, b in zip(times, times[1:])) or len(values) != len(times) * factor:
                raise ValueError(f"{name}: invalid key times or keyframe count")
            if path == "rotation" and any(abs(math.hypot(*row) - 1) > 0.002 for row in values[factor // 2::factor]):
                raise ValueError(f"{name}: rotation keys must be unit quaternions")
            tracks[index, path] = (times, values, interpolation)
        if not tracks:
            raise ValueError(f"{name}: clip has no animation channels")
        yield name, tracks
