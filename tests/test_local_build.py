from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from core.cli import main
from core.store import fingerprint


FIXTURES = Path(__file__).with_name("fixtures")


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
def invoke(capsys, monkeypatch):
    def run(root, *args, exit_code=0):
        with monkeypatch.context() as environment:
            environment.chdir(root)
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
    blob = workspace / f"pipeline/artifacts/{digest[:2]}/{digest}"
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
    selection = selected(workspace)
    assert actions(invoke(workspace, "build"))["producer"] == "current"
    digest = selection["outputs"]["generated/primary.txt"]
    persistent_blob = workspace / f"pipeline/artifacts/{digest[:2]}/{digest}"
    persistent_blob.unlink()
    report = invoke(workspace, "build", exit_code=3)
    assert "restore persistent artifact" in report["issues"][0]["message"]
    assert selected(workspace) == selection


def test_missing_disposable_bytes_and_tampered_materialization(workspace, invoke):
    asset(workspace, "one", "approval: {result: manual}\n")
    invoke(workspace, "build", exit_code=3)
    before = selected(workspace)
    digest = before["outputs"]["generated/primary.txt"]
    blob = workspace / f"pipetool/.cache/artifacts/{digest[:2]}/{digest}"
    blob.unlink()
    assert actions(invoke(workspace, "build", exit_code=3)) == {"producer": "built", "result": "blocked"}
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
    asset(workspace, "one", "source: {file: assets/one/source.txt}\n")
    put(workspace, "pipeline/assets/one/source.txt", "authored bytes")
    assert actions(invoke(workspace, "build")) == {
        "source": "source", "passthrough": "alias", "result": "built",
    }
    output = workspace / "pipeline/assets/one/result/generated/result.txt"
    assert output.read_bytes() == b"authored bytes"
    put(workspace, "pipeline/assets/one/source.txt", "version https://git-lfs.github.com/spec/v1\n")
    assert actions(invoke(workspace, "build", exit_code=4))["source"] == "failed"
    assert output.read_bytes() == b"authored bytes"


def test_shared_project_file_input_and_asset_local_path(workspace, invoke):
    put(workspace, "pipeline/art/shared.txt", "shared bytes")
    asset(workspace, "one", """\
result:
  inputs: {main: {file: art/shared.txt}}
""")
    assert actions(invoke(workspace, "build", "one")) == {"result": "built"}
    output = workspace / "pipeline/assets/one/result/generated/result.txt"
    assert output.read_bytes() == b"shared bytes"
    asset(workspace, "one", """\
result:
  inputs: {main: {file: assets/one/source.txt}}
""")
    put(workspace, "pipeline/assets/one/source.txt", "local bytes")
    assert actions(invoke(workspace, "build", "one")) == {"result": "built"}
    assert output.read_bytes() == b"local bytes"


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
  inputs: {main: {file: assets/one/source.txt}}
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
    put(tmp_path, "pipeline/recipes/character.yaml", (FIXTURES / "character.yaml").read_text())
    put(tmp_path, "pipeline/assets/characters/bandit_01/asset.yaml", (FIXTURES / "bandit.yaml").read_text())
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
    put(tmp_path, "pipeline/recipes/weapon.yaml", (FIXTURES / "weapon.yaml").read_text())
    put(tmp_path, "pipeline/assets/weapons/sword/asset.yaml", """\
version: 1
id: weapons/sword
type: weapon
reference: {prompt: Iron sword with a worn grip.}
""")
    report = invoke(tmp_path, "plan", "weapons/sword")
    assert report["cost_bounds"]["credits"]["max"] is None
    assert actions(report, "weapons/sword")["reference"] == "build"
    assert not (tmp_path / "pipetool/.cache").exists()


REVIEW_RECIPE = """\
version: 1
type: fixture
targets: [result]
steps:
  producer:
    uses: fixture.generate
    outputs: {main: candidate.txt}
    checks: [file_nonempty]
  result:
    uses: fixture.copy
    inputs: {main: {step: producer, output: main}}
    outputs: {main: result.txt}
    checks: [file_nonempty]
"""


def read_lockfile(root, asset_id="one"):
    path = root / f"pipeline/assets/{asset_id}/asset.lock.json"
    return json.loads(path.read_text(encoding="utf-8"))


def approve(invoke, root, candidate, exit_code=0):
    return invoke(
        root, "approve", "one", "--step", "producer", "--candidate", candidate, exit_code=exit_code,
    )


def pending_id(report):
    return report["candidates"][-1]["candidate"]


