"""Asset operations executed in Blender, using Blender units and scene data."""

import json
import math
from pathlib import Path
import struct
import sys

import bmesh
import bpy
from mathutils import Matrix, Vector

sys.path.insert(0, str(Path(__file__).parent))
from blender_export import load_model, require_self_contained, save_glb


def meshes(objects):
    widgets = {
        bone.custom_shape for obj in objects if obj.type == "ARMATURE"
        for bone in obj.pose.bones if bone.custom_shape is not None
    }
    return [obj for obj in objects if obj.type == "MESH" and obj.data.polygons and obj not in widgets]


def save_blend(output):
    if bpy.ops.wm.save_as_mainfile(filepath=output, compress=False) != {"FINISHED"}:
        raise RuntimeError("Could not save Blender scene")


def world_bounds(points):
    return (
        Vector(tuple(min(point[axis] for point in points) for axis in range(3))),
        Vector(tuple(max(point[axis] for point in points) for axis in range(3))),
    )


def mesh_bounds(objects):
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    points = []
    for obj in objects:
        evaluated = obj.evaluated_get(depsgraph)
        points.extend(evaluated.matrix_world @ Vector(corner) for corner in evaluated.bound_box)
    return world_bounds(points)


def clean_mesh(obj, merge_distance):
    # Topology edits would invalidate vertex order on rigged or morphed inputs.
    if obj.data.shape_keys or obj.vertex_groups:
        if merge_distance:
            raise ValueError(f"Cannot merge vertices on skinned or morphed mesh {obj.name}")
        return
    mesh = bmesh.new()
    try:
        mesh.from_mesh(obj.data)
        loose = [vert for vert in mesh.verts if not vert.link_faces]
        loose_edges = [edge for edge in mesh.edges if not edge.link_faces]
        if loose_edges:
            bmesh.ops.delete(mesh, geom=loose_edges, context="EDGES_FACES")
        if loose:
            bmesh.ops.delete(mesh, geom=[vert for vert in loose if vert.is_valid], context="VERTS")
        if merge_distance:
            bmesh.ops.remove_doubles(mesh, verts=list(mesh.verts), dist=merge_distance)
        if loose or loose_edges or merge_distance:
            if obj.data.users > 1:
                obj.data = obj.data.copy()
            mesh.to_mesh(obj.data)
    finally:
        mesh.free()


def cleanup(objects, sources, settings, output):
    for obj in meshes(objects):
        clean_mesh(obj, settings["merge_distance"])
    geometry = meshes(objects)
    if not geometry:
        raise ValueError("Cleanup removed all mesh faces")
    low, high = mesh_bounds(geometry)
    scene = bpy.context.scene
    scale = scene.unit_settings.scale_length
    if settings["length"] is not None:
        extent = max(high - low)
        if extent <= 0:
            raise ValueError("Cannot resize a zero-size model")
        scale = settings["length"] / extent
    origin = Vector((0, 0, 0))
    if settings["pivot"] == "center":
        origin = (low + high) / 2
    elif settings["pivot"] == "grip":
        grips = [obj for obj in objects if obj.type == "EMPTY" and obj.name.casefold() == "grip"]
        if len(grips) != 1:
            raise ValueError("pivot: grip needs one Empty named grip")
        origin = grips[0].matrix_world.translation.copy()
    transform = Matrix.Scale(scale, 4) @ Matrix.Translation(-origin)
    for obj in objects:
        if obj.parent is None:
            obj.matrix_world = transform @ obj.matrix_world
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.scale_length = 1
    if Path(output).suffix == ".glb":
        save_glb(output)
    else:
        save_blend(output)


def triangle_count(mesh):
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def static_models(objects):
    for obj in meshes(objects):
        if obj.data.shape_keys or any(mod.type == "ARMATURE" for mod in obj.modifiers):
            raise ValueError(f"Static mesh processing cannot bake skinned or morphed mesh {obj.name}")


