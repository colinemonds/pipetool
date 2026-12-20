# Asset pipeline implementation plan

**Draft, CLI only.** Implement the [required behavior](asset-pipeline-features.md) in Python. Use [object and lock formats](asset-pipeline-formats.md) and [YAML recipes](recipe-format.md) as the public interface. The [operator skill](SKILL.md) lists the planned commands. No server, graphical interface, distributed workers or geometry-aware hashing in v1.

## 1. Repository and process model

Use sibling directories in the asset project. `pipeline/` holds asset pipeline definitions, metadata and content. `pipetool/` holds the Python CLI, dependencies, tests and local runtime state. Paths below are relative to the asset project root. Configure Git LFS for large versioned artifacts in the asset project.

| Path | Ownership and lifetime |
| --- | --- |
| `pipetool/pipeline.py`, `pipetool/pyproject.toml`, `pipetool/uv.lock` | Thin CLI launcher, dependency metadata and pinned Python environment |
| `pipetool/core/`, `pipetool/generators/`, `pipetool/processors/`, `pipetool/validators/` | Python orchestration, provider adapters, Blender scripts and checks |
| `pipeline/recipes/`, `pipeline/presets/`, `pipeline/art/styles/`, `pipeline/art/references/` | Versioned YAML and artistic sources |
| `pipeline/assets/<id>/asset.yaml`, `asset.lock.json` | Human definition and machine-managed selection, decisions and publication history in the same asset directory |
| `pipeline/assets/<id>/<step>/generated/` | Ignored materialized copies of immutable results, never edit in place |
| `pipeline/assets/<id>/<step>/manual/` | Versioned human edits and manual.yaml only for changed files |
| `pipeline/records/<fp[:2]>/<fp>/<result_id>.json` | Versioned immutable result manifests for persistent results |
| `pipeline/artifacts/<hash[:2]>/<hash>` | Versioned immutable bytes, keyed by SHA-256, with extension restored on materialization |
| `pipetool/.cache/pipeline.sqlite`, `pipetool/.cache/artifacts/`, `pipetool/.cache/candidates/`, `pipetool/.cache/tmp/` | Ignored disposable index, cheap results, previews and scratch |
| `pipetool/.cache/jobs/` | Ignored durable local journal of active submissions and filesystem transactions. Exclude from cache cleanup |
| `pipeline/build/<id>/` | Ignored materialized releases and current publication pointer |
| `pipetool/tests/` | Fixtures, fake adapters, integration and recovery tests |

Extend ignore rules at implementation time. Track large original and manual binaries with appropriate LFS patterns, keeping YAML and JSON as text. Detect unresolved LFS pointers before hashing. Never auto-commit. Preserve all bases referenced by manual edits, all paid alternatives and the bytes needed for offline restoration. Treat any supposedly reproducible output that varies across clean runs as persistent until repeatability is established.

Use Python 3.12+, uv, argparse, pathlib, hashlib, sqlite3, graphlib, ruamel.yaml in safe mode, Pydantic for strict versioned models, portalocker for workspace locking and pytest. Pin resolved versions. Keep the Python project self-contained in `pipetool/`, including its ignored `.venv/` and test caches. Use `pipeline.py` as a thin launcher and import the sibling packages from the project directory. Derive the repository root from `Path(__file__).resolve().parents[1]` in the launcher and pass it to the application. Resolve the data root as `repo_root / "pipeline"` and the tool root as `repo_root / "pipetool"` independently of the working directory. Asset IDs remain relative to `pipeline/assets/`. Test both `uv run python pipeline.py status` inside `pipetool/` and `uv run --project pipetool python pipetool/pipeline.py status` at the repository root. Both must discover the same assets and use the same cache.

Look for `.pipetool.config` in the invocation directory or use `--config PATH`. Resolve relative paths from the configuration file's directory. Open the credential file selected by `API_SECRETS_FILE` only when an online adapter needs it. Never serialize secret values, authenticated URLs or raw provider payloads.

## 2. CLI and planning

Parse commands into typed requests and share services across CLI handlers. Return human-readable summaries by default. Support `--json` with version, command, targets, ordered step actions, reasons, dependencies, cost bounds by unit, issues and final status. Progress goes to stderr. Exit 0 for successful inspection or completed work, 2 for invalid usage/configuration, 3 for blocked builds, 4 for execution or validation failures. Report independent failures together, with failure taking precedence over blocked work.

