"""Generate a mesh level of detail inside Blender."""

from pathlib import Path
import shutil
import sys

import bpy


def triangle_count(mesh):
    mesh.calc_loop_triangles()
    return len(mesh.loop_triangles)


def reduce_meshes(meshes, counts, budget):
    originals = [obj.data for obj in meshes]
    total = sum(counts)
    ratio = budget / total
    for _ in range(5):
        remaining = 0
        for obj, original, count in zip(meshes, originals, counts):
            previous = obj.data
            obj.data = original
            if previous != original and previous.users == 0:
                bpy.data.meshes.remove(previous)
            if count > 1:
                obj.data = original.copy()
                bpy.context.view_layer.objects.active = obj
                modifier = obj.modifiers.new(name="Triangle budget", type="DECIMATE")
                modifier.ratio = max(1 / count, ratio)
                modifier.use_collapse_triangulate = True
                bpy.ops.object.modifier_move_to_index(modifier=modifier.name, index=0)
                bpy.ops.object.modifier_apply(modifier=modifier.name)
                if not triangle_count(obj.data):
                    empty = obj.data
                    obj.data = original
                    bpy.data.meshes.remove(empty)
            remaining += triangle_count(obj.data)
        if remaining <= budget:
            return remaining
        ratio = max(0, min(ratio * budget / remaining, ratio - 1 / total))
    raise ValueError(f"Could not reach the {budget:,}-triangle budget while keeping every mesh. "
                     f"Blender retained {remaining:,} triangles.")


def main(source, output, budget):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if Path(source).suffix == ".blend":
        bpy.ops.wm.open_mainfile(filepath=source, load_ui=False, use_scripts=False)
    else:
        bpy.ops.import_scene.gltf(filepath=source, merge_vertices=True)
    meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH" and obj.data.polygons]
    counts = [triangle_count(obj.data) for obj in meshes]
    total = sum(counts)
    if not total:
        raise ValueError("The input scene contains no triangles")
    output_format = Path(output).suffix.lower()
    if total <= budget and Path(source).suffix == output_format:
        shutil.copyfile(source, output)
        return
    if total > budget:
        if any(obj.data.shape_keys for obj in meshes):
            raise ValueError("blender.lod cannot reduce meshes with morph targets")
        remaining = reduce_meshes(meshes, counts, budget)
        print(f"Reduced asset from {total:,} to {remaining:,} triangles")
    if output_format == ".blend":
        bpy.ops.wm.save_as_mainfile(filepath=output, compress=False)
    else:
        bpy.ops.export_scene.gltf(filepath=output, export_format="GLB", export_yup=True)


if __name__ == "__main__":
    source, output, budget = sys.argv[-3:]
    main(source, output, int(budget))
