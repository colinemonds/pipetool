# Recipe and processor contracts, version 1

These proposed formats extend [asset.yaml and asset.lock.json](asset-pipeline-formats.md). The [implementation plan](implementation-plan.md) describes execution. Examples are design fixtures. No adapter or provider capability is implied.

## Recipes define the graph

The [weapon](examples/weapon.yaml) and [character](examples/character.yaml) recipe examples illustrate the graph. Install recipes in the asset project's `pipeline/recipes/` directory. A character master uses the definition below plus its local skeleton specification and motion library.

```yaml
version: 1
id: characters/human_base
type: character
reference:
  prompt: Full-length neutral human in an A-pose, diffuse lighting.
body:
  instructions: Create muscularity shape keys without changing vertex order.
face:
  instructions: Create jaw width shape keys without changing vertex order.
approval:
  rigging: manual
```

[bandit.yaml](examples/bandit.yaml) is a second character object's `asset.yaml`. It reuses the master's rig and morphs and adds an equipment dependency. Supply the same local skeleton and clip files to this variant and a compatible equipment export. The variant's local generation steps are unreachable and incur no charges. Changing the armor reaches assembly, fit, export and preview. Changing clips reruns motion and fit checks. Successful checks alone need not recreate identical export bytes.

## Connecting inputs and outputs

Write each input and output on its own line. The key under `inputs` names the receiving port. The nested `step` and `output` select the producer and its port. Here the local input `mesh` consumes the output `main` of the local step `processing`. The second input comes from another asset. The third reads a file directly.

```yaml
inputs:
  mesh:
    step: processing
    output: main
  armor:
    asset: equipment/leather
    step: export
    output: main
  clips:
    file: assets/characters/human_base/animations.glb
outputs:
  main: character.glb
```

`main` is a conventional name. Always spell out both ends of a connection, even for a single output. Bare step names are valid in `targets` and `requires` because those lists refer to whole steps and consume no files.

## Grammar and resolution

- Load UTF-8 YAML as a single safe document with string keys and JSON-compatible values. Reject duplicate keys, aliases, custom tags, nonfinite floats, implicit dates, unknown fields and unsupported versions. Use YAML 1.2 scalar rules. Errors include path, field and line if available.
- Require `version: 1`, `type` matching the recipe filename, nonempty `targets` and a `steps` mapping. Use lowercase ASCII identifiers beginning with a letter, followed by letters, digits or underscores. Asset IDs join these segments with slashes. Reject path traversal, absolute paths, symlink escapes, reserved Windows names and case-insensitive collisions.
- Each step requires a registered `uses` processor and an `outputs` mapping from port to unique relative filename beneath its generated directory. Require a `main` port. Allow `inputs`, `settings`, `preset`, `approval`, `checks`, `requires` and `optional`. Missing collections are empty. Reject duplicate output paths and incompatible input types before execution.
- Each input binding must contain either `step` and `output` with an optional `asset`, or only `file` relative to the `pipeline/` data root. For example, `art/references/style.png` shares a project reference and `assets/characters/base/animations.glb` selects an object file. Reject absolute paths, traversal, symlink escapes, scalar bindings, missing or unknown outputs, mixed source forms and unknown keys. File inputs are read-only sources. Record their hashes as dependencies so edits invalidate consumers. Omitted `asset` on a step binding means the current object. Check the named output against the producer's declared outputs. Data edges consume effective file hashes and require current acceptance and prerequisite checks across assets.
- `requires` lists successful prerequisite step references. These create scheduling and publication edges only. `checks` lists registered validators run on a candidate before promotion and again on changed effective bytes. Run checks with their own versioned fingerprints. Neither mechanism permits reusing a stale pass. A check needing an exported file must run on that candidate or downstream to avoid a cycle.
- An optional step absent from the object aliases its single main input. Require identical input and output types and exactly one output. No job, approval or override is created for the alias. Reject disabling a step with an unresolved human override. Adding the `refinement` block enables Astra in the weapon recipe.
- Object step mappings override recipe defaults. Merge inputs by receiving port, replacing each overridden binding in full so no previous asset or file carries over. `generator` selects a compatible registered implementation allowed by the recipe's processor family. A file-only step override selects a read-only source with automatic acceptance after checks. It replaces generator inputs and settings. Track its bytes directly.
- Resolve settings from processor defaults, recipe settings, selected preset, then object settings. An object preset replaces the recipe preset. Merge mappings recursively, replace lists and scalars, and reject conflicting short and long forms. Inline fields such as `length`, `instructions` and `format` are shorthand for fields under `settings`. Validate against the processor schema after merging. Resolve approval separately as described in the [formats document](asset-pipeline-formats.md).
- Validate structural references for all declarations. Starting at the requested targets, expand overrides and aliases, follow edges backwards, then validate required settings and file existence for reachable nodes. Use one graph across objects. Report cycles with the complete chain of asset IDs, steps and ports. No arbitrary Python expressions, shell commands or dynamic imports in YAML.

