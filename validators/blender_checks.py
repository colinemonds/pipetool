"""Geometry validation entrypoint executed in Blender."""

from bisect import bisect_right
from collections import Counter
import json
import math
from pathlib import Path
import sys

import bmesh
import bpy
from mathutils import Matrix, Quaternion, Vector
from mathutils.bvhtree import BVHTree
import numpy as np

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parents[1] / "processors"))
from blender_export import load_model, require_self_contained
from blender_process import meshes, topology
from validators.gltf import GLB, animations, transform
from validators.report import Report


def load(path):
    objects = load_model(path, primary=True)
    require_self_contained()
    bpy.context.view_layer.update()
    return objects


def triangles(obj):
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    mesh = evaluated.to_mesh()
    try:
        mesh.calc_loop_triangles()
        points = [evaluated.matrix_world @ vertex.co for vertex in mesh.vertices]
        faces = [tuple(face.vertices) for face in mesh.loop_triangles]
        return points, faces
    finally:
        evaluated.to_mesh_clear()


def inspect_geometry(objects, subject, report):
    points = []
    count = 0
    invalid = 0
    for obj in meshes(objects):
        vertices, faces = triangles(obj)
        if not all(math.isfinite(value) for point in vertices for value in point):
            report.error("nonfinite_geometry", subject, f"Mesh {obj.name} has nonfinite coordinates")
            continue
        count += len(faces)
        for a, b, c in faces:
            if (vertices[b] - vertices[a]).cross(vertices[c] - vertices[a]).length_squared <= 1e-24:
                invalid += 1
        points.extend(vertices)
    if not count:
        report.error("missing_geometry", subject, "No mesh triangles were found")
    if invalid:
        report.error("degenerate_triangles", subject, f"{invalid} triangles have negligible or zero area")
    return points, count


def hull_planes(objects, report):
    hull = bmesh.new()
    try:
        for obj in meshes(objects):
            points, faces = triangles(obj)
            if not all(math.isfinite(value) for point in points for value in point):
                raise ValueError("Collision has nonfinite coordinates")
            vertices = [hull.verts.new(point) for point in points]
            for face in faces:
                hull.faces.new([vertices[index] for index in face])
        bmesh.ops.remove_doubles(hull, verts=list(hull.verts), dist=1e-6)
        if not hull.faces or any(not edge.is_manifold for edge in hull.edges):
            report.error("collision_manifold", "collision", "Collision needs a closed manifold hull")
            return None, None
        bmesh.ops.recalc_face_normals(hull, faces=list(hull.faces))
        hull.normal_update()
        if hull.calc_volume() <= 1e-12:
            report.error("collision_volume", "collision", "Collision hull has negligible or zero volume")
            return None, None
        positions = np.asarray([tuple(vertex.co) for vertex in hull.verts], dtype=np.float64)
        center = positions.mean(axis=0)
        normals, offsets = [], []
        for face in hull.faces:
            normal = np.asarray(tuple(face.normal), dtype=np.float64)
            point = np.asarray(tuple(face.verts[0].co), dtype=np.float64)
            if (center - point) @ normal > 0:
                normal = -normal
            normals.append(normal)
            offsets.append(point @ normal)
        return (np.asarray(normals), np.asarray(offsets)), positions
    finally:
        hull.free()


def outside(points, planes, tolerance):
    normals, offsets = planes
    points = np.asarray(points, dtype=np.float64)
    result = np.zeros(len(points), dtype=bool)
    for start in range(0, len(points), 2048):
        batch = points[start:start + 2048]
        for first in range(0, len(normals), 256):
            last = first + 256
            projected = batch @ normals[first:last].T
            result[start:start + len(batch)] |= (projected > offsets[first:last] + tolerance).any(axis=1)
    return int(result.sum())