def test_review_opens_an_isolated_named_copy_of_one_candidate(workspace, invoke, monkeypatch):
    from core import review

    put(workspace, "pipeline/recipes/fixture.yaml", RECIPE.replace(
        "uses: fixture.write", "uses: fixture.generate\n    approval: manual",
    ))
    launched = []
    monkeypatch.setattr(review, "open_in_default_app", launched.append)
    invoke(workspace, "build", "one", exit_code=3)
    pending = invoke(workspace, "review", "one")["candidates"][0]
    before = read_lockfile(workspace)
    assert launched == []

    opened = invoke(workspace, "review", "one", "--open")["candidates"][0]["opened"]
    path = Path(opened["path"])
    assert launched == [path]
    assert opened["port"] == "main"
    assert path.name == "primary.txt"
    assert path.is_relative_to(workspace / "pipetool/.cache/review")
    original = Path(pending["candidate_paths"]["main"])
    original_bytes = original.read_bytes()
    assert path.read_bytes() == original_bytes
    path.write_text("Changed in the viewer", encoding="utf-8")
    assert original.read_bytes() == original_bytes
    assert read_lockfile(workspace) == before

    invoke(workspace, "regenerate", "one", "--step", "producer")
    invoke(workspace, "review", "one", "--open", exit_code=2)
    target = ("review", "one", "--candidate", pending["candidate"][:8], "--open")
    invoke(workspace, *target, "--port", "missing", exit_code=2)
    second = invoke(workspace, *target, "--port", "extra")["candidates"][0]["opened"]
    extra = Path(second["path"])
    assert launched == [path, extra]
    assert extra.name == "extra.txt"
    assert extra.read_bytes() == Path(pending["candidate_paths"]["extra"]).read_bytes()
    assert extra.with_name("primary.txt").read_bytes() == original_bytes


def test_candidate_review_rejection_and_historical_approval(workspace, invoke):
    put(workspace, "pipeline/recipes/fixture.yaml", REVIEW_RECIPE)
    asset(workspace, "one", "producer: {text: A}\n")
    invoke(workspace, "build", "one", exit_code=3)
    first = pending_id(invoke(workspace, "review", "one"))
    alternative = pending_id(invoke(workspace, "regenerate", "one", "--step", "producer"))
    report = invoke(workspace, "review", "one", "--step", "producer")
    assert len(report["candidates"]) == 2
    assert report["candidates"][0]["outputs"] != report["candidates"][1]["outputs"]
    assert report["candidates"][0]["checks"][0]["passed"]
    assert not (workspace / "pipeline/assets/one/producer/manual").exists()
    invoke(workspace, "review", "one", "--candidate", "", exit_code=2)
    approve(invoke, workspace, first[:12])
    first_build = invoke(workspace, "build", "one")["publications"][0]
    invoke(workspace, "reject", "one", "--step", "producer", "--candidate", alternative, "--reason", "Preferred A")
    assert selected(workspace)["candidate"] == first
    assert read_lockfile(workspace)["decisions"][-1]["reason"] == "Preferred A"

    asset(workspace, "one", "producer: {text: B}\n")
    awaiting = invoke(workspace, "build", "one", exit_code=3)
    assert awaiting["publications"][0]["revision"] == first_build["revision"]
    assert awaiting["publications"][0]["previous"]
    stale = pending_id(invoke(workspace, "review", "one"))
    asset(workspace, "one", "producer: {text: C}\n")
    approve(invoke, workspace, stale, exit_code=3)
    assert selected(workspace)["candidate"] == first

    asset(workspace, "one", "producer: {text: B}\n")
    invoke(workspace, "reject", "one", "--step", "producer", "--candidate", stale)
    blocked = invoke(workspace, "build", "one", exit_code=3)
    assert "use regenerate" in blocked["issues"][0]["message"]
    second = pending_id(invoke(workspace, "regenerate", "one", "--step", "producer"))
    approve(invoke, workspace, second)
    second_build = invoke(workspace, "build", "one")["publications"][0]
    assert second_build["revision"] != first_build["revision"]

    asset(workspace, "one", "producer: {text: A}\n")
    invoke(workspace, "cache", "rebuild")
    restored = invoke(workspace, "build", "one")
    assert actions(restored)["producer"] == "reuse"
    assert selected(workspace)["candidate"] == first
    assert restored["publications"][0]["revision"] == first_build["revision"]