def lod(objects, sources, settings, output):
    static_models(objects)
    scene = bpy.context.scene
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = []
    for obj in sorted(meshes(objects), key=lambda item: item.name):
        source = obj.evaluated_get(depsgraph)
        mesh = bpy.data.meshes.new_from_object(source)
        evaluated.append((obj.name, source.matrix_world.copy(), mesh, triangle_count(mesh)))
    total = sum(entry[3] for entry in evaluated)
    if not total:
        raise ValueError("LOD source has no evaluated triangles")
    for index, budget in enumerate(settings["levels"], start=1):
        root = bpy.data.objects.new(f"LOD{index}", None)
        root["triangle_budget"] = budget
        scene.collection.objects.link(root)
        count = 0
        for name, matrix, mesh, _ in evaluated:
            item = bpy.data.objects.new(f"LOD{index}_{name}", mesh.copy())
            scene.collection.objects.link(item)
            item.parent = root
            item.matrix_world = matrix
            if total > budget:
                modifier = item.modifiers.new("Decimate", "DECIMATE")
                modifier.ratio = budget / total
                modifier.use_collapse_triangulate = True
                with bpy.context.temp_override(object=item):
                    if bpy.ops.object.modifier_apply(modifier=modifier.name) != {"FINISHED"}:
                        raise RuntimeError(f"Could not decimate {name}")
            count += triangle_count(item.data)
        if count > budget or not count:
            raise ValueError(f"LOD{index} produced {count} triangles for a budget of {budget}")
    for obj in objects:
        bpy.data.objects.remove(obj, do_unlink=True)
    # Keep one scene so the export processor can append this file as an LOD companion.
    for other in list(bpy.data.scenes):
        if other != scene:
            bpy.data.scenes.remove(other)
    save_blend(output)


def collision(objects, sources, settings, output):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    hull = bmesh.new()
    try:
        for obj in meshes(objects):
            source = obj.evaluated_get(depsgraph)
            for vert in source.data.vertices:
                hull.verts.new(source.matrix_world @ vert.co)
        if len(hull.verts) < 4:
            raise ValueError("Convex collision requires at least four points")
        bmesh.ops.remove_doubles(hull, verts=list(hull.verts), dist=0.000001)
        result = bmesh.ops.convex_hull(hull, input=list(hull.verts), use_existing_faces=False)
        unused = [vert for vert in result["geom_unused"] + result["geom_interior"]
                  if isinstance(vert, bmesh.types.BMVert)]
        bmesh.ops.delete(hull, geom=list(dict.fromkeys(unused)), context="VERTS")
        if not hull.faces or hull.calc_volume() <= 0:
            raise ValueError("Convex collision requires non-coplanar geometry")
        mesh = bpy.data.meshes.new("Collision")
        hull.to_mesh(mesh)
    finally:
        hull.free()
    for obj in objects:
        bpy.data.objects.remove(obj, do_unlink=True)
    item = bpy.data.objects.new("Collision", mesh)
    bpy.context.scene.collection.objects.link(item)
    save_glb(output, animations=False)


def materials(objects, sources, settings, output):
    selected = {
        slot.material for obj in meshes(objects)
        for slot in obj.material_slots if slot.material is not None
    }
    for material in sorted(selected, key=lambda item: item.name):
        for field in ("roughness", "metallic"):
            value = settings[field]
            if value is None:
                continue
            setattr(material, field, value)
            if material.use_nodes and material.node_tree is not None:
                for node in material.node_tree.nodes:
                    if node.type == "BSDF_PRINCIPLED":
                        socket = node.inputs[field.title()]
                        for link in list(socket.links):
                            material.node_tree.links.remove(link)
                        socket.default_value = value
    # A materials-free mesh still produces a valid, empty material library.
    bpy.data.libraries.write(output, selected, fake_user=True)


def topology(mesh):
    return len(mesh.vertices), [tuple(face.vertices) for face in mesh.polygons]