def weapon(sources, settings, report):
    model = load(sources["main"])
    points, count = inspect_geometry(model, "main", report)
    report.metrics["triangles"] = count
    if bpy.context.scene.unit_settings.scale_length != 1:
        report.error("weapon_units", "main", "Use one Blender unit per meter before export")
    if points:
        length = max(max(p[i] for p in points) - min(p[i] for p in points) for i in range(3))
        report.metrics["length_m"] = length
        if settings["length"] is not None and abs(length - settings["length"]) > settings["length_tolerance"]:
            report.error("weapon_length", "main", f"Longest dimension {length:.5g} m differs from the expected length")
    if settings["max_triangles"] is not None and count > settings["max_triangles"]:
        report.error("triangle_budget", "main", f"{count} triangles exceed the configured budget")
    grips = [obj for obj in model if obj.type == "EMPTY" and obj.name.casefold() == "grip"]
    if len(grips) > 1 or (not grips and settings["require_grip"]):
        report.error("missing_grip", "main", "Expected one Empty named grip")
    elif grips and grips[0].matrix_world.translation.length > settings["grip_tolerance"]:
        report.error("grip_pivot", "main", "The grip marker lies outside the allowed distance from the export origin")
    material_names = {slot.material.name for obj in meshes(model) for slot in obj.material_slots if slot.material}
    if settings["require_materials"] and any(
        not obj.material_slots or any(slot.material is None for slot in obj.material_slots) for obj in meshes(model)
    ):
        report.error("missing_material", "main", "Every render mesh needs assigned materials")
    lod = load(sources["lod"])
    groups = sorted(
        ((int(obj.name[3:]), obj) for obj in lod
         if obj.type == "EMPTY" and obj.parent is None and obj.name.startswith("LOD") and obj.name[3:].isdigit()),
        key=lambda entry: entry[0],
    )
    budgets = settings["lod_levels"]
    if not groups or [level for level, _ in groups] != list(range(1, len(groups) + 1)) or (
        budgets is not None and len(budgets) != len(groups)
    ):
        report.error("lod_groups", "lod", "Expected consecutive LOD1, LOD2, ... groups matching the configured levels")
    grouped = {child for _, group in groups for child in group.children_recursive}
    if any(obj not in grouped for obj in meshes(lod)):
        report.error("ungrouped_lod", "lod", "All LOD meshes must belong to a level")
    lod_counts = {}
    previous = count
    for position, (_, group) in enumerate(groups):
        _, triangles_at_level = inspect_geometry(group.children_recursive, group.name, report)
        budget = budgets[position] if budgets is not None and position < len(budgets) else group.get("triangle_budget")
        lod_counts[group.name] = triangles_at_level
        if triangles_at_level > previous or (type(budget) is int and triangles_at_level > budget):
            report.error("lod_budget", group.name, f"{triangles_at_level} triangles exceed the level budget or previous level")
        previous = triangles_at_level
    report.metrics["lod_triangles"] = lod_counts
    material_names.update(slot.material.name for obj in meshes(lod) for slot in obj.material_slots if slot.material)
    with bpy.data.libraries.load(str(sources["materials"]), link=False) as (available, loaded):
        missing = sorted(material_names - set(available.materials))
        loaded.materials = sorted(material_names & set(available.materials))
    require_self_contained()
    if missing:
        report.error("material_library", "materials", f"Missing material definitions: {', '.join(missing)}")
    collision = load(sources["collision"])
    planes, positions = hull_planes(collision, report)
    if planes is not None:
        tolerance = settings["collision_tolerance"]
        if outside(positions, planes, tolerance):
            report.error("collision_convexity", "collision", "Collision vertices lie outside their hull face planes")
        if points and (uncovered := outside(points, planes, tolerance)):
            report.error("collision_coverage", "collision", f"{uncovered} render vertices lie outside the collision hull")


def morph(sources, settings, report):
    base = {obj.name: topology(obj.data) for obj in meshes(load(sources["main"]))}
    variant = meshes(load(sources["variant"]))
    names = {obj.name for obj in variant}
    if not base or names != base.keys():
        missing, extra = sorted(base.keys() - names), sorted(names - base.keys())
        report.error("morph_meshes", "variant", f"Mesh names differ from the base (missing {missing}, extra {extra})")
    report.metrics["meshes"] = len(variant)
    for obj in variant:
        if obj.name in base and topology(obj.data) != base[obj.name]:
            report.error("morph_topology", obj.name, "Polygon indices or vertex count differ from the base")
        if not all(math.isfinite(value) for vertex in obj.data.vertices for value in vertex.co):
            report.error("morph_coordinates", obj.name, "Morph mesh has nonfinite vertex coordinates")


def quaternion(values):
    return Quaternion((values[3], *values[:3]))