def test_failed_checks_and_changed_candidate_bytes_block_approval(workspace, invoke):
    recipe = REVIEW_RECIPE.replace("fixture.generate", "fixture.write")
    put(workspace, "pipeline/recipes/fixture.yaml", recipe)
    asset(workspace, "one", "approval: {producer: manual}\n")
    invoke(workspace, "build", "one", exit_code=4)
    failed = invoke(workspace, "review", "one")["candidates"][0]
    assert not failed["checks"][0]["passed"]
    approve(invoke, workspace, failed["candidate"], exit_code=4)

    asset(workspace, "one", "approval: {producer: manual}\nproducer: {text: passing}\n")
    invoke(workspace, "build", "one", exit_code=3)
    current = invoke(workspace, "review", "one")["candidates"][-1]
    Path(current["candidate_paths"]["main"]).write_bytes(b"modified candidate")
    approve(invoke, workspace, current["candidate"], exit_code=4)
    assert not read_lockfile(workspace)["steps"]


def test_corrupt_regeneration_keeps_accepted_result_buildable(workspace, invoke):
    put(workspace, "pipeline/recipes/fixture.yaml", REVIEW_RECIPE)
    invoke(workspace, "build", exit_code=3)
    first = pending_id(invoke(workspace, "review", "one"))
    approve(invoke, workspace, first)
    invoke(workspace, "build")
    replacement = invoke(workspace, "regenerate", "one", "--step", "producer")["candidates"][0]
    Path(replacement["candidate_paths"]["main"]).write_bytes(b"modified candidate")
    assert actions(invoke(workspace, "build"))["producer"] == "current"
    approve(invoke, workspace, replacement["candidate"], exit_code=4)
    assert selected(workspace)["candidate"] == first


@pytest.mark.parametrize("strategy", ["discard", "keep", "replace", "reapply"])
def test_human_override_conflict_resolutions(workspace, invoke, strategy):
    recipe = REVIEW_RECIPE.replace("fixture.generate", "fixture.write")
    put(workspace, "pipeline/recipes/fixture.yaml", recipe)
    old = "title\nbody\nfooter\n"
    edited = "title\nbody\nhuman footer\n"
    new = "new title\nbody\nfooter\n"
    asset(workspace, "one", f"producer: {{text: {json.dumps(old)}}}\n")
    initial = invoke(workspace, "build")["publications"][0]
    original = selected(workspace)
    edit = invoke(workspace, "edit", "one", "--step", "producer")["working_copies"][0]
    copy = Path(edit)
    assert copy.read_bytes() == old.encode()
    unchanged = invoke(workspace, "build")
    assert actions(unchanged) == {"producer": "current", "result": "current"}
    assert unchanged["publications"][0]["revision"] == initial["revision"]
    copy.write_bytes(edited.encode())
    edited_release = invoke(workspace, "build")["publications"][0]
    assert selected(workspace) == original
    assert Path(edited_release["path"], "result/result.txt").read_bytes() == edited.encode()

    asset(workspace, "one", f"producer: {{text: {json.dumps(new)}}}\n")
    blocked = invoke(workspace, "build", exit_code=3)
    assert blocked["publications"][0]["revision"] == edited_release["revision"]
    conflict = invoke(workspace, "conflicts", "one")["conflicts"][0]
    assert Path(conflict["old_base"]["path"]).read_bytes() == old.encode()
    assert Path(conflict["edit"]["path"]).read_bytes() == edited.encode()
    assert Path(conflict["new_base"]["path"]).read_bytes() == new.encode()
    response = invoke(workspace, "resolve", "one", "--step", "producer", f"--{strategy}")
    if strategy == "reapply":
        proposal = response["candidates"][0]
        assert proposal["purpose"] == "reapply"
        assert invoke(workspace, "conflicts", "one")["conflicts"]
        assert copy.read_bytes() == edited.encode()
        copy.write_bytes((edited + "new edit\n").encode())
        approve(invoke, workspace, proposal["candidate"], exit_code=3)
        copy.write_bytes(edited.encode())
        approve(invoke, workspace, proposal["candidate"])
    assert not invoke(workspace, "conflicts", "one")["conflicts"]
    published = invoke(workspace, "build")["publications"][0]
    expected = {
        "discard": new, "replace": new, "keep": edited, "reapply": "new title\nbody\nhuman footer\n",
    }[strategy]
    assert Path(published["path"], "result/result.txt").read_bytes() == expected.encode()
    resolution = read_lockfile(workspace)["resolutions"][-1]
    assert resolution["strategy"] == strategy
    saved_edit = resolution["edit_before"]
    assert (workspace / f"pipeline/artifacts/{saved_edit[:2]}/{saved_edit}").read_bytes() == edited.encode()
    if strategy == "discard":
        assert not copy.exists()
    else:
        invoke(workspace, "revert", "one", "--step", "producer")
        assert not copy.exists()


