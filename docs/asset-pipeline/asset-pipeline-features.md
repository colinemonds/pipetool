# Asset pipeline features

**Status — planned.** All features through the acceptance scenarios are required. See the [technical formats](asset-pipeline-formats.md) and [planned operator skill](SKILL.md) for examples.

## Goal

The [CLI implementation plan](implementation-plan.md) maps these requirements to implementation milestones and tests.

Build game-ready assets from approved creative sources. When an input changes, identify and rebuild the affected work, preserve artistic decisions and avoid repeating paid generation. A fresh checkout with the required tools and versioned assets should support a build of the approved game content without paid API calls.

## Declarative asset definitions and dependencies

Authors must be able to define objects, dependencies, processing options and per-step approval policies in versioned files without writing pipeline code. Validate definitions before scheduling work and identify the offending field when a definition is invalid.

Each asset has a stable identity, a type, a creative brief and a set of inputs. Authors can reuse shared workflows and presets, override individual settings and reference outputs from other assets.

Typical workflows include the following stages. Assets can enter the pipeline at an intermediate stage, for example with an artist-supplied reference or model.

| Asset | Typical workflow |
| --- | --- |
| Weapon | Style references and brief → approved weapon image → Tripo model → Blender cleanup → materials, collision, levels of detail and mesh checks → export and preview |
| Humanoid | A-pose references → base mesh → rigging and skinning → skeleton and animation checks → body and face variations → equipment fitting → export and preview |
| Building | Concept and elevations → approved modular components → assembly → scale, opening and collision checks → export and preview |

Users can inspect both the inputs to a step and the assets that consume its results. Shared dependencies are built once. Missing inputs and circular dependencies are reported with the affected paths before dependent work starts.

## Incremental builds

- Compare ordinary file content hashes. Touching a file or switching branches without changing its contents should have no effect. Geometry, skeleton and material data inside a single file are treated as one input for now.
- Track the inputs each step actually uses, including prompts, settings, presets, processing scripts and relevant tool or model versions. Unrelated changes leave cached work valid.
- Reuse a previous successful result when its inputs still match and its outputs can be verified. Restore missing outputs from a matching cache or versioned copy when available.
- Distinguish a step that must run from a downstream step that *may* need to run. After rebuilding, propagate changes only to consumers of changed outputs. An unchanged output stops that branch of the rebuild unless another input changed.
- Keep generated artifacts immutable. Report unexpected in-place changes and preserve the changed bytes for inspection before restoring a verified copy. Never infer authorship or approval from a file change.
- Track validation against the exact inputs and checks used. A changed model requires fresh applicable checks even if the previous model passed. A change to a check alone should not regenerate the model.

## Three kinds of work

| Step | When inputs change | What allows dependent work to proceed |
| --- | --- | --- |
| Reproducible processing | Rerun automatically or reuse a verified result | Successful processing and required checks |
| Generative work | Produce a candidate with the configured provider | Acceptance under the step's review policy |
| Human override | Compare the selected base file with the base the human edited | Matching base hashes or explicit conflict resolution |

Tripo generating a sword and Astra refining its crossguard in Blender are both generative steps. Give each its own instructions, inputs, provider usage records where available, cached candidates and approval policy. Running a deterministic Blender script is reproducible processing regardless of who wrote it.

Manual approval records a decision. Only a human modifying the artifact creates a manual override. A build without human overrides can regenerate unattended when the configured accounts and approval policies permit.

## Result reuse and human overrides

Keep a persistent lookup from each input fingerprint to one or more results. Verify the files and respect the asset's selection and approval history when reusing a result. Returning to a previously approved input should reuse the available approved output without another paid request. Generating an alternative must preserve earlier results.

Every step supports a separate human working copy. Record the base hash when editing starts. Only changed copies count as overrides. Downstream steps hash the effective file, using the human edit when its base matches and the selected generated file otherwise if no override exists.