def sample(track, time, path):
    times, values, interpolation = track
    key = max(0, bisect_right(times, time) - 1)
    stride = 3 if interpolation == "CUBICSPLINE" else 1
    row = key * stride + stride // 2
    if time <= times[0] or key == len(times) - 1 or interpolation == "STEP":
        return values[row]
    span = times[key + 1] - times[key]
    fraction = (time - times[key]) / span
    if interpolation == "CUBICSPLINE":
        t2, t3 = fraction ** 2, fraction ** 3
        value = tuple((2*t3 - 3*t2 + 1)*a + (t3 - 2*t2 + fraction)*span*outgoing +
                      (-2*t3 + 3*t2)*b + (t3 - t2)*span*incoming
                      for a, outgoing, incoming, b in zip(*values[row:row+4]))
    elif path == "rotation":
        q = quaternion(values[row]).slerp(quaternion(values[row + 1]), fraction)
        return (q.x, q.y, q.z, q.w)
    else:
        return tuple(a + (b - a) * fraction for a, b in zip(values[row], values[row + 1]))
    if path == "rotation":
        q = quaternion(value).normalized()
        return (q.x, q.y, q.z, q.w)
    return value


def pose(rig, clips, mapping, tracks, time, bind_inverse):
    locals_ = clips.locals.copy()
    changed = {}
    for (index, path), track in tracks.items():
        changed.setdefault(index, {})[path] = sample(track, time, path)
    for index, values in changed.items():
        locals_[index] = transform(
            values.get("translation", clips.node(index).get("translation", (0, 0, 0))),
            values.get("rotation", clips.node(index).get("rotation", (0, 0, 0, 1))),
            values.get("scale", clips.node(index).get("scale", (1, 1, 1))),
        )
    worlds = clips.world_matrices(locals_)
    to_armature = rig.matrix_world.inverted() @ Matrix.Rotation(math.pi / 2, 4, "X")
    from_armature = to_armature.inverted()
    matrices = {
        name: to_armature @ Matrix(worlds[index]) @ bind_inverse[name] @ from_armature @ rig.data.bones[name].matrix_local
        for name, index in mapping.items()
    }

    def apply(bone, parent_matrix=None):
        current = matrices.get(bone.name)
        if current is None:
            current = (parent_matrix @ bone.parent.bone.matrix_local.inverted() @ bone.bone.matrix_local
                       if parent_matrix is not None else bone.bone.matrix_local)
        parents = {"parent_matrix": parent_matrix, "parent_matrix_local": bone.parent.bone.matrix_local} if bone.parent else {}
        bone.matrix_basis = bone.bone.convert_local_to_pose(current, bone.bone.matrix_local, invert=True, **parents)
        for child in bone.children:
            apply(child, current)

    for bone in rig.pose.bones:
        if bone.parent is None:
            apply(bone)
    bpy.context.view_layer.update()


def collision_tree(obj, *, body=False):
    points, faces = triangles(obj)
    if not faces or not all(math.isfinite(value) for point in points for value in point):
        raise ValueError(f"{obj.name}: fit evaluation needs finite mesh triangles")
    orientation = 0
    if body:
        # Render seams can duplicate vertices at exactly the same position.
        unique = {tuple(point): index for index, point in enumerate(points)}
        indices = [unique[tuple(point)] for point in points]
        edges = Counter((indices[a], indices[b]) for x, y, z in faces for a, b in ((x, y), (y, z), (z, x)))
        if all(count == 1 and a != b and edges[b, a] == 1 for (a, b), count in edges.items()):
            volume = sum(points[a].dot(points[b].cross(points[c])) for a, b, c in faces)
            if abs(volume) > 1e-12:
                orientation = 1 if volume > 0 else -1
    return points, BVHTree.FromPolygons(points, faces, all_triangles=True), orientation


def fit_sample(body, armor, threshold):
    body_trees = [collision_tree(obj, body=True) for obj in body]
    armor_trees = [collision_tree(obj) for obj in armor]
    intersects = False
    clearance = math.inf
    for armor_points, armor_tree, _ in armor_trees:
        for body_points, body_tree, orientation in body_trees:
            if armor_tree.overlap(body_tree):
                intersects = True
            elif orientation:
                for point in armor_points:
                    nearest, normal, _, _ = body_tree.find_nearest(point)
                    if (point - nearest).dot(normal) * orientation < -1e-5:
                        intersects = True
                        break
            if threshold:
                for points, tree in ((armor_points, body_tree), (body_points, armor_tree)):
                    for point in points:
                        _, _, _, distance = tree.find_nearest(point, threshold)
                        if distance is not None:
                            clearance = min(clearance, distance)
    return intersects, clearance