- `status`, `plan`, `explain`, `dependents` and `graph` never submit jobs or change selection. Render text or DOT. Show changed input roles and old/new hashes. Mark consumers conditional until new bytes are known.
- `build [id ...]` selects the named assets and upstream prerequisites, defaulting to all assets. Accept multiple IDs for a group. Report downstream assets left stale outside scope. `validate` checks existing effective results without generating missing ones. `regenerate ID --step NAME` bypasses reuse for one candidate and preserves prior selections.
- `review`, `approve`, `reject`, `edit`, `conflicts`, `resolve` and `revert` follow the [operator examples](SKILL.md). Review prints IDs, provenance, check results, comparable preview paths and differences. Refuse ambiguous IDs. Preview rendering is local. No browser required.
- Add `cache rebuild` to replace the derived index after verifying manifests and `cache clean` to remove only disposable unreferenced objects. Show a dry run before removal. Never remove tracked objects, manual files, active journals or uncommitted results.

Discover assets, validate and compile the [recipe graph](recipe-format.md), then visit ready nodes in stable asset/step order. Start with one writer and serial execution. Use short critical sections around state changes. Release locks during remote waits. Re-read the workspace revision, input hashes, selection and pending jobs on resumption. Run unaffected branches when another is blocked. Do not rely on provider availability during planning.

## 3. Fingerprinting and result selection

1. Stream file bytes through SHA-256. For each data edge resolve the selected output and overlay a human edit only when its base matches. Reject missing or corrupted files. Keep paths for diagnostics.
2. Build a typed descriptor with fingerprint schema version, processor ID and revision, resolved settings, model/tool identities, script and declared dependency hashes, input hashes keyed by port, and output contract. Include prompts, seeds and relevant environment settings. Include filenames only when meaningful to that processor. Normalize schema-defined number types. Retain list order and exact prompt content.
3. Hash UTF-8 bytes from Python `json.dumps(descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)`. Exclude timestamps, credentials, asset ID unless semantically used, approvals, job IDs, cost, validation gates and unrelated settings. Pin golden vectors for cross-platform consistency.
4. Check the current selection, then the latest still-approved result for this asset, step and fingerprint, then verified alternatives. Never silently revive a rejection or inherit another asset's approval. Offer unreviewed alternatives under local policy. With only rejected candidates, require explicit regeneration. Pinning a candidate preserves its identity for matching inputs. Flag it as stale when inputs change.
5. Verify output hashes on retrieval. Missing paid bytes trigger restoration instructions before any new charge. If fresh work is needed, run the configured provider, verify the output contract and run independent candidate checks. Recompute affected consumers from effective bytes. Revalidate changed checks even on cache hits. Two different results for a deterministic fingerprint are a reproducibility failure.

## 4. Durable records and SQLite cache

An immutable result manifest records `version: 1`, globally unique `result_id` (UUID), `fingerprint`, the full canonical `descriptor`, `created_at` (UTC), `kind`, `origin` (asset and step), `outputs` keyed by port with filename, sha256 and size, plus optional provider, task ID and usage by unit. Use the result ID as the candidate ID for new jobs. Store the same manifest beside disposable results under `pipetool/.cache/artifacts/records/`. Rehash descriptor and files before indexing. A result is independent of its review status.

Extend the [lockfile](asset-pipeline-formats.md) with `pending` entries (step, candidate, fingerprint, expected output hashes and check references), `resolutions` (step, file, strategy, old/new base, edit before/after, actor and UTC time) and `published` (revision ID, accepted result IDs, effective hashes, check fingerprints and target hashes). Persist the accepted revision's input snapshot or immutable references sufficient to reproduce it. Keep immutable copies of published human edits too. A changed working definition or selection cannot overwrite the last passing snapshot. Store accepted deterministic results with their manifest if the snapshot needs them offline.

Use the following initial schema for the local index. No authoritative state lives only in SQLite.