When a selected base changes under an override, block the affected branch and retain the last usable build. Show the original base, human edit and new base. Let the user discard the edit, explicitly keep it against the new base, reapply the changes or replace the edit. Preserve the decision and original provenance. AI-assisted reapplication produces a reviewable candidate and cannot silently resolve a conflict.

## Planning and execution

Users can build one asset, a group or all outdated assets. Before execution, a plan shows current results, definite and possible rebuilds, reasons, dependencies, review points and blocked work. It identifies external calls and estimates credits and duration where known. Planning incurs no generation charges.

Users can request an offline build. Online generation uses the configured accounts and their spending controls. Continue independent work when a provider step is blocked. Record submitted jobs so the same checkout can resume without submitting duplicate paid requests. If a job's outcome is uncertain, resolve its status before retrying.

## Candidate review and approval controls

The command line must let users list pending reviews, compare a candidate with the approved version, and approve or reject a specific candidate with a recorded decision. Show the asset, step, candidate identity and check results before approval. Refuse promotion if the candidate changed, its inputs are outdated or required checks failed. Manual approval gates must also apply to batch builds. Automatic approval never grants permission to spend credits.

Creative steps support explicit review or automatic acceptance according to their configured policy. Users can request another candidate even when inputs are unchanged. Keep alternatives separate from approved outputs and show comparable previews, input changes and validation results.

Rejecting a candidate leaves the approved build intact. Accepting a changed candidate triggers downstream work. If the inputs have changed again during review, flag the candidate as outdated before promotion. Clearly distinguish the last approved build from progress toward the requested revision.

Required checks gate publication of the new result. A failure identifies the affected step and preserves the last usable version. Users can resume from the failed or blocked step after resolving the issue.

## Version history and reproducibility

Keep creative sources and expensive or irreplaceable intermediates in version control. This includes approved images, raw generated models used in production, edited Blender sources, rigged masters, authored animations and generated textures. Keep prompts, settings, dependencies, generation identifiers, versions, input and output hashes and approval decisions with each asset's build history.

Cheap, reproducible outputs such as generated collision meshes, previews and exports may stay in a disposable cache. Clearing that cache must never erase the only copy of approved creative work. Restoring an earlier revision should recover its matching sources and approved intermediates without relying on an external provider to reproduce them.

## Acceptance scenarios

| Change or event | Expected result |
| --- | --- |
| Build twice with identical inputs | The second build performs no generation or processing. |
| Approve a changed sword reference | Plan a new model candidate. Keep the current sword usable during review. After approval, rebuild affected processing, checks, export and preview. |
| Replace a rigged human model | Rerun skeleton and animation compatibility checks. Flag human overrides whose bases changed. Block publication of affected variants until required checks pass. |
| Change the input to a manually approved Astra refinement | Reuse a matching result or generate a candidate through the configured account. Apply the review policy without creating a human edit conflict. |
| Edit the refined sword by hand | Rebuild consumers of the edited file. Leave Tripo and Astra results intact. |
| Accept a different refinement under a human edit | Block affected consumers until reconciliation. Byte-identical regeneration needs no reconciliation. |
| Switch references from A to B and back to A | Recover the previously approved result for A when available, even after rebuilding the local index. |
| Change leather armor shared by two bandits | Rebuild affected outfits and checks. Leave unequipped characters and the shared body untouched. |
| Update a cleanup script that produces byte-identical output | Rerun cleanup and reuse downstream results whose other inputs are unchanged. |
| Change only preview lighting | Render new previews without repeating model generation or validation. |
| Interrupt a paid generation request | Recover the existing job and its result without a duplicate charge. |
| Reject a replacement for a hand-edited sword | Preserve the approved sword, its edits and its dependent outputs. Show the pending change separately. |
| Clear the cache and build an approved revision offline | Reconstruct disposable outputs from versioned inputs without paid generation. |

## Later enhancements

A future visual browser could display dependency graphs, comparisons and build progress alongside the existing command-line workflow. More granular change detection within model files can be reconsidered if ordinary file hashes cause costly rebuilds.
