import json
import shutil
import struct
import subprocess

import pytest

from core.cli import main
from processors import blender, formats


def setup_export(root, inputs):
    recipe = root / "pipeline/recipes/model.yaml"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(
        "version: 1\ntype: model\ntargets: [export]\nsteps:\n"
        "  export:\n    uses: blender.export\n    settings: {format: glb}\n"
        f"    inputs: {json.dumps(inputs)}\n"
        "    outputs: {main: model.GLB}\n    checks: [glb_readable]\n",
        encoding="utf-8",
    )
    asset = root / "pipeline/assets/model"
    asset.mkdir(parents=True)
    (asset / "asset.yaml").write_text("version: 1\nid: model\ntype: model\n", encoding="utf-8")
    return asset


def test_export_reports_missing_blender(tmp_path, capsys, monkeypatch):
    asset = setup_export(tmp_path, {"main": {"file": "model.blend"}})
    (asset / "model.blend").write_bytes(b"fixture")
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "tools.config"
    config.write_text("BLENDER_EXECUTABLE=./missing/blender\n", encoding="utf-8")
    assert main(tmp_path, ["build", "model", "--offline", "--config", str(config), "--json"]) == 3
    result = json.loads(capsys.readouterr().out)
    assert "BLENDER_EXECUTABLE" in result["actions"][0]["reason"]
    assert not (asset / "export/generated").exists()


@pytest.mark.skipif(shutil.which("blender") is None, reason="Blender is not installed")
def test_export_glb_offline_with_blender(tmp_path, capsys, monkeypatch):
    asset = setup_export(tmp_path, {
        "main": {"file": "main.blend"},
        "lod": {"file": "lod.blend"},
        "collision": {"file": "collision.glb"},
        "materials": {"file": "materials.blend"},
    })
    script = asset / "create.py"
    script.write_text(
        """
import bpy

bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_cube_add()
obj = bpy.context.object
obj.name = "Body"
material = bpy.data.materials.new("Paint")
obj.data.materials.append(material)
bpy.ops.wm.save_as_mainfile(filepath="main.blend")
obj.name = "ReducedBody"
bpy.ops.wm.save_as_mainfile(filepath="lod.blend", compress=True)
obj.name = "Hull"
bpy.ops.export_scene.gltf(filepath="collision.glb", export_format="GLB")
material.diffuse_color = (1, 0, 0, 1)
material.use_nodes = True
material.node_tree.nodes.get("Principled BSDF").inputs["Base Color"].default_value = (1, 0, 0, 1)
bpy.ops.wm.save_as_mainfile(filepath="materials.blend")
""",
        encoding="utf-8",
    )
    fixture = subprocess.run(
        [shutil.which("blender"), "--background", "--factory-startup", "-noaudio", "--threads", "1", "--python-exit-code", "1",
         "--python", str(script)],
        cwd=asset, env=blender.environment(tmp_path / "blender-user"), capture_output=True, text=True, timeout=60,
    )
    assert fixture.returncode == 0, fixture.stdout + fixture.stderr
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "tools.config"
    config.write_text(f"BLENDER_EXECUTABLE={shutil.which('blender')}\n", encoding="utf-8")

    def run(command, *args):
        code = main(tmp_path, [command, "model", *args, "--config", str(config), "--json"])
        report = json.loads(capsys.readouterr().out)
        assert code == 0, report["issues"]
        return report["actions"][0]["action"]

    assert run("build", "--offline") == "built"
    target = asset / "export/generated/model.GLB"
    assert formats.glb(target)
    data = target.read_bytes()
    size = struct.unpack_from("<I", data, 12)[0]
    document = json.loads(data[20:20 + size])
    groups = {node.get("extras", {}).get("pipetool_role"): node for node in document["nodes"]}
    assert document["nodes"][groups["lod"]["children"][0]]["name"] == "ReducedBody"
    assert document["nodes"][groups["collision"]["children"][0]]["name"] == "Hull"
    for name in ("Body", "ReducedBody"):
        node = next(node for node in document["nodes"] if node["name"] == name)
        primitive = document["meshes"][node["mesh"]]["primitives"][0]
        assert document["materials"][primitive["material"]]["pbrMetallicRoughness"]["baseColorFactor"] == [1, 0, 0, 1]
    assert run("build", "--offline") == "current"
    assert run("validate") == "current"
