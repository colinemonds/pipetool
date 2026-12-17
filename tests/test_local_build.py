from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from core.cli import main
from core.store import fingerprint


RECIPE = """\
version: 1
type: fixture
targets: [result]
steps:
  producer:
    uses: fixture.write
    settings:
      text: primary
      ports: {extra: secondary}
    outputs:
      main: primary.txt
      extra: extra.txt
  result:
    uses: fixture.copy
    inputs:
      main: {step: producer, output: extra}
    outputs: {main: result.txt}
    checks: [file_nonempty]
"""


def put(root, path, text):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    return file


def asset(root, name, extra=""):
    return put(
        root, f"pipeline/assets/{name}/asset.yaml",
        f"version: 1\nid: {name}\ntype: fixture\n{extra}",
    )


@pytest.fixture
def workspace(tmp_path):
    put(tmp_path, "pipeline/recipes/fixture.yaml", RECIPE)
    asset(tmp_path, "one")
    return tmp_path


@pytest.fixture
def invoke(capsys):
    def run(root, *args, exit_code=0):
        assert main(root, [*args, "--json"]) == exit_code
        return json.loads(capsys.readouterr().out)
    return run


def actions(report, asset_id="one"):
    return {
        item["step"]: item["action"] for item in report["actions"] if item["asset"] == asset_id
    }


def selected(root, asset_id="one", step="producer"):
    lock = root / f"pipeline/assets/{asset_id}/asset.lock.json"
    return json.loads(lock.read_text(encoding="utf-8"))["steps"][step]


def test_fingerprint_canonical_vector():
    assert fingerprint({"z": [1, "é"], "a": True}) == (
        "1b97f1af22a4fd093d3dae9633a73d0c8b2e987ec2a822d622d8a6747ae917ee"
    )


def test_local_incremental_build_and_index_recovery(workspace, invoke):
    cache = workspace / "pipetool/.cache"
    plan = invoke(workspace, "plan")
    assert actions(plan) == {"producer": "build", "result": "conditional"}
    assert not cache.exists()
    assert actions(invoke(workspace, "build", "one", "--offline")) == {
        "producer": "built", "result": "built",
    }
    output = workspace / "pipeline/assets/one/result/generated/result.txt"
    assert output.read_bytes() == b"secondary"
    before = selected(workspace)
    stamp = output.stat().st_mtime_ns
    db = cache / "pipeline.sqlite"
    db.unlink()
    assert actions(invoke(workspace, "build")) == {"producer": "current", "result": "current"}
    assert selected(workspace) == before
    assert output.stat().st_mtime_ns == stamp
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM results").fetchone() == (2,)
    assert invoke(workspace, "cache", "rebuild")["indexed_results"] == 2
    output.unlink()
    assert actions(invoke(workspace, "build"))["result"] == "restore"
    assert output.read_bytes() == b"secondary"
    assert actions(invoke(workspace, "validate"))["result"] == "current"


def test_reuse_across_assets_and_a_b_a(workspace, invoke):
    invoke(workspace, "build")
    initial = selected(workspace)
    asset(workspace, "two")
    assert actions(invoke(workspace, "build", "two"), "two") == {
        "producer": "reuse", "result": "reuse",
    }
    assert selected(workspace, "two")["candidate"] == initial["candidate"]
    definition = asset(workspace, "one", "producer:\n  text: changed\n")
    assert actions(invoke(workspace, "plan", "one")) == {
        "producer": "build", "result": "conditional",
    }
    assert actions(invoke(workspace, "build", "one")) == {
        "producer": "built", "result": "current",
    }
    definition.write_text(
        "version: 1\nid: one\ntype: fixture\nproducer:\n  ports: {extra: changed}\n",
        encoding="utf-8",
    )
    assert actions(invoke(workspace, "build", "one")) == {
        "producer": "built", "result": "built",
    }
    asset(workspace, "one")
    assert actions(invoke(workspace, "build", "one")) == {
        "producer": "reuse", "result": "reuse",
    }
    assert selected(workspace) == initial


def test_cross_asset_target_group_and_old_new_hashes(workspace, invoke):
    asset(workspace, "two", "result:\n  inputs:\n    main: {asset: one, step: producer, output: extra}\n")
    asset(workspace, "three")
    report = invoke(workspace, "build", "two", "three")
    assert report["targets"] == ["two", "three"]
    assert actions(report) == {"producer": "built"}
    assert actions(report, "two") == {"result": "reuse"}
    assert actions(report, "three") == {"producer": "reuse", "result": "built"}
    assert invoke(workspace, "dependents", "one")["dependents"] == ["two"]
    graph = invoke(workspace, "graph", "two")["graph"]
    assert graph[-1] == {"step": "two:result", "dependencies": ["one:producer"]}
    asset(workspace, "one", "producer:\n  ports: {extra: update}\n")
    assert invoke(workspace, "plan", "one")["downstream_stale"] == ["two"]
    assert invoke(workspace, "build", "one")["downstream_stale"] == ["two"]
    explained = invoke(workspace, "explain", "two")["actions"][-1]
    change = explained["input_changes"]["main"]
    assert len(change["old"]) == len(change["new"]) == 64
    assert change["old"] != change["new"]