def attach_armor(objects, rig):
    scene = bpy.context.scene
    bones = set(rig.data.bones.keys())
    armor_meshes = meshes(objects)
    if not armor_meshes:
        raise ValueError("Armor has no mesh faces")
    for obj in objects:
        if obj.name not in scene.objects:
            scene.collection.objects.link(obj)
    bpy.context.view_layer.update()
    for obj in armor_meshes:
        modifiers = [mod for mod in obj.modifiers if mod.type == "ARMATURE"]
        groups = {group.index: group.name for group in obj.vertex_groups}
        if len(modifiers) > 1 or any(
            not any(weight.weight > 0 and groups[weight.group] in bones for weight in vertex.groups)
            or any(weight.weight > 0 and groups[weight.group] not in bones for weight in vertex.groups)
            for vertex in obj.data.vertices
        ):
            raise ValueError(f"Armor {obj.name} must be weighted to the base rig's bones")
        if modifiers and modifiers[0].object is not None:
            source_rig = modifiers[0].object
            for name in set(groups.values()) & bones:
                source_bone = source_rig.data.bones.get(name)
                base_rest = rig.matrix_world @ rig.data.bones[name].matrix_local
                if source_bone is None:
                    raise ValueError(f"Armor {obj.name} has no bind bone {name}")
                source_rest = source_rig.matrix_world @ source_bone.matrix_local
                if any(abs(a - b) > 0.0001 for row_a, row_b in zip(source_rest, base_rest)
                       for a, b in zip(row_a, row_b)):
                    raise ValueError(f"Armor {obj.name} has a different rest transform for {name}")
        world = obj.matrix_world.copy()
        obj.parent = rig
        obj.matrix_world = world
        modifier = modifiers[0] if modifiers else obj.modifiers.new("Armature", "ARMATURE")
        modifier.object = rig
        obj["pipetool_role"] = "armor"
    for obj in objects:
        if obj not in armor_meshes:
            bpy.data.objects.remove(obj, do_unlink=True)


def character(objects, sources, settings, output):
    scene = bpy.context.scene
    rigs = [obj for obj in objects if obj.type == "ARMATURE"]
    if len(rigs) != 1:
        raise ValueError("Character assembly requires exactly one base armature")
    base = {obj.name: obj for obj in meshes(objects)}
    for port, key in (("body", "muscularity"), ("face", "jaw_width")):
        with bpy.data.libraries.load(sources[port], link=False) as (available, loaded):
            names = available.objects
            loaded.objects = names.copy()
        variants = loaded.objects
        geometry = set(meshes(variants))
        variant_meshes = {name: obj for name, obj in zip(names, variants) if obj in geometry}
        if variant_meshes.keys() != base.keys():
            missing = sorted(base.keys() - variant_meshes.keys())
            extra = sorted(variant_meshes.keys() - base.keys())
            raise ValueError(f"{port} mesh names differ from the base rig (missing {missing}, extra {extra})")
        for obj in variants:
            scene.collection.objects.link(obj)
        bpy.context.view_layer.update()
        for name, master in base.items():
            variant = variant_meshes[name]
            if topology(master.data) != topology(variant.data):
                raise ValueError(f"{port} changes mesh topology or vertex order for {name}")
            if master.data.users > 1:
                master.data = master.data.copy()
            if master.data.shape_keys is None:
                master.shape_key_add(name="Basis", from_mix=False)
            if key in master.data.shape_keys.key_blocks:
                raise ValueError(f"Base mesh {name} already contains the shape key {key}")
            shape = master.shape_key_add(name=key, from_mix=False)
            transform = master.matrix_world.inverted() @ variant.matrix_world
            source_key = variant.data.shape_keys.key_blocks.get(key) if variant.data.shape_keys else None
            coordinates = source_key.data if source_key is not None else variant.data.vertices
            for point, vertex in zip(shape.data, coordinates):
                point.co = transform @ vertex.co
            shape.value = settings[key]
        for obj in variants:
            bpy.data.objects.remove(obj, do_unlink=True)
    if "armor" in sources:
        attach_armor(load_model(Path(sources["armor"])), rigs[0])
    for other in list(bpy.data.scenes):
        if other != scene:
            bpy.data.scenes.remove(other)
    require_self_contained()
    save_blend(output)


