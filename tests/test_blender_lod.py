import json
import struct

import pytest

from core.cli import main
from processors.blender import blender


def document(path):
    with path.open("rb") as stream:
        size = struct.unpack("<4sIIII", stream.read(20))[3]
        return json.loads(stream.read(size))


def triangle_count(gltf):
    return sum(
        gltf["accessors"][primitive["indices"]]["count"] // 3
        for mesh in gltf["meshes"] for primitive in mesh["primitives"]
    )


def test_offline_lod_preserves_scene_transforms_and_materials(tmp_path, capsys):
    if not blender.executable:
        pytest.skip("Blender is unavailable")
    asset = tmp_path / "pipeline/assets/sample"
    asset.mkdir(parents=True)
    source = asset / "source.glb"
    script = tmp_path / "fixture.py"
    script.write_text(
        """import sys
import bpy

bpy.ops.wm.read_factory_settings(use_empty=True)
parent = bpy.data.objects.new("Rig", None)
bpy.context.collection.objects.link(parent)
parent.location = (3, 4, 5)
material = bpy.data.materials.new("Ceramic")
for index, name in enumerate(("Left", "Right")):
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=3)
    obj = bpy.context.object
    obj.name = name
    obj.parent = parent
    obj.location.x = index * 2 - 1
    obj.scale = (1, 2, 1)
    obj.data.materials.append(material)
bpy.ops.export_scene.gltf(filepath=sys.argv[-1], export_format="GLB")
""",
        encoding="utf-8",
    )
    blender.run(script, source, source)
    (asset / "asset.yaml").write_text("version: 1\nid: sample\ntype: test_lod\n", encoding="utf-8")
    recipes = tmp_path / "pipeline/recipes"
    recipes.mkdir()
    (recipes / "test_lod.yaml").write_text(
        """version: 1
type: test_lod
targets: [reduced, unchanged, roundtrip]
steps:
  reduced:
    uses: blender.lod
    inputs: {main: {file: assets/sample/source.glb}}
    settings: {target_triangles: 300}
    outputs: {main: lod.glb}
    checks: [glb_readable]
  unchanged:
    uses: blender.lod
    inputs: {main: {file: assets/sample/source.glb}}
    outputs: {main: lod.glb}
    checks: [glb_readable]
  native:
    uses: blender.lod
    inputs: {main: {file: assets/sample/source.glb}}
    settings: {target_triangles: 300}
    outputs: {main: lod.blend}
    checks: [mesh_readable]
  roundtrip:
    uses: blender.lod
    inputs: {main: {step: native, output: main}}
    outputs: {main: lod.glb}
    checks: [glb_readable]
""",
        encoding="utf-8",
    )

    assert main(tmp_path, ["build", "sample", "--offline"]) == 0, capsys.readouterr().out
    original = document(source)
    reduced = document(asset / "reduced/generated/lod.glb")
    assert 275 <= triangle_count(reduced) <= 300 < triangle_count(original)
    attributes = {"name", "translation", "rotation", "scale", "children"}
    assert [{key: node[key] for key in attributes & node.keys()} for node in reduced["nodes"]] == [
        {key: node[key] for key in attributes & node.keys()} for node in original["nodes"]
    ]
    assert [item["name"] for item in reduced["materials"]] == ["Ceramic"]
    assert all(
        "TEXCOORD_0" in primitive["attributes"]
        for mesh in reduced["meshes"] for primitive in mesh["primitives"]
    )
    assert (asset / "unchanged/generated/lod.glb").read_bytes() == source.read_bytes()
    assert triangle_count(document(asset / "roundtrip/generated/lod.glb")) == triangle_count(reduced)