## Presets and styles

`pipeline/presets/tripo/standard_weapon.yaml` illustrates a processor preset. The adapter translates internal setting names to the selected provider version.

```yaml
version: 1
processor: tripo
settings:
  texture: true
  pbr: true
  face_limit: 15000
```

Use `pipeline/presets/<processor>/<name>.yaml`. Require an exact processor match. No preset inheritance in v1. A style such as `medieval_weapons` selects `pipeline/art/styles/medieval_weapons.yaml` with paths relative to the style directory, confined to `pipeline/art/`.

```yaml
version: 1
brief: Muted iron, worn leather and practical proportions.
references:
  - iron.png
  - leather.png
```

Include the resolved brief and ordered reference file hashes in generation inputs. Record source paths for diagnostics. Pin processor, model, script, Blender and dependency versions in versioned project configuration or presets. Require the model identity and report unavailable price estimates as unknown.

## Adapter boundaries

The CLI includes three offline fixture processors. `fixture.write` writes UTF-8 bytes from the `text` setting and accepts per-output text in `ports`. `fixture.copy` takes one `main` input and copies its bytes to every declared output. Its optional `revision_hint` setting changes the fingerprint while keeping the bytes identical. `fixture.generate` accepts the same settings as `fixture.write` and includes a unique value in each execution's outputs. It defaults to manual approval. The `file_nonempty` check verifies that every output contains bytes. Use these processors to test scheduling, reuse and candidate review without production tools.

Register each processor in Python with its stable ID, execution kind, revision, accepted input and output types, settings schema, defaults, required tools and supported checks. Use separate methods for local estimation, execution or remote submission, polling, result retrieval and verification. Each receives only declared inputs and resolved settings plus an execution context for scratch paths, cancellation and credentials. Results contain named files, provider identity, task ID where available and actual usage when known.

- Image generation consumes prompts and approved references. Tripo consumes a verified reference. Astra receives a prompt, an optional `reference` image and an optional `main` model through Codex CLI. Declare a `.py` output for script generation. For direct GLB or Blender output, supply a model on `main`. The local Codex home selects the authenticated configuration. Provider outputs go through the same generative candidate and review path.
- The rigging adapter owns format conversion, rigging and mapping to the target skeleton. For humanoids, request Tripo biped rigging with `spec: mixamo` and GLB output. Use the [sample GLB](../examples/tripo_example_model.glb) as the fixture for joint names, hierarchy and motion. Split remote rigging from deterministic conversion into separately fingerprinted nodes. A skeleton definition describes required joints, parents, rest transforms, axes and units. Reject missing mappings and incompatible bind poses.
- Blender runs in a separate background process with factory settings, automatic script execution disabled, a trusted script and explicit paths. Use argument lists, isolated writable scratch directories, bounded runtime and a nonzero exit on script failure. Keep secrets out of Blender's environment. Pack or explicitly declare dependent textures, linked files and scripts.
- Weapon checks cover geometry, units, grip pivot, collision and LOD budgets. Character checks cover hierarchy, weights, bind pose, vertex order for morphs, animation compatibility and equipment fit. Keep thresholds in presets. Surface artistic judgment such as clipping in preview frames for review.
- A validation report contains `version`, `validator`, `revision`, `input_hashes`, `passed` and `findings`. Each finding has a stable code, severity, subject and message. Errors block publication. Keep elapsed time and absolute host paths outside hashed reports.