def test_corrupt_artifact_preserves_selection_and_runs_independent_work(workspace, invoke):
    invoke(workspace, "build")
    before = selected(workspace)
    digest = before["outputs"]["generated/primary.txt"]
    blob = workspace / f"pipetool/.cache/artifacts/{digest[:2]}/{digest}"
    blob.write_bytes(b"corrupt")
    asset(workspace, "two", "producer:\n  text: independent\n  ports: {extra: other}\n")
    failed = invoke(workspace, "build", exit_code=4)
    assert actions(failed) == {"producer": "failed", "result": "blocked"}
    assert actions(failed, "two") == {"producer": "built", "result": "built"}
    assert selected(workspace) == before
    assert blob.read_bytes() == b"corrupt"
    invoke(workspace, "cache", "rebuild", exit_code=4)


def test_missing_persistent_artifact_requires_restoration(workspace, invoke):
    invoke(workspace, "build")
    cache = workspace / "pipetool/.cache/artifacts"
    selection = selected(workspace)
    fp = selection["fingerprint"]
    relative = Path(fp[:2]) / fp / f"{selection['candidate']}.json"
    record = (cache / "records" / relative).read_bytes()
    persistent_record = workspace / "pipeline/records" / relative
    persistent_record.parent.mkdir(parents=True)
    persistent_record.write_bytes(record)
    (cache / "records" / relative).unlink()
    for digest in selection["outputs"].values():
        blob = cache / digest[:2] / digest
        persistent_blob = workspace / "pipeline/artifacts" / digest[:2] / digest
        persistent_blob.parent.mkdir(parents=True, exist_ok=True)
        blob.rename(persistent_blob)
    assert actions(invoke(workspace, "build"))["producer"] == "current"
    persistent_blob.unlink()
    report = invoke(workspace, "build", exit_code=3)
    assert "restore persistent artifact" in report["issues"][0]["message"]
    assert selected(workspace) == selection


def test_missing_disposable_bytes_and_tampered_materialization(workspace, invoke):
    invoke(workspace, "build")
    before = selected(workspace)
    digest = before["outputs"]["generated/primary.txt"]
    blob = workspace / f"pipetool/.cache/artifacts/{digest[:2]}/{digest}"
    blob.unlink()
    assert actions(invoke(workspace, "build")) == {"producer": "built", "result": "current"}
    generated = workspace / "pipeline/assets/one/producer/generated/primary.txt"
    generated.write_bytes(b"hand edit")
    invoke(workspace, "build", exit_code=4)
    assert generated.read_bytes() == b"hand edit"


def test_output_filename_changes_can_be_reversed(workspace, invoke):
    invoke(workspace, "build")
    recipe = workspace / "pipeline/recipes/fixture.yaml"
    recipe.write_text(RECIPE.replace("primary.txt", "primary.txt/nested.txt"), encoding="utf-8")
    assert actions(invoke(workspace, "build")) == {"producer": "built", "result": "current"}
    generated = workspace / "pipeline/assets/one/producer/generated"
    assert (generated / "primary.txt/nested.txt").read_bytes() == b"primary"
    recipe.write_text(RECIPE, encoding="utf-8")
    assert actions(invoke(workspace, "build")) == {"producer": "reuse", "result": "current"}
    assert (generated / "primary.txt").read_bytes() == b"primary"


def test_file_source_and_optional_alias(workspace, invoke):
    put(workspace, "pipeline/recipes/fixture.yaml", """\
version: 1
type: fixture
targets: [result]
steps:
  source: {uses: fixture.write, outputs: {main: source.txt}}
  passthrough:
    uses: fixture.copy
    optional: true
    inputs: {main: {step: source, output: main}}
    outputs: {main: alias.txt}
  result:
    uses: fixture.copy
    inputs: {main: {step: passthrough, output: main}}
    outputs: {main: result.txt}
""")
    asset(workspace, "one", "source: {file: source.txt}\n")
    put(workspace, "pipeline/assets/one/source.txt", "authored bytes")
    assert actions(invoke(workspace, "build")) == {
        "source": "source", "passthrough": "alias", "result": "built",
    }
    output = workspace / "pipeline/assets/one/result/generated/result.txt"
    assert output.read_bytes() == b"authored bytes"
    put(workspace, "pipeline/assets/one/source.txt", "version https://git-lfs.github.com/spec/v1\n")
    assert actions(invoke(workspace, "build", exit_code=4))["source"] == "failed"
    assert output.read_bytes() == b"authored bytes"