```sql
PRAGMA foreign_keys = ON;
CREATE TABLE objects (
  hash TEXT PRIMARY KEY CHECK(length(hash)=64),
  size INTEGER NOT NULL CHECK(size>=0),
  storage TEXT NOT NULL CHECK(storage IN ('persistent','local'))
);
CREATE TABLE results (
  id TEXT PRIMARY KEY,
  fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
  manifest TEXT NOT NULL UNIQUE,
  processor TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX lookup ON results(fingerprint, created_at, id);
CREATE TABLE outputs (
  result_id TEXT NOT NULL REFERENCES results(id) ON DELETE CASCADE,
  port TEXT NOT NULL,
  filename TEXT NOT NULL,
  hash TEXT NOT NULL REFERENCES objects(hash),
  PRIMARY KEY(result_id, port)
);
CREATE INDEX consumers_of_object ON outputs(hash);
CREATE TABLE selections (
  asset TEXT NOT NULL, step TEXT NOT NULL,
  result_id TEXT NOT NULL REFERENCES results(id),
  lock_hash TEXT NOT NULL,
  PRIMARY KEY(asset, step)
);
PRAGMA user_version = 1;
```

Derive file locations from storage class and hash. Prefer persistent storage if both copies exist. Join results to outputs and objects by fingerprint, never enforce uniqueness on fingerprint. Read approvals and overrides from workspace files. Invalidate selections when lock hashes differ. Index new immutable manifests incrementally, dropping stale entries when files disappear on branch switches. Rebuild on missing, incompatible or corrupt DB using a fresh temporary database under the workspace lock. Report missing artifacts separately from cache misses. Use foreign keys on every connection, a busy timeout, parameterized SQL and short transactions. Close connections before replacing the DB on Windows.

## 5. Jobs, changes and recovery

- `--offline` prohibits network requests, including polling and starting Codex. Online builds may start eligible jobs with the configured provider accounts. Operators manage spending through those accounts. Pipeline spend caps and reservations are deferred. Report estimates and actual usage where available, keeping tokens, currency and provider credits in their original units. Report unavailable estimates as unknown.
- Before a billable call persist an atomic journal entry with schema version, request UUID, run ID, workspace/asset/step, fingerprint, provider, state and optional remote ID. Transition through prepared, submitting, submitted, downloaded and recorded or failed/uncertain. Use the request UUID for idempotency where supported. Resume known tasks with bounded backoff. An ambiguous timeout requires provider reconciliation before any resubmission. The checkout that submits a job also processes it. Preserve its journal until reconciliation, including during cache rebuilds.
- Stage files on the destination volume. Hash, flush, verify and install immutable objects before writing manifests. Use independent copies for editable files. Never expose a writable hard link to an immutable object. Write metadata to temporary siblings, flush and replace atomically. Journal multi-file changes with expected old and new hashes. On restart finish or roll back interrupted changes without overwriting subsequent edits. Commit SQLite changes last. Reindex after an interrupted cache write.
- Review remains bound to exact candidate bytes and current inputs. Recheck under lock before promotion. Reject stale, failed or changed candidates. Append the decision, update the selected step and invalidate affected consumers. A human edit is a separate overlay. On changed base retain all three files and resolve only with an explicit choice. An AI reapplication consumes all three versions and instructions, creates a paid candidate under normal rules and requires review. Preserve human provenance and record the accepted reconciliation against the new base.
- Publish per asset only when all required targets and checks pass for the same snapshot. Stage a release in `pipeline/build/<id>/<revision>/`. Commit the lockfile's published snapshot as the authority, then atomically replace a small current-pointer file. Repair stale pointers from the lock on recovery. A failed build keeps the last passing release available. Restore it offline from its snapshot when the build directory is empty.

## 6. Implementation order and exit tests

