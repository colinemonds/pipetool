---
name: asset-pipeline
description: Use pipeline.py to plan, build, regenerate, review or validate game assets and trace dependencies. Use for asset production and stale build diagnosis, not general gameplay code.
---

# Operate the asset pipeline

Install Pipetool in the asset project as described in the [README](../../README.md#install). Run the examples from `pipetool/`. From the asset project root, prefix the same arguments with `uv run --project pipetool python pipetool/pipeline.py` instead. Replace the sample asset IDs and candidate IDs with values from the current project. Consult the [file format proposals](asset-pipeline-formats.md) when editing definitions or inspecting build records.

The CLI supports inspection, local builds, provider jobs, candidate review, human editing and release publication. Use `graph --dot` for DOT or `--json` for versioned command reports. Use `cache rebuild` to recreate SQLite from verified manifests. Online generation uses the spending controls of the configured accounts.

## Inspect the requested change

For a new object, create its `asset.yaml` using the appropriate workflow. For an existing object, change the relevant source or setting. Preserve authored edits. Let the pipeline maintain the lockfile.

```powershell
uv run python pipeline.py status
uv run python pipeline.py explain weapons/iron_longsword
uv run python pipeline.py dependents characters/human_base
uv run python pipeline.py graph
uv run python pipeline.py plan weapons/iron_longsword
```

Use `status` to find outdated assets and pending work, `explain` to trace invalidation, `dependents` to inspect the impact of a shared change and `graph` to visualize dependencies. Run `plan` without an ID for a project-wide plan. Check definite and conditional rebuilds, review gates, external calls and estimated costs.

## Build within scope

Choose one command for the requested scope. Omit the asset ID only for project-wide work.

```powershell
uv run python pipeline.py build weapons/iron_longsword
uv run python pipeline.py build
uv run python pipeline.py build --offline
```

Use `--offline` to reuse local results and run local steps without external calls. For targeted builds, place the option after the asset ID. Resume interrupted local work with the same build command.

## Run and recover provider jobs

Copy the [configuration template](../../.pipetool.config.example) to `.pipetool.config` in the directory where you run the CLI. Select another file with `--config PATH`. For example, from `pipetool/` use `uv run python pipeline.py build --config ../.pipetool.config` to use the asset project's root configuration. The file accepts UTF-8 `KEY=VALUE` lines, blank lines, and lines beginning with `#`. Quote values with single or double quotes if desired. Relative paths resolve from the config file's directory. Asset and cache paths resolve from the asset project root.

For the `tripo` REST processor, copy the [credentials template](../../.secrets.example) to `.secrets` next to your configuration file and fill in `TRIPO_API_KEY`. The configuration template points to that filename. The CLI opens the credential file when it starts or polls a REST job. Keep both local files out of version control. REST jobs use the developer API balance.

The `tripo.studio` processor connects directly to the hosted Studio MCP server and uses Studio credits. From the asset project root, authorize your Studio account in the browser, then check the available tools. Substitute the ID of an asset whose recipe uses a Studio processor.

```powershell
uv run --project pipetool python pipetool/pipeline.py studio login
uv run --project pipetool python pipetool/pipeline.py studio tools --json
uv run --project pipetool python pipetool/pipeline.py build ASSET_ID
uv run --project pipetool python pipetool/pipeline.py review ASSET_ID
```

The browser uses a local callback on port 8717. The checkout stores the Studio authorization in the ignored `pipetool/.cache/auth/tripo-studio/` directory. Studio and REST both accept a PNG or JPEG on `main` and produce a GLB on `main`. Studio can also generate a GLB from `settings.prompt` with no input ports. Choose the processor in the recipe. That choice determines the billing account. Studio upload, generation, and GLB export use the same candidate review and offline reuse workflow as the REST adapter. [Tripo Studio MCP guide](https://www.tripo3d.ai/product-doc/studio/mcp/mcp-guide)

Use `studio login --print-url` to print the sign-in link in the terminal when browser authorization is needed. Open it in your preferred browser on the same machine and leave the command running until sign-in completes.

### Choose a Studio processor

Select the operation with `uses` in the recipe. All Studio processors share the checkout's Studio authorization and credit pool. The CLI refreshes the access token during ordinary connections. Tripo documents a 30-day inactivity window for the underlying authorization. If it lapses or is revoked, run `studio login` again. [Tripo Studio MCP guide](https://www.tripo3d.ai/product-doc/studio/mcp/mcp-guide)

Studio fingerprints use compatibility revisions per operation. HD image, text,
and multiview generation have separate revisions. Adding an operation or
refactoring a shared module does not invalidate compatible results. When an
implementation change makes earlier results incompatible, increment only the
affected revision in `generators/studio_cache.py`. Inputs, settings, outputs,
and upstream Studio model IDs still participate in the fingerprint. New job
records retain the Studio source hashes as provenance.

The initial revisions also accept the specific historical descriptor snapshots
listed in that module. Pipetool verifies results and checks their current inputs
before reusing them. Existing approvals and resumable jobs keep their original
fingerprints. A revision bump drops the historical compatibility for that
operation.

| `uses` | Input ports | `main` output | Settings |
| --- | --- | --- | --- |
| `tripo.studio` | `main` PNG or JPEG, no ports with `settings.prompt`, or `front` plus at least one of `left`, `back`, and `right` | HD `.glb` | Named views select Studio HD multiview and cannot be combined with a prompt. |
| `tripo.studio.smart_mesh` | `main` PNG or JPEG, or no ports with `settings.prompt` | `.glb` | `face_limit` defaults to 5000. `quad` and `texture` default to `false`. Use `model: Nexus-v2.0-20260801` for P2.0. |
| `tripo.studio.low_poly` | `main` GLB | `.glb` | `face_limit` defaults to 10000. `quad` and `do_bake` default to `false`. |
| `tripo.studio.rig` | `main` GLB | Skinned `.glb` | `topology` defaults to `biped` and `spec` to `mixamo`. |
| `tripo.studio.text_to_motion` | None | `.motion` | `segments` requires one to five entries, each with a `prompt` and `duration_seconds` from 1 through 10. |
| `tripo.studio.retarget` | Rigged GLB on `main` and approved Studio motion on `motion` | Skinned `.glb` with embedded animation | To use a Studio preset, put its exact `preset:` ID in `settings.preset` and supply only `main`. |
| `tripo.studio.uv_unwrap` | `main` GLB | `.glb` with UVs | No settings. |
| `tripo.studio.segment` | `main` GLB | Segmented `.glb` | `segmentation_granularity` is `simple`, `balanced` (default), or `detailed`. Studio MCP accepts a granularity setting for segmentation. |
| `tripo.studio.texture` | `main` GLB | Textured `.glb` | `prompt` supplies text guidance. `texture_quality` defaults to `standard` (2K), and `delight` defaults to `false`. |

For example, connect a rig and a generated clip in the recipe's `steps` mapping.

```yaml
  motion:
    uses: tripo.studio.text_to_motion
    settings:
      segments:
        - prompt: Walk forward at a steady pace.
          duration_seconds: 3
    outputs:
      main: walk.motion
  animated:
    uses: tripo.studio.retarget
    inputs:
      main: {step: rig, output: main}
      motion: {step: motion, output: main}
    outputs:
      main: animated.glb
```

The `.motion` file holds Studio's original clip bytes. The retarget processor uses the motion ID saved with the approved candidate. Where an approved Studio model supplies the same bytes as the input, the next Studio processor uses its recorded model ID. Authored or edited GLBs are imported into Studio first. Generated outputs default to manual approval, so approve upstream candidates before building dependent steps.

The `imagegen` and `astra` processors run `codex exec`. Install Codex CLI and authenticate the account to use. Set `CODEX_HOME` in `.pipetool.config` to select an existing authenticated configuration. An empty value uses Codex's default home. `CODEX_EXECUTABLE` accepts a path or a command name on `PATH`. An empty value uses `codex`. Reference generation requires the image generation capability on that account.

To generate a mesh from a prompt, declare a `.py` Astra output and put the brief in `settings.prompt` or `settings.instructions`. Add a `reference` image input for visual guidance. Review the script before approval and link it to `blender.run_script` to build the mesh offline. Direct GLB or Blender output uses a GLB or Blender file on Astra's `main` input. See the [script and mesh recipe](../../README.md#generate-a-blender-script-with-astra).

```powershell
uv run python pipeline.py jobs
uv run python pipeline.py reconcile weapons/iron_longsword --step model --job JOB_ID --task TRIPO_TASK_ID
uv run python pipeline.py reconcile weapons/iron_longsword --step refinement --job JOB_ID --output recovered.blend
```

Rerun the same build from the submitting checkout to resume a recorded Tripo task. Studio looks up a lost import, operation or export response using the original idempotency key before proceeding. If lookup is inconclusive, use `jobs` to identify the interrupted phase and `reconcile --task` to attach its verified task ID. For an interrupted Codex session, verify the recovered file came from that session before attaching it. The next build imports the file for normal review. Use `--abandon` after reconciling a job that should no longer resume. Offline builds can record already downloaded files and reuse accepted results.

## Generate and review alternatives

From the repository root, start the local browser dashboard with the command below. It offers inline image previews, opening other outputs in the default application, approval and rejection, stage and provider job status, and controls for building assets and regenerating stages. It uses the same workspace and provider configuration as the CLI. Keep the terminal running while you use it, and press Ctrl+C when finished. Add `--print-url` to pick a browser yourself.

```powershell
uv run --project pipetool python pipetool/review_gui.py
```

Use regeneration only when a fresh alternative is wanted even if the cached output is current. Check spending authorization first.

```powershell
uv run python pipeline.py regenerate weapons/iron_longsword --step model
uv run python pipeline.py review
uv run python pipeline.py review weapons/iron_longsword --step model --candidate model-007
uv run python pipeline.py review weapons/iron_longsword --step model --candidate model-007 --open
```

List pending candidates with `review`. Inspect the selected comparison, brief, inputs, preview and checks. Confirm the candidate ID matches the version reviewed. Keep manual decisions pending unless authorized to make that decision. If the candidate is stale, inspect the new plan before requesting a replacement.

Use `review --open` when the review filters identify a single pending candidate. Pipetool opens its `main` output in the system's default application. Add `--port NAME` to open another output. The review copy keeps the declared filename and any companion outputs in `pipetool/.cache/review/`. Use `approve` or `reject` to record your decision.

Run only the command corresponding to the decision.

```powershell
uv run python pipeline.py approve weapons/iron_longsword --step model --candidate model-007
uv run python pipeline.py reject weapons/iron_longsword --step model --candidate model-007 --reason "Grip is too short"
```

After rejection, the approved version stays selected. After approval, inspect affected dependents and run `build` for the requested scope. The previous published release remains available until the new snapshot passes every required check.

## Handle human overrides

Run interactive Astra edits as generative steps like Tripo. Reuse matching approved results before spending credits. Never put AI output in `manual/` merely because a person reviewed it.

For a human editing session, create a working copy and capture the selected base hash. Keep the generated original intact.

```powershell
uv run python pipeline.py edit weapons/iron_longsword --step refinement
uv run python pipeline.py conflicts
```

Compare the original base, human edit and replacement base. Continue independent work. Apply only the authorized resolution. For example, to propose the same changes on the replacement base, run

```powershell
uv run python pipeline.py resolve weapons/iron_longsword --step refinement --reapply
```

The offline `--reapply` fixture proposes a merge for non-overlapping UTF-8 line edits. Inspect and approve that candidate before rebuilding. Other choices are `--keep` to retain the old edit, `--replace` to start a working copy from the new base, and `--discard` to remove the override. Use `--file RELATIVE_PATH` when a step has multiple conflicting files. To remove an override outside a conflict, use `uv run python pipeline.py revert weapons/iron_longsword --step refinement` only when requested. Recheck the plan after resolution.

## Verify the result

```powershell
uv run python pipeline.py validate
uv run python pipeline.py status
```

Validate existing assets and check remaining work. Inspect the final preview for the requested change. Report changed outputs, failed checks, pending reviews, blocked work and any prior approved versions still in use.

## Restore a release

```powershell
uv run python pipeline.py restore weapons/iron_longsword --offline
uv run python pipeline.py restore weapons/iron_longsword --offline --revision REVISION_ID
```

The first command restores the current publication under `pipeline/build/<id>/<revision>/` and repairs `current.json`. Use a retained revision ID or unique prefix to materialize an earlier release alongside it. Restoration uses versioned artifacts and works without the local SQLite index.
