"""Git and GitHub operations for publishing harvested modules."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .core import (
    AGGREGATE_MARKER,
    Config,
    HarvestError,
    HTTPRequestError,
    Plan,
    TaskPlan,
    lock_entry,
    request_with_retries,
    write_lock,
)

TASK_MARKER = "<!-- goldbach-harvest:task:{} -->"


class PublishError(HarvestError):
    pass


def _run_git(repo_root: Path, args: list[str], *, env: dict[str, str] | None = None) -> str:
    full_env = os.environ.copy()
    full_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        text=True,
        capture_output=True,
        env=full_env,
    )
    if proc.returncode != 0:
        raise PublishError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def ensure_clean_tracked_tree(repo_root: Path) -> None:
    status = _run_git(repo_root, ["status", "--porcelain", "--untracked-files=no"])
    if status:
        raise PublishError(
            "target repository has uncommitted tracked changes; refusing to create harvest commits:\n" + status
        )


def repository_slug(repo_root: Path) -> str:
    env_slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_slug and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", env_slug):
        return env_slug
    url = _run_git(repo_root, ["remote", "get-url", "origin"])
    patterns = (
        r"https?://github\.com/([^/]+/[^/]+?)(?:\.git)?$",
        r"git@github\.com:([^/]+/[^/]+?)(?:\.git)?$",
        r"ssh://git@github\.com/([^/]+/[^/]+?)(?:\.git)?$",
    )
    for pattern in patterns:
        match = re.match(pattern, url)
        if match:
            return match.group(1)
    raise PublishError(f"cannot determine owner/repo from origin URL {url!r}; set GITHUB_REPOSITORY")


def default_base_branch(repo_root: Path, config: Config) -> str:
    if config.base_branch:
        return config.base_branch
    env_branch = os.environ.get("GITHUB_BASE_BRANCH", "").strip()
    if env_branch:
        return env_branch
    try:
        out = _run_git(repo_root, ["symbolic-ref", "refs/remotes/origin/HEAD"])
        if out.startswith("refs/remotes/origin/"):
            return out[len("refs/remotes/origin/") :]
    except PublishError:
        pass
    return "main"


def _require_token() -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise PublishError("GH_TOKEN or GITHUB_TOKEN is required to create pull requests or issues")
    return token


class GitHubAPI:
    def __init__(self, token: str, api_url: str | None = None) -> None:
        self.token = token
        self.api_url = (api_url or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        url = self.api_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            _, _, raw = request_with_retries(url, method=method, data=data, headers=headers, timeout=60)
        except HTTPRequestError as exc:
            if exc.status:
                raise PublishError(
                    f"GitHub API {method} {path} failed with HTTP {exc.status}: {exc.body[:500]}"
                ) from exc
            raise PublishError(f"GitHub API {method} {path} failed: {exc}") from exc
        if not raw.strip():
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PublishError(f"GitHub API {method} {path} returned invalid JSON: {exc}") from exc

    def paginate(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        separator = "&" if "?" in path else "?"
        while True:
            chunk = self.request("GET", f"{path}{separator}per_page=100&page={page}")
            if not isinstance(chunk, list):
                break
            items.extend(item for item in chunk if isinstance(item, dict))
            if len(chunk) < 100:
                break
            page += 1
        return items


def open_pr_task_ids(api: GitHubAPI, slug: str) -> set[str]:
    ids: set[str] = set()
    for pr in api.paginate(f"/repos/{slug}/pulls?state=open"):
        body = pr.get("body") or ""
        for match in re.finditer(r"<!--\s*goldbach-harvest:task:([A-Za-z0-9._-]+)\s*-->", body):
            ids.add(match.group(1))
    return ids


def existing_issue_titles(api: GitHubAPI, slug: str) -> set[str]:
    return {str(issue.get("title") or "") for issue in api.paginate(f"/repos/{slug}/issues?state=all")}


def _author_env(task: TaskPlan) -> dict[str, str]:
    author = task.upstream_author or {}
    name = author.get("name") or "goldbach-proof-ci[bot]"
    email = author.get("email") or "goldbach-proof-ci[bot]@users.noreply.github.com"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        committer_name = "github-actions[bot]"
        committer_email = "41898282+github-actions[bot]@users.noreply.github.com"
    else:
        committer_name = _git_config("user.name") or "goldbach-harvest"
        committer_email = _git_config("user.email") or "goldbach-harvest@users.noreply.github.com"
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": committer_name,
        "GIT_COMMITTER_EMAIL": committer_email,
    }


def _git_config(key: str) -> str:
    proc = subprocess.run(["git", "config", "--get", key], text=True, capture_output=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def write_task_files(repo_root: Path, task: TaskPlan) -> list[str]:
    """Materialize a task's files in the working tree without overwriting anything."""
    written: list[str] = []
    for item in task.files:
        target = repo_root / item.target_rel
        if target.exists():
            if not target.is_file() or target.read_bytes() != item.data:
                raise PublishError(f"refusing to overwrite differing target file: {item.target_rel}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.data)
        written.append(item.target_rel)
    return written


def _update_aggregate(repo_root: Path, config: Config, lock_data: dict[str, Any]) -> str | None:
    if not config.aggregate_imports:
        return None
    aggregate_rel = f"{config.target_dir.rstrip('/')}.lean"
    aggregate_path = repo_root / aggregate_rel
    modules = sorted(
        {entry.get("module") for entry in lock_data.get("tasks", {}).values() if isinstance(entry.get("module"), str)}
    )
    content = AGGREGATE_MARKER + "\n" + "".join(f"import {module}\n" for module in modules)
    if aggregate_path.exists():
        current = aggregate_path.read_text(encoding="utf-8", errors="replace")
        if not current.startswith(AGGREGATE_MARKER) or current == content:
            if current.startswith(AGGREGATE_MARKER):
                return aggregate_rel
            raise PublishError(f"refusing to overwrite non-generated aggregate file {aggregate_rel}")
    aggregate_path.parent.mkdir(parents=True, exist_ok=True)
    aggregate_path.write_text(content, encoding="utf-8")
    return aggregate_rel


def _commit_task(
    repo_root: Path,
    task: TaskPlan,
    lock_data: dict[str, Any],
    lock_path: Path,
    config: Config,
    upstream_commit: str,
) -> None:
    write_task_files(repo_root, task)
    lock_data.setdefault("tasks", {})[task.task_id] = lock_entry(task, upstream_commit, config.target_dir)
    write_lock(lock_path, lock_data)
    try:
        lock_rel = str(lock_path.resolve().relative_to(repo_root.resolve()))
    except ValueError as exc:
        raise PublishError(f"lock file must live inside the repository: {lock_path}") from exc
    paths = [lock_rel] + [item.target_rel for item in task.files]
    aggregate_rel = _update_aggregate(repo_root, config, lock_data)
    if aggregate_rel:
        paths.append(aggregate_rel)
    _run_git(repo_root, ["add", "--", *dict.fromkeys(paths)])
    staged = _run_git(repo_root, ["diff", "--cached", "--name-only"])
    if not staged:
        raise PublishError(f"nothing staged for task {task.task_id}")
    kind = "draft import (needs GRH shim)" if task.needs_shim else "import"
    message = (
        f"harvest: {kind} {task.task_id}\n\n"
        f"Module: {task.module}\n"
        f"Source: {task.source}\n"
        f"Upstream: {upstream_commit or 'unknown'}\n"
        f"Files: {len(task.files)} ({'adopted into lock only' if task.action == 'adopt' else 'copied byte-for-byte'})\n\n"
        "Verified against goldbach-proofs main, the Conjectures.* import closure,\n"
        "static audit, and verified-imports.json digests when listed.\n"
    )
    _run_git(repo_root, ["commit", "-m", message], env=_author_env(task))


def _pr_body(plan_tasks: list[TaskPlan], upstream_commit: str, needs_shim: bool) -> str:
    lines = [
        f"Harvests **{len(plan_tasks)}** CI-verified module(s) from "
        f"`CGandGameEngineLearner/goldbach-proofs` main at `{upstream_commit or 'unknown'}`.",
        "",
    ]
    if needs_shim:
        lines += [
            "> **Draft:** these modules import the project GRH baseline (`Main`, `Statements`, `Lib.*` or `New.*`).",
            "> Mirror the `grh_show_term` Lean library in this repository before merging.",
            "",
        ]
    lines += [
        "### Tasks",
        "",
        "| Task | Module | Files | Needs GRH shim | Source |",
        "|---|---|---:|---|---|",
    ]
    for task in plan_tasks:
        source = task.source.replace("|", "\\|")
        lines.append(
            f"| `{task.task_id}` | `{task.module}` | {len(task.files)} | "
            f"{'yes' if task.needs_shim else 'no'} | {source} |"
        )
    lines += [
        "",
        "### Verification",
        "",
        "- Every file exists on `goldbach-proofs` main and is copied byte-for-byte.",
        "- Transitive `Conjectures.*` import closure resolved; unsupported external imports are rejected.",
        "- Static audit: no `sorry`, `admit`, `axiom`, `native_decide`, `implemented_by`, `@[extern]`, `unsafe`.",
        "- Digest checked against `https://www.goldbach.tech/verified-imports.json` when listed.",
        "- Existing files are never overwritten; conflicts block the task.",
        "",
        "### Provenance",
        "",
    ]
    for task in plan_tasks:
        author = task.upstream_author or {}
        who = author.get("name") or "goldbach-proof-ci[bot]"
        commit = author.get("commit") or upstream_commit
        lines.append(f"- `{task.task_id}` — author {who}, upstream commit `{commit}`")
    lines += ["", "<!-- goldbach-harvest-pr -->"]
    for task in plan_tasks:
        lines.append(TASK_MARKER.format(task.task_id))
    return "\n".join(lines) + "\n"


def _unique_branch(repo_root: Path, branch: str) -> str:
    candidate = branch
    suffix = 1
    while True:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "ls-remote", "--heads", "origin", f"refs/heads/{candidate}"],
            text=True,
            capture_output=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if out.returncode != 0:
            raise PublishError(f"git ls-remote failed: {out.stderr.strip()}")
        if not out.stdout.strip():
            return candidate
        suffix += 1
        candidate = f"{branch}-{suffix}"


