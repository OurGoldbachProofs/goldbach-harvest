# goldbach-harvest

Import CI-verified Goldbach proof modules from
[`CGandGameEngineLearner/goldbach-proofs`](https://github.com/CGandGameEngineLearner/goldbach-proofs)
into your own Lean proof repository, automatically.

A task publisher configures which `source` URLs belong to their repository. A scheduled
GitHub Actions workflow checks `goldbach-proofs` `main`, finds tasks whose proof module is
present (i.e. proved and verified by the platform CI), verifies the transitive import
closure, and opens a pull request containing those files byte-for-byte. Every task keeps
its original Git author.

- Zero runtime dependencies: Python 3.11+ standard library only (`tomllib`, `urllib`).
- Safe by default: never overwrites differing files, never touches open PR duplicates,
  supports `--dry-run`.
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

### Option B — copy the templates

Copy [`templates/harvest.toml`](templates/harvest.toml) and
[`templates/harvest.yml`](templates/harvest.yml) into the target repository, replacing
`{{PREFIXES}}`, `{{TARGET_DIR}}`, `{{CRON}}` and `{{REF}}` (`v0.1.0`).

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
>     uses: OurGoldbachProofs/goldbach-harvest/.github/workflows/harvest-reusable.yml@v0.1.0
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
| `source_prefixes` | required | URLs (`https://github.com/owner/repo[/subpath]`) or `owner/repo` shorthand. A task matches when its `source` URL is the prefix or starts with `prefix/`, `prefix?` or `prefix#`. |
| `target_dir` | `Harvested` | Relative directory where modules are mirrored. `lean/Conjectures/...` becomes `<target_dir>/Conjectures/...`. |
| `task_ids` | `[]` | Optional allow-list of explicit task IDs. |
| `lock_file` | `<target_dir>/harvest-lock.json` | Ledger of harvested tasks. |
| `upstream_repo` | `CGandGameEngineLearner/goldbach-proofs` | Reported upstream repository (`--upstream` points at a local checkout in CI). |
| `base_branch` | inferred | Base branch for harvest PRs. |
| `verified_index_url` | `https://www.goldbach.tech/verified-imports.json` | Trusted-imports digest index; use `"none"` to disable. |
| `max_closure` | `64` | Maximum size of the transitive `Conjectures.*` closure. |

## What a run does

1. **Scan upstream** — loads `research/gaps.json`, `research/problems.json`, and
   `research/problems/*/routes/*/tasks/*.json` from `goldbach-proofs` `main`.
2. **Match ownership** — keeps records whose `source` matches `source_prefixes` and are not
   already in `harvest-lock.json`.
3. **Classify**:
   - module file exists on `main` → **proved** → harvest candidate;
   - file missing and the record carries a `refutation` → **refuted** → alert Issue;
   - otherwise **open** → ignored.
4. **Resolve closure** — parses `import` lines (after stripping Lean comments/strings),
   follows every `Conjectures.*` import transitively, allows `Mathlib.*`, and rejects any
   unknown external import.
5. **Verify**
   - every file exists in the upstream checkout under `lean/Conjectures/...` and its
     module name matches its path;
   - static audit rejects `sorry`, `admit`, `axiom`, `native_decide`, `implemented_by`,
     `@[extern]`, `sorryAx`, `unsafe` declarations outside comments/strings;
   - when a module is listed in `verified-imports.json`, its sha256 must match the index
     digest (unlisted modules are allowed — the trusted index does not list every module
     on `main`; a missing index degrades to a warning);
   - target tree: matching existing files are kept; differing files or symlinks block the
     task (`target_conflict`). Nothing is ever overwritten.
6. **Publish** (skipped with `--dry-run`):
   - **ready** modules → branch `harvest/ready/<run-id>`, one commit per task using the
     upstream file's Git author as commit author, then a non-draft PR;
   - modules importing the GRH baseline (`Main`, `Statements`, `Lib.*`, `New.*`) →
     branch `harvest/needs-shim/<run-id>` and a **draft** PR (the target repository still
     needs the `grh_show_term` Lean library);
   - **refuted** tasks → one Issue `[goldbach-harvest] refuted: <task-id>`; existing
     issues and open PRs are de-duplicated.

Each task commit updates `harvest-lock.json` in the same PR, so a merged PR is never
proposed again. If a PR is closed without merging, the next run proposes it again.

### Lock file

```json
{
  "schema_version": 1,
  "tasks": {
    "L-example-task": {
      "module": "Conjectures.Example",
      "source": "https://github.com/owner/repo/blob/sha/file.lean",
      "upstream_commit": "…",
      "needs_shim": false,
      "harvested_at": "2026-12-16T12:00:00Z",
      "files": {
        "Conjectures/Example.lean": "<sha256>"
      }
    }
  }
}
```

`files` keys are relative to `target_dir`; values are the sha256 of the exact file bytes.
Schema: [`schemas/harvest-lock.schema.json`](schemas/harvest-lock.schema.json).

For repositories that already contain mirrored files, run once with `--adopt-existing`
(`adopt_existing: true` in the reusable workflow) to record matching files in the lock
without re-copying them. Tasks whose files all exist identically without a lock entry are
reported as blocked (`target_exists`) until adopted.

## Local usage

```bash
# clone/checkout upstream somewhere read-only
git clone --depth 1 https://github.com/CGandGameEngineLearner/goldbach-proofs /tmp/goldbach-proofs

# verify without changing anything
PYTHONPATH=src python3 -m goldbach_harvest run \
  --config harvest.toml \
  --upstream /tmp/goldbach-proofs \
  --dry-run --json
```

Useful flags: `--adopt-existing`, `--no-pr` (push branches only), `--run-id`, `--json`,
`--fail-on-blocked`. The script also writes `GITHUB_OUTPUT` (`summary`, `pr_ready`,
`pr_needs_shim`, `blocked`) and `GITHUB_STEP_SUMMARY` when those variables are set.

Exit codes: `0` success (blocked tasks are reported), `1` configuration/upstream/API error,
`2` blocked tasks with `--fail-on-blocked`.

## Reusable workflow and action

`.github/workflows/harvest-reusable.yml` is a `workflow_call` workflow pinned by tag or
commit SHA. Third-party actions inside it (`actions/checkout`) are pinned to a full commit
SHA. The action [`action.yml`](action.yml) wraps the CLI and can also be used as a step:

```yaml
- uses: OurGoldbachProofs/goldbach-harvest@v0.1.0
  with:
    config: harvest.toml
    upstream: .goldbach-upstream
    dry-run: "false"
  env:
    GH_TOKEN: ${{ github.token }}
```

### `onboard` subcommands

- `onboard inventory --org ORG [--upstream PATH] [--json]` — lists repositories with
  `onboarded` / `partial` / `not-onboarded` status. With `--upstream` it also reports
  `tasks_proved/tasks_total` and a suggested `source_prefix` for sources hosted in the org.
- `onboard generate --repo-path PATH --source-prefix URL` — writes `harvest.toml` and the
  caller workflow into a local checkout (staggered cron derived from the repo name).
- `onboard apply --repo owner/name --source-prefix URL` — opens an onboarding PR on GitHub
  (`--dry-run` validates without writing).

## Development

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q src tests
```

Tests cover configuration validation, source matching, comment/string stripping, static
audit, closure resolution, verification-index mismatch, target conflicts, adoption, branch
and lock generation, commit authorship, PR/issue creation and de-duplication against a mock
GitHub API server, and onboarding templates.

## Security notes

- Only files present on the public `goldbach-proofs` `main` branch are harvested. Private
  or unverified proofs are never copied.
- Static audit and hash checks are defence in depth; kernel verification and policy
  enforcement remain the responsibility of the Goldbach platform CI that accepted the proof.
- The lock file and PR are the audit trail: every file digest, upstream commit and original
  author is recorded. Commit authors come from the upstream git history, with the GitHub
  commits API as fallback when the upstream checkout is shallow.
- Harvest commits are scoped to the lock file and new files under `target_dir`; the tool
  refuses to run on a repository with uncommitted tracked changes.

## Version

`v0.1.0` — MIT License.
