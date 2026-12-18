import json
import shutil
import struct
import subprocess

import pytest

from core.cli import main
from processors import blender, formats


pytestmark = pytest.mark.skipif(shutil.which("blender") is None, reason="Blender is not installed")


def workspace(root, recipe, fixture):
    assets = root / "pipeline/assets/model"
    assets.mkdir(parents=True)
    (assets / "asset.yaml").write_text("version: 1\nid: model\ntype: model\n", encoding="utf-8")
    recipes = root / "pipeline/recipes"
    recipes.mkdir()
    (recipes / "model.yaml").write_text("version: 1\ntype: model\n" + recipe, encoding="utf-8")
    script = root / "create.py"
    script.write_text(fixture, encoding="utf-8")
    result = subprocess.run(
        [shutil.which("blender"), "-b", "--factory-startup", "-noaudio", "-t", "1",
         "--python-exit-code", "1", "--python", str(script)],
        cwd=assets, env=blender.environment(root / "blender-user"),
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return assets


def build(root, capsys):
    code = main(root, ["build", "model", "--offline", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report["issues"]
    return {entry["step"]: entry["action"] for entry in report["actions"]}


def glb_document(path):
    assert formats.glb(path)
    data = path.read_bytes()
    size = struct.unpack_from("<I", data, 12)[0]
    return json.loads(data[20:20 + size])


def test_offline_weapon_processing(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assets = workspace(tmp_path, """\
targets: [preview]
steps:
  cleanup:
    uses: blender.cleanup
    settings: {length: 1.5, pivot: grip}
    inputs: {main: {file: source.blend}}
    outputs: {main: cleaned.blend}
  lod:
    uses: blender.lod
    settings: {levels: [32, 8]}
    inputs: {main: {step: cleanup, output: main}}
    outputs: {main: lod.blend}
  collision:
    uses: blender.collision
    inputs: {main: {step: cleanup, output: main}}
    outputs: {main: collision.glb}
  materials:
    uses: blender.materials
    settings: {roughness: 0.25}
    inputs: {main: {step: cleanup, output: main}}
    outputs: {main: materials.blend}
  export:
    uses: blender.export
    inputs:
      main: {step: cleanup, output: main}
      lod: {step: lod, output: main}
      collision: {step: collision, output: main}
      materials: {step: materials, output: main}
    outputs: {main: model.glb}
  preview:
    uses: blender.preview
    settings: {resolution: 64}
    inputs: {main: {step: export, output: main}}
    outputs: {main: preview.png}
""", """
import bpy
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, location=(3, 0, 0))
mesh = bpy.context.object
mesh.name = "Blade"
mesh.data.materials.append(bpy.data.materials.new("Steel"))
bpy.ops.object.empty_add(location=(3, 0, 0))
bpy.context.object.name = "grip"
bpy.ops.wm.save_as_mainfile(filepath="source.blend")
""")
    assert set(build(tmp_path, capsys).values()) == {"built"}
    model = glb_document(assets / "export/generated/model.glb")
    nodes = {node["name"]: node for node in model["nodes"]}
    assert nodes["grip"].get("translation", [0, 0, 0]) == [0, 0, 0]
    assert nodes["Blade"]["scale"][0] < 1
    for level, budget in ((1, 32), (2, 8)):
        mesh = model["meshes"][nodes[f"LOD{level}_Blade"]["mesh"]]
        assert sum(model["accessors"][p["indices"]]["count"] for p in mesh["primitives"]) <= budget * 3
    assert nodes["collision"]["extras"]["pipetool_role"] == "collision"
    assert any(material["pbrMetallicRoughness"]["roughnessFactor"] == 0.25
               for material in model["materials"])
    preview = assets / "preview/generated/preview.png"
    assert formats.png(preview)
    assert set(build(tmp_path, capsys).values()) == {"current"}
    staged = tmp_path / "main"
    repeated = tmp_path / "repeat.png"
    shutil.copyfile(assets / "export/generated/model.glb", staged)
    blender.run(
        "blender.preview", {"main": staged}, blender.PreviewSettings(resolution=64).model_dump(),
        {"main": repeated}, shutil.which("blender"),
    )
    assert repeated.read_bytes() == preview.read_bytes()


def test_character_assembly_preserves_skin_and_exports_morphs(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assets = workspace(tmp_path, """\
targets: [export]
steps:
  assembly:
    uses: blender.character
    settings: {muscularity: 0.5, jaw_width: 0.25}
    inputs:
      main: {file: rig.glb}
      body: {file: body.blend}
      face: {file: face.blend}
      armor: {file: armor.glb}
    outputs: {main: character.blend}
  export:
    uses: blender.export
    inputs: {main: {step: assembly, output: main}}
    outputs: {main: character.glb}
""", """
import bpy
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.object.armature_add()
rig = bpy.context.object
bpy.ops.mesh.primitive_cube_add()
body = bpy.context.object
body.name = "Body"
group = body.vertex_groups.new(name=rig.data.bones[0].name)
group.add(list(range(len(body.data.vertices))), 1, "REPLACE")
modifier = body.modifiers.new("Armature", "ARMATURE")
modifier.object = rig
for obj in list(bpy.context.scene.objects):
    if obj not in (body, rig):
        bpy.data.objects.remove(obj, do_unlink=True)
bpy.ops.export_scene.gltf(filepath="rig.glb", export_format="GLB")
body.name = "Armor"
bpy.ops.export_scene.gltf(filepath="armor.glb", export_format="GLB")
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath="rig.glb")
body = bpy.data.objects["Body"]
body.data.vertices[0].co.x += 0.2
bpy.ops.wm.save_as_mainfile(filepath="body.blend")
body.data.vertices[0].co.x -= 0.2
body.data.vertices[1].co.x += 0.1
bpy.ops.wm.save_as_mainfile(filepath="face.blend")
""")
    assert set(build(tmp_path, capsys).values()) == {"built"}
    model = glb_document(assets / "export/generated/character.glb")
    nodes = {node["name"]: node for node in model["nodes"]}
    assert nodes["Armor"]["skin"] == nodes["Body"]["skin"]
    body = model["meshes"][nodes["Body"]["mesh"]]
    assert body["extras"]["targetNames"] == ["muscularity", "jaw_width"]
    assert body["weights"] == [0.5, 0.25]