def _publish_group(
    repo_root: Path,
    base_sha: str,
    base_branch: str,
    slug: str,
    api: GitHubAPI | None,
    config: Config,
    base_lock: dict[str, Any],
    lock_path: Path,
    upstream_commit: str,
    tasks: list[TaskPlan],
    *,
    branch_prefix: str,
    run_id: str,
    title: str,
    draft: bool,
    no_pr: bool,
) -> dict[str, Any]:
    if not tasks:
        return {"branch": None, "pr_url": None, "tasks": []}
    branch = _unique_branch(repo_root, f"{branch_prefix}/{run_id}")
    lock_rel = lock_path.resolve().relative_to(repo_root.resolve())
    with tempfile.TemporaryDirectory(prefix="goldbach-harvest-wt-") as tmp:
        worktree = Path(tmp) / "worktree"
        _run_git(repo_root, ["worktree", "add", "--detach", str(worktree), base_sha])
        try:
            wt_lock = worktree / lock_rel
            lock_state = copy.deepcopy(base_lock)
            for task in tasks:
                _commit_task(worktree, task, lock_state, wt_lock, config, upstream_commit)
            _run_git(worktree, ["push", "origin", f"HEAD:refs/heads/{branch}"])
            pr_url = None
            if not no_pr:
                assert api is not None
                body = _pr_body(tasks, upstream_commit, draft)
                pr = api.request(
                    "POST",
                    f"/repos/{slug}/pulls",
                    {"title": title, "head": branch, "base": base_branch, "body": body, "draft": draft},
                )
                pr_url = (pr or {}).get("html_url")
            return {"branch": branch, "pr_url": pr_url, "tasks": [t.task_id for t in tasks]}
        finally:
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(worktree)],
                text=True,
                capture_output=True,
            )