def test_interrupted_materialization_resumes(workspace, invoke, monkeypatch):
    from core import build

    invoke(workspace, "build")
    asset(workspace, "one", "producer:\n  text: changed\n  ports: {extra: other}\n")
    original = build.verified_copy

    def interrupt(source, destination, expected):
        if destination.name == "primary.txt" and "generated" in destination.parts:
            raise OSError("interrupted during materialization")
        return original(source, destination, expected)

    with monkeypatch.context() as patch:
        patch.setattr(build, "verified_copy", interrupt)
        invoke(workspace, "build", exit_code=4)
    assert actions(invoke(workspace, "build")) == {"producer": "current", "result": "built"}


@pytest.mark.parametrize("override, problem", [
    ("result:\n  inputs: {main: {step: result, output: main}}\n", "dependency cycle"),
    ("result:\n  inputs: {main: {step: producer, output: missing}}\n", "unknown output"),
    ("result:\n  inputs: {main: {file: ../outside.txt}}\n", "unsafe relative path"),
    ("result:\n  settings: {unknown: true}\n", "Extra inputs"),
    ("result: &shared {}\n", "unsupported YAML token"),
])
def test_invalid_configuration(workspace, invoke, override, problem):
    asset(workspace, "one", override)
    report = invoke(workspace, "plan", exit_code=2)
    assert any(problem in item["message"] for item in report["issues"])
    assert not (workspace / "pipetool/.cache").exists()


def test_presets_sources_checks_and_blocked_branches(workspace, invoke):
    put(workspace, "pipeline/presets/fixture.copy/hint.yaml",
        "version: 1\nprocessor: fixture.copy\nsettings: {revision_hint: one}\n")
    put(workspace, "pipeline/assets/one/source.txt", "input")
    asset(workspace, "one", """\
result:
  preset: hint
  inputs: {main: {file: source.txt}}
""")
    asset(workspace, "two", "approval: {producer: manual}\n")
    report = invoke(workspace, "build", exit_code=3)
    assert actions(report) == {"result": "built"}
    assert actions(report, "two") == {"producer": "blocked", "result": "blocked"}
    preset = workspace / "pipeline/presets/fixture.copy/hint.yaml"
    preset.write_text(
        "version: 1\nprocessor: fixture.copy\nsettings: {revision_hint: two}\n",
        encoding="utf-8",
    )
    assert actions(invoke(workspace, "build", "one"))["result"] == "built"
    put(workspace, "pipeline/assets/one/source.txt", "")
    invoke(workspace, "build", "one", exit_code=4)


def test_bandit_skips_local_generation(tmp_path, invoke):
    repo_root = Path(__file__).resolve().parents[2]
    fixtures = repo_root / "docs/asset-pipeline/examples"
    put(tmp_path, "pipeline/recipes/character.yaml", (fixtures / "character.yaml").read_text())
    put(tmp_path, "pipeline/assets/characters/bandit_01/asset.yaml", (fixtures / "bandit.yaml").read_text())
    put(tmp_path, "pipeline/assets/characters/human_base/asset.yaml", """\
version: 1
id: characters/human_base
type: character
reference: {prompt: Human in an A-pose.}
""")
    put(tmp_path, "pipeline/recipes/equipment.yaml", """\
version: 1
type: equipment
targets: [export]
steps:
  export: {uses: fixture.write, outputs: {main: armor.glb}}
""")
    put(tmp_path, "pipeline/assets/equipment/leather/asset.yaml",
        "version: 1\nid: equipment/leather\ntype: equipment\n")
    put(tmp_path, "pipeline/assets/characters/human_base/skeleton.json", "{}")
    put(tmp_path, "pipeline/assets/characters/bandit_01/skeleton.json", "{}")
    put(tmp_path, "pipeline/assets/characters/bandit_01/animations.glb", "clips")
    plan = invoke(tmp_path, "plan", "characters/bandit_01")
    bandit = actions(plan, "characters/bandit_01")
    assert set(bandit).isdisjoint({"reference", "model", "processing", "rigging", "body", "face"})
    assert {"rigging", "body", "face"} <= actions(plan, "characters/human_base").keys()


def test_weapon_recipe_plans_without_tools(tmp_path, invoke):
    repo_root = Path(__file__).resolve().parents[2]
    recipe = repo_root / "pipeline/recipes/weapon.yaml"
    put(tmp_path, "pipeline/recipes/weapon.yaml", recipe.read_text())
    put(tmp_path, "pipeline/assets/weapons/sword/asset.yaml", """\
version: 1
id: weapons/sword
type: weapon
reference: {prompt: Iron sword with a worn grip.}
""")
    report = invoke(tmp_path, "plan", "weapons/sword")
    assert report["cost_bounds"]["credits"]["max"] == 0
    assert actions(report, "weapons/sword")["reference"] == "blocked"
    assert not (tmp_path / "pipetool/.cache").exists()