def preview(objects, sources, settings, output):
    scene = bpy.context.scene
    for obj in objects:
        if obj.type in {"CAMERA", "LIGHT"} or obj.get("pipetool_role") in {"lod", "collision"}:
            obj.hide_render = True
            for child in obj.children_recursive:
                child.hide_render = True
    visible = [obj for obj in meshes(objects) if not obj.hide_render]
    if not visible:
        raise ValueError("Preview has no visible mesh faces")
    low, high = mesh_bounds(visible)
    center = (low + high) / 2
    size = max((high - low).length, 0.001)
    azimuth = math.radians(settings["azimuth"])
    elevation = math.radians(settings["elevation"])
    direction = Vector((math.sin(azimuth) * math.cos(elevation),
                        -math.cos(azimuth) * math.cos(elevation), math.sin(elevation)))
    camera = bpy.data.cameras.new("Preview")
    camera.type = "ORTHO"
    camera.ortho_scale = size * 1.15
    camera.clip_start = size * 0.01
    camera.clip_end = size * 10
    view = bpy.data.objects.new("Preview", camera)
    scene.collection.objects.link(view)
    view.location = center + direction * size * 2
    view.rotation_euler = (-direction).to_track_quat("-Z", "Y").to_euler()
    scene.camera = view
    world = bpy.data.worlds.new("Preview")
    world.use_nodes = True
    world.node_tree.nodes.get("Background").inputs["Strength"].default_value = 0.45
    scene.world = world
    for name, offset, energy in (("Key", (2, -3, 4), 450), ("Fill", (-3, -1, 2), 180)):
        light = bpy.data.lights.new(name, "AREA")
        light.energy = energy * size ** 2 * settings["light_energy"]
        light.size = size * 1.5
        item = bpy.data.objects.new(name, light)
        scene.collection.objects.link(item)
        item.location = center + Vector(offset) * size
        item.rotation_euler = (center - item.location).to_track_quat("-Z", "Y").to_euler()
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 16
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.use_denoising = False
    scene.render.resolution_x = settings["resolution"]
    scene.render.resolution_y = settings["resolution"]
    scene.render.resolution_percentage = 100
    scene.render.use_compositing = False
    scene.render.use_sequencer = False
    scene.render.film_transparent = False
    scene.render.use_stamp = False
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.filepath = output
    if bpy.ops.render.render(write_still=True) != {"FINISHED"}:
        raise RuntimeError("Blender preview rendering did not finish")
    # Blender and Cycles still write wall-clock metadata with render stamps disabled.
    path = Path(output)
    data = path.read_bytes()
    chunks = [data[:8]]
    offset = 8
    while offset < len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + size + 12
        if kind not in {b"tEXt", b"zTXt", b"iTXt", b"tIME"}:
            chunks.append(data[offset:end])
        offset = end
    path.write_bytes(b"".join(chunks))


OPERATIONS = {
    "blender.cleanup": cleanup, "blender.lod": lod, "blender.collision": collision,
    "blender.materials": materials, "blender.character": character, "blender.preview": preview,
}


if __name__ == "__main__":
    operation, sources_json, settings_json, output = sys.argv[sys.argv.index("--") + 1:]
    sources = json.loads(sources_json)
    objects = load_model(Path(sources["main"]), primary=True)
    if not meshes(objects):
        raise ValueError("main has no mesh faces")
    require_self_contained()
    OPERATIONS[operation](objects, sources, json.loads(settings_json), output)