def publish_plan(
    config: Config,
    repo_root: Path,
    lock_path: Path,
    lock: dict[str, Any],
    plan: Plan,
    *,
    dry_run: bool,
    no_pr: bool,
    run_id: str,
) -> dict[str, Any]:
    """Publish ready and needs-shim tasks, and alert on refuted tasks."""
    result: dict[str, Any] = {
        "branches": {},
        "prs": {},
        "issues": [],
        "skipped_existing_pr": [],
    }
    if dry_run:
        return result

    repo_root = repo_root.resolve()
    lock_path = lock_path.resolve()
    api: GitHubAPI | None = None
    slug = ""
    if not no_pr:
        api = GitHubAPI(_require_token())
        slug = repository_slug(repo_root)
        skip_ids = open_pr_task_ids(api, slug)
        if skip_ids:
            result["skipped_existing_pr"] = sorted(
                t.task_id for t in plan.ready + plan.needs_shim if t.task_id in skip_ids
            )
            plan.ready = [t for t in plan.ready if t.task_id not in skip_ids]
            plan.needs_shim = [t for t in plan.needs_shim if t.task_id not in skip_ids]

    if not (plan.ready or plan.needs_shim or plan.refuted):
        return result

    ensure_clean_tracked_tree(repo_root)
    base_sha = _run_git(repo_root, ["rev-parse", "HEAD"])
    base_branch = default_base_branch(repo_root, config)
    base_lock = copy.deepcopy(lock)

    if plan.ready:
        info = _publish_group(
            repo_root,
            base_sha,
            base_branch,
            slug,
            api,
            config,
            base_lock,
            lock_path,
            plan.upstream_commit,
            plan.ready,
            branch_prefix="harvest/ready",
            run_id=run_id,
            title=f"harvest: import {len(plan.ready)} verified Goldbach module(s)",
            draft=False,
            no_pr=no_pr,
        )
        result["branches"]["ready"] = info["branch"]
        if not no_pr:
            result["prs"]["ready"] = info["pr_url"]

    if plan.needs_shim:
        info = _publish_group(
            repo_root,
            base_sha,
            base_branch,
            slug,
            api,
            config,
            base_lock,
            lock_path,
            plan.upstream_commit,
            plan.needs_shim,
            branch_prefix="harvest/needs-shim",
            run_id=run_id,
            title=f"harvest: draft import {len(plan.needs_shim)} verified Goldbach module(s) (needs GRH shim)",
            draft=True,
            no_pr=no_pr,
        )
        result["branches"]["needs_shim"] = info["branch"]
        if not no_pr:
            result["prs"]["needs_shim"] = info["pr_url"]

    if plan.refuted and not no_pr:
        assert api is not None
        titles = existing_issue_titles(api, slug)
        for alert in plan.refuted:
            title = f"[goldbach-harvest] refuted: {alert['id']}"
            if title in titles:
                continue
            body = (
                "A task sourced from this repository has a published refutation in "
                "`goldbach-proofs` main.\n\n"
                f"- Task: `{alert['id']}`\n"
                f"- Module: `{alert['module']}`\n"
                f"- Source: {alert['source']}\n"
                f"- Refutation status: `{alert['refutation'].get('status')}`\n"
                f"- Upstream commit: `{plan.upstream_commit or 'unknown'}`\n\n"
                f"<!-- goldbach-harvest:refuted:{alert['id']} -->\n"
            )
            issue = api.request("POST", f"/repos/{slug}/issues", {"title": title, "body": body})
            if issue and issue.get("html_url"):
                result["issues"].append(issue["html_url"])
    return result