def fit(sources, settings, report):
    objects = load(sources["main"])
    rigs = [obj for obj in objects if obj.type == "ARMATURE"]
    if len(rigs) != 1:
        raise ValueError("Fit validation requires exactly one character armature")
    rig = rigs[0]
    if bpy.context.scene.unit_settings.scale_length != 1:
        raise ValueError("Fit clearance requires one Blender unit per meter")
    geometry = {obj.name: obj for obj in meshes(objects)}
    authored = settings["armor_objects"]
    armor_names = set(authored) if authored is not None else {
        name for name, obj in geometry.items() if obj.get("pipetool_role") == "armor"
    }
    if missing := sorted(armor_names - geometry.keys()):
        raise ValueError(f"Unknown armor objects: {', '.join(missing)}")
    if settings["require_armor"] and not armor_names:
        report.error("missing_armor", "main", "No armor was identified for fit validation")
    armor = [obj for name, obj in geometry.items() if name in armor_names]
    body = [obj for name, obj in geometry.items() if name not in armor_names]
    if not body:
        raise ValueError("Fit validation requires character body geometry")
    if not any(mod.type == "ARMATURE" and mod.object == rig for obj in body for mod in obj.modifiers):
        report.error("body_binding", "main", "No body mesh is skinned to the character armature")
    for obj in armor:
        if not any(mod.type == "ARMATURE" and mod.object == rig for mod in obj.modifiers):
            report.error("armor_binding", obj.name, "Armor is not skinned to the character armature")
    clips = GLB(sources["clips"])
    bones = set(rig.data.bones.keys())
    joints = clips.skin_joints()
    mapping = clips.skeleton(
        index for index, node in enumerate(clips.nodes) if (not joints or index in joints) and node.get("name") in bones
    )
    if not mapping:
        raise ValueError("The animation file has no joints matching the character armature")
    bind_inverse = {name: Matrix(clips.worlds[index]).inverted() for name, index in mapping.items()}
    targets = set(mapping.values())
    for name, index in sorted(mapping.items()):
        parent = clips.nearest_parent(index, targets)
        expected = rig.data.bones[name].parent
        actual = None if parent is None else clips.node(parent).get("name")
        if actual != (expected.name if expected else None):
            report.error("fit_joint_parent", name, "Clip and character armature have different parent bones")
    rig.animation_data_clear()
    report.metrics["armor_objects"] = sorted(armor_names)
    report.metrics["samples"] = {}
    for name, tracks in animations(clips):
        if any(index not in targets for index, _ in tracks):
            report.error("fit_animation_target", name, "The clip targets joints missing from the character armature")
            continue
        end = max(times[-1] for times, _, _ in tracks.values())
        count = settings["samples_per_clip"] if end else 1
        report.metrics["samples"][name] = count
        if not armor:
            continue
        for index in range(count):
            time = end * index / max(count - 1, 1)
            pose(rig, clips, mapping, tracks, time, bind_inverse)
            intersects, clearance = fit_sample(body, armor, settings["min_clearance"])
            if intersects:
                report.error("armor_intersection", name, f"Armor intersects the body at {time:.4g} s")
            elif clearance < settings["min_clearance"]:
                report.error("armor_clearance", name, f"Sampled armor clearance is {clearance:.4g} m at {time:.4g} s")
    if not report.metrics["samples"] and not report.findings:
        report.error("missing_animation", "clips", "The clip file has no animations")


OPERATIONS = {
    "validate.weapon": weapon, "validate.fit": fit, "morph_compatible": morph,
}


if __name__ == "__main__":
    operation, sources_json, settings_json, output = sys.argv[sys.argv.index("--") + 1:]
    report = Report(operation)
    try:
        OPERATIONS[operation](
            {port: Path(path) for port, path in json.loads(sources_json).items()}, json.loads(settings_json), report,
        )
    except (ValueError, KeyError, IndexError, TypeError, RuntimeError) as error:
        report.error("invalid_input", "inputs", str(error))
    report.write(output)