def test_restore_publication_without_cache_and_with_unbuildable_definition(workspace, invoke):
    import shutil

    first = invoke(workspace, "build", "one")["publications"][0]
    asset(workspace, "one", "producer: {ports: {extra: new release}}\n")
    second = invoke(workspace, "build", "one")["publications"][0]
    build = workspace / "pipeline/build"
    cache = workspace / "pipetool/.cache"
    shutil.rmtree(build)
    shutil.rmtree(cache)
    asset(workspace, "one", "unbuildable_step: true\n")
    report = invoke(workspace, "restore", "one", "--offline")
    assert report["publications"][0]["revision"] == second["revision"]
    assert Path(second["path"], "result/result.txt").read_bytes() == b"new release"
    assert not (cache / "pipeline.sqlite").exists()
    pointer = build / "one/current.json"
    pointer.write_bytes(b"bad pointer")
    invoke(workspace, "restore", "one", "--offline")
    assert json.loads(pointer.read_text())["revision"] == second["revision"]
    old = invoke(workspace, "restore", "one", "--revision", first["revision"][:12])
    assert not old["publications"][0]["current"]
    assert Path(first["path"], "result/result.txt").read_bytes() == b"secondary"
    assert json.loads(pointer.read_text())["revision"] == second["revision"]


def test_changed_check_blocks_publication_without_regenerating(workspace, invoke):
    recipe = REVIEW_RECIPE.replace("fixture.generate", "fixture.write").replace(
        "    checks: [file_nonempty]\n", "", 1,
    ).replace("{main: {step: producer, output: main}}", "{main: {file: assets/one/authored.txt}}")
    recipe = recipe.replace("    outputs: {main: result.txt}\n", "    requires: [producer]\n    outputs: {main: result.txt}\n")
    path = put(workspace, "pipeline/recipes/fixture.yaml", recipe)
    put(workspace, "pipeline/assets/one/authored.txt", "valid release")
    previous = invoke(workspace, "build", "one")["publications"][0]
    producer = selected(workspace)
    path.write_text(
        recipe.replace("    outputs: {main: candidate.txt}", "    outputs: {main: candidate.txt}\n    checks: [file_nonempty]"),
        encoding="utf-8",
    )
    failed = invoke(workspace, "build", "one", exit_code=4)
    assert actions(failed) == {"producer": "failed", "result": "blocked"}
    assert selected(workspace) == producer
    assert failed["publications"][0]["revision"] == previous["revision"]
    assert Path(previous["path"], "result/result.txt").read_bytes() == b"valid release"


def test_review_refreshes_changed_checks_without_regenerating(workspace, invoke):
    recipe = REVIEW_RECIPE.replace("    checks: [file_nonempty]\n", "", 1)
    path = put(workspace, "pipeline/recipes/fixture.yaml", recipe)
    invoke(workspace, "build", "one", exit_code=3)
    initial = invoke(workspace, "review", "one")["candidates"][0]
    assert initial["checks"] == []
    path.write_text(REVIEW_RECIPE, encoding="utf-8")
    updated = invoke(workspace, "review", "one")["candidates"][0]
    assert updated["candidate"] == initial["candidate"]
    assert updated["current_checks"][0]["passed"]
    assert updated["stale"] is None
    decision = approve(invoke, workspace, initial["candidate"])["decision"]
    assert decision["checks"] == updated["current_checks"]
    assert selected(workspace)["candidate"] == initial["candidate"]


def test_release_pointer_recovers_after_interrupted_publication(workspace, invoke, monkeypatch):
    from core import release

    first = invoke(workspace, "build", "one")["publications"][0]
    asset(workspace, "one", "producer: {ports: {extra: new release}}\n")
    original = release.write_json

    def interrupt(path, data):
        if path.name == "current.json":
            raise OSError("interrupted while writing pointer")
        original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(release, "write_json", interrupt)
        invoke(workspace, "build", "one", exit_code=4)
    published = read_lockfile(workspace)["published"]["revision"]
    assert published != first["revision"]
    pointer = workspace / "pipeline/build/one/current.json"
    assert json.loads(pointer.read_text())["revision"] == first["revision"]
    restored = invoke(workspace, "restore", "one")["publications"][0]
    assert restored["revision"] == published
    assert json.loads(pointer.read_text())["revision"] == published
