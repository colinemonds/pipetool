"""Entrypoint executed by Blender's bundled Python."""

import json
from pathlib import Path
import sys

import bpy


def load_model(path, *, primary=False):
    if path.suffix == ".glb":
        if primary:
            bpy.ops.wm.read_factory_settings(use_empty=True)
        before = set(bpy.context.scene.objects)
        importer = bpy.ops.import_scene.gltf
        options = {"disable_bone_shape": True} if "disable_bone_shape" in importer.get_rna_type().properties else {}
        if importer(filepath=str(path), **options) != {"FINISHED"}:
            raise RuntimeError(f"Could not import {path.name}")
        return [obj for obj in bpy.context.scene.objects if obj not in before]
    if primary:
        if bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False) != {"FINISHED"}:
            raise RuntimeError(f"Could not open {path.name}")
        return list(bpy.context.scene.objects)

    with bpy.data.libraries.load(str(path), link=False) as (available, loaded):
        if len(available.scenes) != 1:
            raise ValueError(f"{path.name} must contain exactly one scene")
        loaded.scenes = available.scenes
    return list(loaded.scenes[0].objects)


def add_companion(port, objects):
    scene = bpy.context.scene
    root = bpy.data.objects.new(port, None)
    root["pipetool_role"] = port
    scene.collection.objects.link(root)
    for obj in objects:
        if obj.name not in scene.objects:
            scene.collection.objects.link(obj)
        if obj.parent is None:
            obj.parent = root


def apply_materials(path, objects):
    slots = []
    for obj in objects:
        if obj.type != "MESH":
            continue
        for index, slot in enumerate(obj.material_slots):
            material = slot.material
            if material is not None:
                # Appended LODs can have a numeric suffix added to their material names.
                origin = material.library_weak_reference
                slots.append((obj, index, origin.id_name[2:] if origin else material.name))
    with bpy.data.libraries.load(str(path), link=False) as (available, loaded):
        names = sorted({name for _, _, name in slots}.intersection(available.materials))
        if not names:
            if not slots and not available.materials:
                return
            raise ValueError("materials.blend has no names matching the main model or LOD material slots")
        loaded.materials = names.copy()
    replacements = dict(zip(names, loaded.materials))
    for obj, index, name in slots:
        if name in replacements:
            obj.material_slots[index].material = replacements[name]


def require_self_contained():
    if any(library.users_id for library in bpy.data.libraries) or any(
        image.source in {"FILE", "MOVIE", "SEQUENCE", "TILED"} and not image.packed_files
        for image in bpy.data.images
    ):
        raise ValueError("Blender inputs must pack external images and make linked data local")


def save_glb(output, *, animations=True):
    result = bpy.ops.export_scene.gltf(
        filepath=output, export_format="GLB", use_active_scene=True,
        export_yup=True, export_animations=animations, export_extras=True,
    )
    if result != {"FINISHED"}:
        raise RuntimeError("Blender's glTF exporter did not finish")


def main(sources, output):
    objects_by_port = {}
    for port in ("main", "lod", "collision"):
        if port not in sources:
            continue
        objects = load_model(Path(sources[port]), primary=port == "main")
        if not any(obj.type == "MESH" and len(obj.data.polygons) for obj in objects):
            raise ValueError(f"{port} has no mesh faces")
        if port != "main":
            add_companion(port, objects)
        objects_by_port[port] = objects
    if "materials" in sources:
        apply_materials(Path(sources["materials"]), objects_by_port["main"] + objects_by_port.get("lod", []))
    require_self_contained()
    save_glb(output)


if __name__ == "__main__":
    arguments = sys.argv[sys.argv.index("--") + 1:]
    main(json.loads(arguments[0]), arguments[1])