| Milestone | Deliverable | Exit test |
| --- | --- | --- |
| 1. Configuration and graph | CLI, schemas, presets, two recipes, file sources and graph diagnostics | Plan both fixtures with fake tools. Reject cycles, unknown fields, missing ports and unsafe paths. The bandit skips local generation. |
| 2. Local incremental builds | Hashing, immutable store, manifests, SQLite, fake deterministic processors | An unchanged build runs nothing. Rebuild after deleting SQLite. Exercise multi-output reuse, corruption, byte-identical changes and A → B → A. |
| 3. Review and publication | Fake nondeterministic jobs, decisions, checks, human overrides and release snapshots | Reject stale approvals, retain multiple candidates, exercise all four conflict resolutions, recover a previous release offline. |
| 4. Provider execution | Recoverable job runner, Tripo image-to-model API, Codex CLI adapters for Astra and reference images | Prove recovery with fake adapters. In opt-in smoke tests, turn an authored image into a Tripo GLB, generate a reference PNG, and have Astra edit a staged model. Import each result through normal candidate review and reuse it offline. |
| 5. Production asset workflows | Tripo rigging, Blender processors, skeleton and motion checks, configurable performance targets | Run a sword and a shared character variant end to end. Change the sword reference, rig, armor and clips separately and compare executed steps against the plan. |
| 6. Release verification | Clean checkout and recovery tests on Windows, documented CLI examples | Run every [acceptance scenario](asset-pipeline-features.md), exercise concurrent invocations, verify independent work after failure and rebuild approved assets offline with LFS files present. |

Use temporary repositories and mock providers in routine tests. Keep live requests opt-in. Test CLI exit codes and structured output, redact credentials from fixtures, and keep the operator skill synchronized with verified commands.

### Milestone 2. Local incremental builds

1. Establish the missing graph foundation. Load strict v1 definitions and recipes, resolve presets and file sources, and compile reachable local and cross-asset edges in stable order. Keep dependency-only edges separate from data ports. Register fixture processors explicitly and report unavailable integrations as blocked.
2. Share a read-only planning service across inspection commands. Report each step's action, input hash changes, dependencies and reason in text and versioned JSON. When an upstream step needs fresh execution, mark consumers conditional until its output hashes are known. Group builds include upstream prerequisites and report affected downstream assets outside the requested scope.
3. Hash bytes and fingerprint the resolved processor contract. Run deterministic fixture processors in isolated scratch directories. Verify every output before installing immutable objects and manifests. Materialize independent copies and write selections atomically. Use a single local workspace writer.
4. Treat SQLite as a derived lookup. Rebuild it from verified manifests when needed and provide an explicit rebuild command. Validate selected artifacts on reuse, recover missing disposable local outputs through deterministic execution, and report corruption. Exercise reuse both across assets and across A → B → A input changes.
5. Test the public CLI with temporary workspaces. Cover multiple outputs, byte-identical changes, index deletion, corruption, conditional planning, and independent work after a blocked or failed branch. Keep fixture runs offline and defer candidate review, publication, paid execution and real tool adapters to their milestones.

### Milestone 3. Review and publication

1. Add an offline fixture generator that produces different bytes on each execution. Keep candidate manifests and artifacts in versioned storage. Resolve selections through current inputs, asset-local decisions and current check results. Keep explicit regeneration pending until review and preserve the existing selection.
2. Record pending candidate identity, output hashes and check receipts in the lockfile. Show candidate and selected files side by side in CLI output. Recheck inputs, dependencies, bytes and checks under the workspace lock before approval. Rejection records the decision while leaving the selected result available.
3. Use per-step manual copies as overlays over matching generated bytes. Keep original bases and edits in the artifact store when reconciling. Exercise discard, keep, replace and fixture-assisted reapply. Require a second review before applying the proposed reconciliation.
4. Publish a content-addressed asset snapshot after all targets and prerequisites pass together. Preserve target bytes and provenance offline, including effective human edits. Install the release before committing its snapshot, then update the current pointer. Restore published releases from the lockfile after deleting local build output and cache.
5. Test stale and failed approval, A → B → A selection, rejection across rebuilds, all conflict resolutions, and last-passing release recovery.

#### Possible follow-up for Astra previews

Evaluate a combined review for a pending Astra Blender script and the mesh it produces. Render the preview in an isolated Blender process without promoting the candidate. Keep the script and its preview tied to the same input hashes. Allow reviewers to reject the preview and regenerate the script that produced it while keeping the previous selection active.

### Milestone 4. Provider execution

The job runner, Tripo REST and Studio MCP adapters, and Codex adapters are implemented and covered by offline tests. Authenticated smoke tests will verify the provider accounts and image generation capability.

