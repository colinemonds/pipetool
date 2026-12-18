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
  validation:
    uses: validate.weapon
    settings: {length: 1.5, lod_levels: [32, 8]}
    inputs:
      main: {step: cleanup, output: main}
      lod: {step: lod, output: main}
      collision: {step: collision, output: main}
      materials: {step: materials, output: main}
    outputs: {main: report.json}
  export:
    uses: blender.export
    inputs:
      main: {step: cleanup, output: main}
      lod: {step: lod, output: main}
      collision: {step: collision, output: main}
      materials: {step: materials, output: main}
    requires: [validation]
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
    report = json.loads((assets / "validation/generated/report.json").read_text())
    assert report["passed"] and report["metrics"]["length_m"] == pytest.approx(1.5)

    pointer = tmp_path / "pipeline/build/model/current.json"
    published = pointer.read_bytes()
    recipe = tmp_path / "pipeline/recipes/model.yaml"
    recipe.write_text(recipe.read_text().replace("length: 1.5, lod_levels", "length: 2.5, lod_levels"))
    assert main(tmp_path, ["build", "model", "--offline", "--json"]) == 4
    output = json.loads(capsys.readouterr().out)
    actions = {entry["step"]: entry for entry in output["actions"]}
    assert actions["validation"]["checks"][0]["findings"][0]["code"] == "weapon_length"
    assert actions["export"]["action"] == "blocked"
    assert pointer.read_bytes() == published


