# goldbach-harvest

Import CI-verified Goldbach proof modules from
[`CGandGameEngineLearner/goldbach-proofs`](https://github.com/CGandGameEngineLearner/goldbach-proofs)
into your own Lean proof repository, automatically.

A task publisher configures which `source` URLs / task IDs / routes / dynamic-API tasks
belong to their repository. A scheduled GitHub Actions workflow checks `goldbach-proofs`
`main` (and optionally the platform `/api/v1/tasks` API or local batch manifests), finds
tasks whose proof module is present (i.e. proved and verified by the platform CI), verifies
the transitive import closure, and opens a pull request containing those files
byte-for-byte. Every task keeps its original Git author.

- Zero runtime dependencies: Python 3.11+ standard library only (`tomllib`, `urllib`).
- Safe by default: never overwrites differing files, never touches open PR duplicates,
  supports `--dry-run`; publishing happens in isolated temporary git worktrees so the
  target checkout is never left dirty on failure.
- Sparse, blobless upstream checkout in CI (only `research/` is materialized; module blobs
  are fetched on demand), keeping runs fast on the 100k-file upstream repository.
- Works in any repository: no platform-side changes are required.

## Quick start

### Option A — onboard an existing repository

Run these commands from a checkout of `goldbach-harvest` (or add its `src/` directory to
`PYTHONPATH`); `--repo-path` points at the target repository.

```bash
# inspect org repositories (optional; needs a token for private repos / higher API limits)
GH_TOKEN=... python3 src/run_harvest.py onboard inventory \
  --org OurGoldbachProofs --json

# write harvest.toml and .github/workflows/harvest.yml into the target repository
python3 src/run_harvest.py onboard generate \
  --repo-path /path/to/target-repo \
  --source-prefix https://github.com/Visio-Vanitas/buchstab-switching
```

Or open the onboarding pull request directly against GitHub:

```bash
GH_TOKEN=... python3 src/run_harvest.py onboard apply \
  --repo OurGoldbachProofs/some-repo \
  --source-prefix https://github.com/Visio-Vanitas/buchstab-switching
```

Commit the two generated files. The workflow runs twice an hour (minute offset staggered per
repository) and on `workflow_dispatch` (with optional `dry_run` and `adopt_existing` inputs).
A `concurrency` group serializes runs in each repository so overlapping schedules cannot
open duplicate PRs.

### Option B — copy the templates

Copy [`templates/harvest.toml`](templates/harvest.toml) and
[`templates/harvest.yml`](templates/harvest.yml) into the target repository, replacing
`{{PREFIXES}}`, `{{TARGET_DIR}}`, `{{CRON}}` and `{{REF}}` (`v0.2.2`).

Required caller permissions (already in the template):

```yaml
permissions:
  contents: write        # push harvest/<kind>/<run> branches
  pull-requests: write   # open pull requests
  issues: write          # open refuted-task alerts
```

> **Repository setting:** `GITHUB_TOKEN` can only open pull requests when the organization
> (or repository) setting **Allow GitHub Actions to create and approve pull requests** is
> enabled. If you cannot enable it, define a fine-grained token with `contents: write`,
> `pull-requests: write` and `issues: write`, add it as a `HARVEST_TOKEN` secret, and pass
> it from the caller workflow:
>
> ```yaml
> jobs:
>   harvest:
>     uses: OurGoldbachProofs/goldbach-harvest/.github/workflows/harvest-reusable.yml@v0.2.2
>     with:
>       config_path: harvest.toml
>     secrets:
>       token: ${{ secrets.HARVEST_TOKEN }}
> ```

## Configuration (`harvest.toml`)

```toml
[harvest]
source_prefixes = [
  "https://github.com/Visio-Vanitas/buchstab-switching",
]
target_dir = "Harvested"
```

| Key | Default | Meaning |
|---|---|---|
| `source_prefixes` | `[]` | URLs (`https://github.com/owner/repo[/subpath]`) or `owner/repo` shorthand. Matches when `record.source` is the prefix or starts with `prefix/`, `prefix?` or `prefix#`. |
| `source_contains` | `[]` | Case-insensitive substrings matched anywhere in `record.source` (for natural-language sources). |
| `task_id_prefixes` | `[]` | Task ID prefixes (e.g. `L-goldbach-`). |
| `route_ids` | `[]` | Match records whose `route_id` is in the list. |
| `task_ids` | `[]` | Optional explicit allow-list; combined with the other selectors as an AND filter. Supply at least one selector (`source_prefixes`, `source_contains`, `task_id_prefixes`, `route_ids` or `task_ids`). |
| `target_dir` | `Harvested` | Relative directory where modules are mirrored. `lean/Conjectures/...` becomes `<target_dir>/Conjectures/...`. |
| `lock_file` | `<target_dir>/harvest-lock.json` | Ledger of harvested tasks. |
| `upstream_repo` | `CGandGameEngineLearner/goldbach-proofs` | Upstream repository used for commit-author fallback/reporting (`--upstream` points at a local checkout). |
| `base_branch` | inferred | Base branch for harvest PRs. |
| `verified_index_url` | `https://www.goldbach.tech/verified-imports.json` | Trusted-imports digest index; use `"none"` to disable. |
| `require_verified_index` | `false` | If `true`, every closure module must be listed in `verified-imports.json` with a matching digest (index unavailable is an error). |
| `max_closure` | `64` | Maximum size of the transitive `Conjectures.*` closure. |
| `max_tasks_per_pr` | `10` | Split a large ready/needs-shim group into batches of at most this many tasks per branch/PR. |
| `api_base_url` | `""` | Optional platform base URL (e.g. `https://www.goldbach.tech`). Enables reading `GET /api/v1/tasks?status=all` for dynamic-desk tasks, including `verified_proof.entry_file` / `entry_sha256`. |
| `api_desks` | `[]` | Optional desk slugs sent as `desk=` when querying `/api/v1/tasks`. |
| `batch_manifest_paths` | `[]` | Extra local JSON manifests (task object, list, or `{"tasks": [...]}`) relative to the repository root. |
| `aggregate_imports` | `false` | If `true`, maintain `<target_dir>.lean` importing every harvested non-shim module (refuses to overwrite a file without the generated marker; needs-shim modules never touch it). |

## What a run does

1. **Scan upstream** — loads `research/gaps.json`, `research/problems.json`, and
   `research/problems/*/routes/*/tasks/*.json` from `goldbach-proofs` `main`, then merges
   optional `batch_manifest_paths` and (when `api_base_url` is set) paginated
   `GET /api/v1/tasks?status=all` records (when `task_ids` is set, each ID is fetched
   directly from `/api/v1/tasks/<id>` instead). Dynamic task records with `verified_proof`
   are normalized via `verified_proof.entry_file` / `module` / `entry_sha256`.
2. **Match ownership** — keeps records matching any configured selector and not already in
   `harvest-lock.json`.
3. **Classify**:
   - module file exists on `main` → **proved** → harvest candidate;
   - file missing and the record carries a `refutation` (or `status == "refuted"`) →
     **refuted** → alert Issue;
   - file missing while marked `status == "proved"` / `resolved` → blocked as
     `proof_missing_from_upstream`;
   - file missing while the task carries API `verified_proof`, or its
     `entry_sha256` differs from the upstream file → **deferred**
     (`verified_proof_not_in_upstream` / `verified_proof_digest_mismatch`); it is
     retried on the next run instead of aborting or opening a bogus PR;
   - otherwise **open** → ignored.
   A task already in the lock whose source record later carries a refutation (or
   `status == "refuted"`) is NOT silently skipped: it emits a refuted alert Issue
   marked as previously harvested.
4. **Resolve closure** — parses `import` lines (after stripping Lean comments/strings),
   follows every `Conjectures.*` import transitively, allows `Mathlib.*`, and rejects any
   unknown external import.
5. **Verify**
   - every file exists in the upstream checkout under `lean/Conjectures/...` and its
     module name matches its path;
   - static audit rejects `sorry`, `admit`, `axiom`, `native_decide`, `bv_decide`,
     `implemented_by`, `@[extern]`, `sorryAx`, `Lean.ofReduceBool`, `Float`, `set_option
     backward.*`, `partial def`, `initialize`, and `unsafe` outside comments/strings;
   - when a module is listed in `verified-imports.json`, its sha256 must match the index
     digest; unlisted modules are allowed by default (a missing index degrades to a
     warning). Set `require_verified_index = true` to require every module to be listed;
   - dynamic records also check `verified_proof.entry_sha256` when present;
   - upstream git symlinks / submodules (`120000` / `160000`) and filesystem symlinks
     are rejected; paths that differ only by case (within a closure or against existing
     target files) are rejected as case collisions;
   - target tree: matching existing files are kept; differing files or symlinks block the
     task (`target_conflict`). Nothing is ever overwritten;
   - if both the target repository (`lean-toolchain` at root) and upstream
     (`lean/lean-toolchain`) declare a toolchain and they differ, the report includes a
     warning.
6. **Publish** (skipped with `--dry-run`):
   - **ready** modules → branch `harvest/ready/<run-id>` (batched as `-p1`, `-p2`, … when
     a group exceeds `max_tasks_per_pr`), one commit per task using the upstream file's
     original Git author as commit author, then non-draft PR(s);
   - modules importing the GRH baseline (`Main`, `Statements`, `Lib.*`, `New.*`) →
     branch `harvest/needs-shim/<run-id>` (same batching) and **draft** PR(s) (the target
     repository still needs the `grh_show_term` Lean library);
   - **refuted** tasks → one Issue `[goldbach-harvest] refuted: <task-id>`; existing
     issues and open PRs are de-duplicated. Locked tasks that become refuted later also
     produce this alert.

Each task commit adds its own lock file `Harvested/.locks/<task-id>.json` (and the
non-shim aggregate `<target_dir>.lean` when `aggregate_imports = true`) in the same PR, so
parallel ready and needs-shim PRs never touch the same lock file and a merged PR is never
proposed again. If a PR is closed without merging, the next run proposes it again.
Branches are built and pushed in a temporary detached `git worktree` per batch, so a
failed push or API call never leaves the target checkout dirty or switches its branch.
PR bodies above 60 KB automatically fall back to a compact summary (markers preserved);
a body that would still exceed GitHub's 64 KB limit fails with a clear error.

### Lock files

New harvests write one file per task, which makes parallel PRs conflict-free:

```text
Harvested/.locks/L-example-task.json
```

```json
{
  "schema_version": 2,
  "task_id": "L-example-task",
  "module": "Conjectures.Example",
  "source": "https://github.com/owner/repo/blob/sha/file.lean",
  "upstream_commit": "…",
  "needs_shim": false,
  "harvested_at": "2026-12-16T12:00:00Z",
  "files": {
    "Conjectures/Example.lean": "<sha256>"
  }
}
```

`files` keys are relative to `target_dir`; values are the sha256 of the exact file bytes.
Schema: [`schemas/harvest-task-lock.schema.json`](schemas/harvest-task-lock.schema.json).
Legacy single-file `Harvested/harvest-lock.json` (schema_version 1,
[`schemas/harvest-lock.schema.json`](schemas/harvest-lock.schema.json)) is still read and
merged; it is never rewritten, so existing repositories keep working without migration.
Per-task entries take precedence over legacy entries.

For repositories that already contain mirrored files, run once with `--adopt-existing`
(`adopt_existing: true` in the reusable workflow) to record matching files in the lock
without re-copying them. Tasks whose files all exist identically without a lock entry are
reported as blocked (`target_exists`) until adopted.

## Local usage

```bash
# clone/checkout upstream somewhere read-only (sparse checkout is enough)
git clone --depth 1 --filter=blob:none --sparse \
  https://github.com/CGandGameEngineLearner/goldbach-proofs /tmp/goldbach-proofs
git -C /tmp/goldbach-proofs sparse-checkout set research

# verify without changing anything
PYTHONPATH=src python3 -m goldbach_harvest run \
  --config harvest.toml \
  --upstream /tmp/goldbach-proofs \
  --dry-run --json
```

Useful flags: `--adopt-existing`, `--no-pr` (push branches only), `--run-id`, `--json`,
`--fail-on-blocked`. The script also writes `GITHUB_OUTPUT` (`summary`, `pr_ready`,
`pr_needs_shim`, `blocked`) and `GITHUB_STEP_SUMMARY` when those variables are set.

### Event-triggered harvest (`repository_dispatch`)

The generated caller workflow also listens for platform proof events:

```yaml
on:
  repository_dispatch:
    types: [goldbach-proof-proved, goldbach-proof-refuted]
```

When the platform sends a `repository_dispatch` whose `client_payload.task_id` is set,
the workflow passes that single ID as `focus_task_ids` to the reusable workflow and runs
only that task (still subject to normal `source_prefixes` / `task_ids` / `route_ids` matching).
`workflow_dispatch` also accepts an optional comma-separated `focus_task_ids` input for
manual focused runs. Events are treated as thin pings: the consumer still verifies the
upstream `goldbach-proofs` main file/digest; if the proof has not landed yet the task is
deferred and the next scheduled run retries it. The schedule trigger remains as a reliable
fallback for missed events.

Expected platform event fields (minimal): `event_id`, `task_id`, `event_type`
(`task.proved` / `task.refuted`), `module`, `entry_file`, `entry_sha256`, `commit_sha`.
See `--focus-task-id` in the CLI help for local focused runs.

### Materialize locally (`--local-only`)

When you want the verified files in a plain directory without Git commits, branches or
GitHub API writes (no remote or token required), add `--local-only` to `run`:

```bash
PYTHONPATH=src python3 -m goldbach_harvest run \
  --config harvest.toml \
  --repo-root /path/to/plain-output-dir \
  --upstream /tmp/goldbach-proofs \
  --verified-index none \
  --local-only --json > harvest_report.json
```

`--local-only` materializes the same ready and needs-shim tasks as normal publishing:

- writes files byte-for-byte under `<target_dir>/Conjectures/...` (existing differing files
  still block the task; never overwritten);
- writes per-task locks `<target_dir>/.locks/<task-id>.json` (schema v2);
- updates `<target_dir>.lean` with ready modules only when `aggregate_imports = true`;
- performs zero git commands, pushes, PR/Issue API calls;
- returns `publish.mode = "local_only"`, `tasks`, `written_files`, `lock_files`,
  `aggregate_file` in the JSON report (and a compact summary in human output).
- Refuted tasks still appear in the report's top-level `refuted` list, but local-only mode
  does not open Issues; use normal publish mode for alerts.
- Re-running against the same directory is idempotent: written locks mark tasks as
  `locked`, so nothing is rewritten unless upstream/lock state changes.

A real run using `api_base_url = "https://www.goldbach.tech"` + `task_ids` (dynamic tasks,
natural-language sources) harvested 4 tasks / 9 files with 9/9 hashes verified in this mode.

Exit codes: `0` success (blocked tasks are reported), `1` configuration/upstream/API error,
`2` blocked tasks with `--fail-on-blocked`.

## Reusable workflow and action

`.github/workflows/harvest-reusable.yml` is a `workflow_call` workflow pinned by tag or
commit SHA. Third-party actions inside it (`actions/checkout`) are pinned to a full commit
SHA. The upstream checkout is sparse (`research/` only, `blob:none`) and module blobs are
fetched on demand via `git show`; this keeps runs fast on the ~100k-file upstream. Commit
authors fall back to the GitHub commits API when the upstream clone is shallow.
The action [`action.yml`](action.yml) wraps the CLI and can also be used as a step:

```yaml
- uses: OurGoldbachProofs/goldbach-harvest@v0.2.2
  with:
    config: harvest.toml
    upstream: .goldbach-upstream
    dry-run: "false"
  env:
    GH_TOKEN: ${{ github.token }}
```

Leaving `verified-index` empty uses `verified_index_url` from `harvest.toml`.

### `onboard` subcommands

- `onboard inventory --org ORG [--upstream PATH] [--json]` — lists repositories with
  `onboarded` / `partial` / `not-onboarded` status. With `--upstream` it also reports
  `tasks_proved/tasks_total` and a suggested `source_prefix` for sources hosted in the org.
- `onboard generate --repo-path PATH --source-prefix URL` — writes `harvest.toml` and the
  caller workflow into a local checkout (staggered cron derived from the repo name).
- `onboard apply --repo owner/name --source-prefix URL` — opens an onboarding PR on GitHub
  (`--dry-run` validates without writing).

### Integration dry-run

`.github/workflows/integration.yml` is a manual (`workflow_dispatch`) smoke test that calls
the reusable workflow with `dry_run: true` against `.github/harvest-selftest.toml`
(the Visio-Vanitas source prefixes) and the real upstream + `verified-imports.json`. It
exercises the sparse checkout, digest index download (gzip-aware), closure resolution,
audit and author-API path without writing anything:

```bash
gh workflow run integration.yml -R OurGoldbachProofs/goldbach-harvest
```

## Development

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q src tests
```

Tests cover configuration validation, selectors, comment/string stripping, the extended
static audit, closure resolution, strict/optional verified-index checks, dynamic API and
batch-manifest records, HTTP retry/backoff, target conflicts, case collisions and symlink
rejection, adoption, per-task and legacy lock handling, batched publishing, worktree
isolation with failure rollback, deferred API races, locked-task refutation alerts,
aggregate generation, shallow-clone commit-author fallback, toolchain warnings, PR/issue
creation and de-duplication against a mock GitHub API server, gzip index decoding, and
onboarding templates. Run `python3 -m unittest discover -s tests -v` (20 tests).

## Security notes

- Only files present on the public `goldbach-proofs` `main` branch are harvested. Private
  or unverified proofs are never copied.
- Static audit and hash checks are defence in depth; kernel verification and policy
  enforcement remain the responsibility of the Goldbach platform CI that accepted the
  proof. `require_verified_index = true` gives an opt-in stricter digest policy.
- The lock file and PR are the audit trail: every file digest, upstream commit and original
  author is recorded. Commit authors come from the upstream git history, with the GitHub
  commits API as fallback when the upstream checkout is shallow.
- Harvest commits are scoped to the lock file and new files under `target_dir`; the tool
  refuses to run on a repository with uncommitted tracked changes.

## Version

`v0.2.2` — MIT License.