1. Implement a shared job runner and test it with a fake asynchronous provider and a fake Codex subprocess. Persist request state before submission, save remote IDs as soon as they are available, and release the workspace lock during waits. On restart, revalidate the input fingerprint and resume recorded work. Test interruption before and after submission, lost responses, interrupted downloads, concurrent invocations in one checkout and offline operation. Leave uncertain submissions for reconciliation.
2. Implement Tripo image-to-model first. Use an authored reference image to exercise upload, asynchronous task creation, status polling and GLB download independently of image generation. Validate the downloaded GLB and save its bytes, manifest and task provenance before exposing the candidate. A successful repeat build should reuse it without another submission. [Tripo API quick start](https://developers.tripo3d.ai/en/docs/quick-start)
3. Implement a Codex subprocess adapter for Astra. Run `codex exec --json` with a configured Astra model, staged inputs, an isolated job directory and a structured response that names the expected output. Pass `CODEX_HOME` from the local pipetool config to the child process when configured. Use a separately authenticated Codex home when selecting an account. Keep auth, local paths and raw event logs out of committed records. Confirm session recovery behavior on the installed CLI and stop for reconciliation if interruption leaves the outcome unclear. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Codex environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables) · [Codex authentication](https://learn.chatgpt.com/docs/auth)
4. Verify that the selected Codex account exposes image generation in `exec` and can hand back a valid PNG in the job directory. Use the same candidate import path. If that capability is unavailable, choose explicitly between an authored reference and a separately configured Image API adapter. Validate declared files and run candidate checks before review or selection. [Codex image generation](https://learn.chatgpt.com/docs/image-generation)
5. Use `tripo.studio` when the asset should use Studio credits. Connect directly to the hosted MCP endpoint with OAuth. Journal separate idempotency keys for generation and export, retain their task IDs, and look up uncertain requests before continuing. Use an asset with an authored reference image to smoke-test signed image upload, GLB export, manual review and offline reuse. `tripo` remains the developer REST processor. [Tripo Studio MCP guide](https://www.tripo3d.ai/product-doc/studio/mcp/mcp-guide)
6. Studio Smart Mesh, Smart Low Poly, rigging, text-to-motion, retargeting and UV unwrap are available as separate [recipe processors](SKILL.md#choose-a-studio-processor) on the shared OAuth connection. The runner refreshes the token on demand, reuses recorded Studio model and motion IDs from approved inputs, and journals GLB import, processing and export separately. The live tool schemas and the offline workflow have been checked. Paid runs of the new processors and skeleton compatibility against the example GLB remain to be verified.

## 7. Integration decisions

| Area | Decision |
| --- | --- |
| Image generation and Astra | Use Codex CLI for Astra and verify the image generation path on the selected account. Configure the Codex home locally for account selection. |
| Spending | Operators configure spending limits on their accounts or credentials where supported. Defer pipeline caps and reservations. |
| Export and rigging | Use GLB and meters as starting points and make performance targets configurable in presets. Request `rig_type: biped` and `spec: mixamo` explicitly with a pinned Tripo rigging model. Use the sample GLB as the baseline for joint names and hierarchy. [Tripo auto rigging](https://developers.tripo3d.ai/en/docs/animations-rig) |
| Checkout ownership | The checkout that submits a job polls it, verifies the result and records it. |
| Rejected paid results | Keep them in versioned storage until manually pruned. Automated cleanup can come later. Preserve bytes referenced by selections, releases and human edits. |

### Tripo export available for rig and motion tests

The [sample GLB](../examples/tripo_example_model.glb) contains one skinned mesh and 65 joints named with the `mixamorig:` prefix. The rig starts at `mixamorig:Hips` under the `Armature` node. The file supplies joint parentage, local transforms, 65 inverse bind matrices, and vertex joint indices and weights. Use this file as the reference fixture for the Mixamo skeleton and animation validators. During rigging integration, compare a fresh export from the pinned provider model against the fixture's joint names and parent relationships.

The GLB embeds seven clips. `angry_01`, `idle`, `run`, `box_02`, `walk`, `look_around` and `box_01` each contain translation, rotation and scale channels for all 65 joints. The walk and run clips have essentially no horizontal hip travel, so use them as in-place locomotion fixtures. Use the sample's transforms as reference data for this rig. Character dimensions, compatibility across body shapes and game-specific motion requirements still need production validation.