def test_character_assembly_preserves_skin_and_exports_morphs(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assets = workspace(tmp_path, """\
targets: [export]
steps:
  skeleton:
    uses: validate.skeleton
    inputs: {main: {file: rig.glb}, skeleton: {file: skeleton.json}}
    outputs: {main: skeleton-report.json}
  motion:
    uses: validate.animation
    inputs: {main: {file: rig.glb}, clips: {file: clips.glb}}
    settings: {required_clips: [wave], min_duration: 0.1}
    outputs: {main: motion-report.json}
  body:
    uses: astra
    inputs: {main: {file: rig.glb}}
    checks: [morph_compatible]
    outputs: {main: body.blend}
  face:
    uses: astra
    inputs: {main: {file: rig.glb}}
    checks: [morph_compatible]
    outputs: {main: face.blend}
  assembly:
    uses: blender.character
    settings: {muscularity: 0.5, jaw_width: 0.25}
    inputs:
      main: {file: rig.glb}
      body: {step: body, output: main}
      face: {step: face, output: main}
      armor: {file: armor.glb}
    requires: [skeleton, motion]
    outputs: {main: character.blend}
  fit:
    uses: validate.fit
    inputs: {main: {step: assembly, output: main}, clips: {file: clips.glb}}
    settings: {samples_per_clip: 3, require_armor: true}
    outputs: {main: fit-report.json}
  export:
    uses: blender.export
    inputs: {main: {step: assembly, output: main}}
    requires: [fit]
    outputs: {main: character.glb}
""", """
import bpy
from pathlib import Path
import bmesh
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.object.armature_add()
rig = bpy.context.object
bpy.ops.object.mode_set(mode="EDIT")
armor_bone = rig.data.edit_bones.new("ArmorBone")
armor_bone.head = (0, 0, 0)
armor_bone.tail = (0, 1, 0)
bpy.ops.object.mode_set(mode="OBJECT")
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
pose = rig.pose.bones[0]
pose.rotation_mode = "XYZ"
pose.keyframe_insert(data_path="rotation_euler", frame=1)
pose.rotation_euler.z = 0.5
pose.keyframe_insert(data_path="rotation_euler", frame=25)
rig.animation_data.action.name = "wave"
bpy.context.scene.frame_set(1)
bpy.ops.export_scene.gltf(filepath="clips.glb", export_format="GLB")
armor_pose = rig.pose.bones["ArmorBone"]
armor_pose.keyframe_insert(data_path="location", frame=1)
armor_pose.location.x = -3
armor_pose.keyframe_insert(data_path="location", frame=25)
bpy.context.scene.frame_set(1)
bpy.ops.export_scene.gltf(filepath="intersection.glb", export_format="GLB")
rig.animation_data_clear()
pose.rotation_euler.z = 0
armor_pose.location.x = 0
body.name = "Armor"
body.vertex_groups.clear()
group = body.vertex_groups.new(name="ArmorBone")
group.add(list(range(len(body.data.vertices))), 1, "REPLACE")
for vertex in body.data.vertices:
    vertex.co.x += 3
bpy.ops.export_scene.gltf(filepath="armor.glb", export_format="GLB")
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath="rig.glb")
body = bpy.data.objects["Body"]
body.data.vertices[0].co.x += 0.2
bpy.ops.wm.save_as_mainfile(filepath="body.blend")
body.data.vertices[0].co.x -= 0.2
body.data.vertices[1].co.x += 0.1
bpy.ops.wm.save_as_mainfile(filepath="face.blend")
mesh = bmesh.new()
mesh.from_mesh(body.data)
bmesh.ops.subdivide_edges(mesh, edges=list(mesh.edges), cuts=1)
mesh.to_mesh(body.data)
mesh.free()
bpy.ops.wm.save_as_mainfile(filepath="incompatible.blend")
Path("skeleton.json").write_text('{"version":1,"joints":{"Bone":{"parent":null},"ArmorBone":{"parent":null}}}')
""")
    definition = assets / "asset.yaml"
    definition.write_text(definition.read_text() + "body: {file: body.blend}\nface: {file: face.blend}\n")
    assert set(build(tmp_path, capsys).values()) == {"built", "source"}
    model = glb_document(assets / "export/generated/character.glb")
    nodes = {node["name"]: node for node in model["nodes"]}
    assert nodes["Armor"]["skin"] == nodes["Body"]["skin"]
    body = model["meshes"][nodes["Body"]["mesh"]]
    assert body["extras"]["targetNames"] == ["muscularity", "jaw_width"]
    assert body["weights"] == [0.5, 0.25]
    fit = json.loads((assets / "fit/generated/fit-report.json").read_text())
    assert fit["passed"] and fit["metrics"]["samples"] == {"wave": 3}

    recipe = tmp_path / "pipeline/recipes/model.yaml"
    original = recipe.read_text()
    recipe.write_text(original.replace("require_armor: true", "require_armor: true, min_clearance: 10"))
    assert main(tmp_path, ["build", "model", "--offline", "--json"]) == 4
    actions = {entry["step"]: entry for entry in json.loads(capsys.readouterr().out)["actions"]}
    assert actions["fit"]["checks"][0]["findings"][0]["code"] == "armor_clearance"
    assert actions["export"]["action"] == "blocked"

    recipe.write_text(original.replace(
        "main: {step: assembly, output: main}, clips: {file: clips.glb}",
        "main: {step: assembly, output: main}, clips: {file: intersection.glb}",
    ))
    assert main(tmp_path, ["build", "model", "--offline", "--json"]) == 4
    actions = {entry["step"]: entry for entry in json.loads(capsys.readouterr().out)["actions"]}
    findings = actions["fit"]["checks"][0]["findings"]
    intersections = [
        float(item["message"].rsplit(" at ", 1)[1].removesuffix(" s"))
        for item in findings if item["code"] == "armor_intersection"
    ]
    assert intersections and min(intersections) > 0 and max(intersections) >= 1

    skeleton = assets / "skeleton.json"
    expected = skeleton.read_text()
    skeleton.write_text(expected.replace('"Bone":{"parent":null}', '"Bone":{"parent":"ArmorBone"}'))
    recipe.write_text(original.replace("required_clips: [wave]", "required_clips: [jump]"))
    assert main(tmp_path, ["build", "model", "--offline", "--json"]) == 4
    actions = {entry["step"]: entry for entry in json.loads(capsys.readouterr().out)["actions"]}
    assert actions["skeleton"]["checks"][0]["findings"][0]["code"] == "joint_parent"
    assert actions["motion"]["checks"][0]["findings"][0]["code"] == "missing_clip"

    skeleton.write_text(expected)
    recipe.write_text(original)
    definition.write_text(definition.read_text().replace("file: body.blend", "file: incompatible.blend"))
    assert main(tmp_path, ["build", "model", "--offline", "--json"]) == 4
    actions = {entry["step"]: entry for entry in json.loads(capsys.readouterr().out)["actions"]}
    assert actions["body"]["checks"][0]["findings"][0]["code"] == "morph_topology"
    assert actions["assembly"]["action"] == "blocked"
