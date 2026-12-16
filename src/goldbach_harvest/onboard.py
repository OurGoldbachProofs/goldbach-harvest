"""Onboarding helpers: inventory org repositories and generate caller files."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.parse
from pathlib import Path
from typing import Any

from .core import HarvestError, normalize_source_prefix
from .publish import GitHubAPI, PublishError

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
DEFAULT_REUSABLE_REF = "v0.2.0"


def _token(explicit: str = "") -> str:
    token = explicit or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    return token


def stagger_cron(key: str) -> str:
    """Deterministic twice-hourly cron with a per-repository minute offset."""
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    first = 3 + (int(digest[:8], 16) % 55)  # 3..57
    second = (first + 30) % 60
    return f"{min(first, second)},{max(first, second)} * * * *"


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_templates(
    source_prefixes: list[str],
    target_dir: str,
    cron: str,
    ref: str = DEFAULT_REUSABLE_REF,
) -> dict[str, str]:
    prefixes = [normalize_source_prefix(item) for item in source_prefixes]
    if not prefixes:
        raise HarvestError("at least one source prefix is required")
    toml_template = (TEMPLATES / "harvest.toml").read_text(encoding="utf-8")
    yml_template = (TEMPLATES / "harvest.yml").read_text(encoding="utf-8")
    prefix_block = "\n".join(f"  {_toml_string(item)}," for item in prefixes)
    toml_content = (
        toml_template.replace("{{PREFIXES}}", prefix_block)
        .replace("{{TARGET_DIR}}", target_dir)
    )
    yml_content = (
        yml_template.replace("{{CRON}}", cron)
        .replace("{{REF}}", ref)
    )
    return {"harvest.toml": toml_content, ".github/workflows/harvest.yml": yml_content}


def generate(
    repo_path: Path,
    *,
    source_prefix: list[str],
    target_dir: str = "Harvested",
    cron: str = "",
    ref: str = DEFAULT_REUSABLE_REF,
    force: bool = False,
) -> list[str]:
    if not repo_path.is_dir():
        raise HarvestError(f"repository path not found: {repo_path}")
    schedule = cron.strip() or stagger_cron(repo_path.name)
    files = render_templates(source_prefix, target_dir, schedule, ref)
    targets = []
    for rel, content in files.items():
        path = repo_path / rel
        if path.exists() and not force:
            raise HarvestError(f"refusing to overwrite existing file {path}; pass --force")
        targets.append((path, content))
    written = []
    for path, content in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(str(path))
    return written


def _contents_exists(api: GitHubAPI, slug: str, path: str, ref: str) -> bool:
    encoded = urllib.parse.quote(path, safe="/")
    try:
        api.request("GET", f"/repos/{slug}/contents/{encoded}?ref={urllib.parse.quote(ref, safe='')}")
        return True
    except PublishError as exc:
        if "HTTP 404" in str(exc):
            return False
        raise



def _repo_has_harvest_files(api: GitHubAPI, slug: str, branch: str) -> tuple[bool, bool]:
    """Use one recursive tree request; fall back to contents reads when truncated."""
    branch_q = urllib.parse.quote(branch, safe="")
    try:
        tree = api.request("GET", f"/repos/{slug}/git/trees/{branch_q}?recursive=1")
    except PublishError as exc:
        if "HTTP 404" not in str(exc) and "HTTP 409" not in str(exc):
            raise
        tree = None
    paths = {
        str(item.get("path"))
        for item in ((tree or {}).get("tree") or [])
        if isinstance(item, dict) and item.get("type") == "blob"
    }
    has_config = "harvest.toml" in paths
    has_workflow = ".github/workflows/harvest.yml" in paths
    truncated = bool((tree or {}).get("truncated"))
    if tree is None or (truncated and not has_config):
        has_config = _contents_exists(api, slug, "harvest.toml", branch)
    if tree is None or (truncated and not has_workflow):
        has_workflow = _contents_exists(api, slug, ".github/workflows/harvest.yml", branch)
    return has_config, has_workflow


def inventory(org: str, *, upstream: Path | None = None, token: str = "") -> dict[str, Any]:
    api = GitHubAPI(_token(token))
    repos = api.paginate(f"/orgs/{org}/repos?type=all")
    sources: dict[str, dict[str, Any]] = {}
    if upstream is not None:
        from .core import expected_file_for_module, load_records

        records = load_records(upstream)
        for record in records.values():
            source = record.get("source")
            if not isinstance(source, str) or "github.com/" not in source:
                continue
            rest = source.split("github.com/", 1)[1]
            parts = rest.split("/")
            if len(parts) < 2:
                continue
            owner, name = parts[0], parts[1].removesuffix(".git")
            if owner.lower() != org.lower():
                continue
            key = f"{owner}/{name}".lower()
            entry = sources.setdefault(
                key,
                {"source_prefix": f"https://github.com/{owner}/{name}", "tasks_total": 0, "tasks_proved": 0},
            )
            entry["tasks_total"] += 1
            module = record.get("module")
            if isinstance(module, str) and MODULE_OK(module):
                file_rel = record.get("file") or expected_file_for_module(module)
                if isinstance(file_rel, str) and (upstream / file_rel).is_file():
                    entry["tasks_proved"] += 1
    rows = []
    for repo in sorted(repos, key=lambda r: str(r.get("name", "")).lower()):
        name = repo.get("name")
        if not isinstance(name, str):
            continue
        slug = f"{org}/{name}"
        branch = repo.get("default_branch") or "main"
        has_config, has_workflow = _repo_has_harvest_files(api, slug, branch)
        info = sources.get(f"{org}/{name}".lower(), {})
        rows.append(
            {
                "repo": name,
                "slug": slug,
                "default_branch": branch,
                "private": bool(repo.get("private")),
                "archived": bool(repo.get("archived")),
                "onboarded": has_config and has_workflow,
                "has_config": has_config,
                "has_workflow": has_workflow,
                "suggested_prefix": info.get("source_prefix"),
                "tasks_total": info.get("tasks_total", 0),
                "tasks_proved": info.get("tasks_proved", 0),
            }
        )
    return {"org": org, "repo_count": len(rows), "repos": rows}


def MODULE_OK(module: str) -> bool:
    return module.startswith("Conjectures.")


def print_inventory(data: dict[str, Any]) -> None:
    print(f"{data['org']}: {data['repo_count']} repositories")
    for row in data["repos"]:
        flags = []
        if row["onboarded"]:
            flags.append("onboarded")
        elif row["has_config"] or row["has_workflow"]:
            flags.append("partial")
        else:
            flags.append("not-onboarded")
        if row["archived"]:
            flags.append("archived")
        if row.get("tasks_total"):
            flags.append(f"tasks={row['tasks_proved']}/{row['tasks_total']}")
        print(f"  {row['repo']:<38} {' '.join(flags)}")


def apply_pr(
    repo: str,
    *,
    source_prefix: list[str],
    target_dir: str = "Harvested",
    cron: str = "",
    ref: str = DEFAULT_REUSABLE_REF,
    branch: str = "harvest/onboard",
    token: str = "",
    title: str = "Add goldbach-harvest workflow",
    dry_run: bool = False,
) -> str:
    if not re_slug(repo):
        raise HarvestError(f"invalid repository slug: {repo!r}")
    api = GitHubAPI(_token(token))
    meta = api.request("GET", f"/repos/{repo}")
    default_branch = (meta or {}).get("default_branch") or "main"
    files = render_templates(source_prefix, target_dir, cron.strip() or stagger_cron(repo), ref)
    for rel in files:
        if _contents_exists(api, repo, rel, default_branch):
            raise HarvestError(f"{repo} already has {rel} on {default_branch}; refusing to overwrite")
    if dry_run:
        return "(dry-run)"
    ref_info = api.request("GET", f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(default_branch, safe='')}")
    base_sha = ((ref_info or {}).get("object") or {}).get("sha")
    if not base_sha:
        raise HarvestError(f"cannot read base branch sha for {repo}@{default_branch}")
    try:
        api.request("GET", f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
        raise HarvestError(f"branch {branch} already exists in {repo}")
    except PublishError as exc:
        if "HTTP 404" not in str(exc):
            raise
    api.request("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": base_sha})
    for rel, content in files.items():
        api.request(
            "PUT",
            f"/repos/{repo}/contents/{urllib.parse.quote(rel, safe='/')}",
            {
                "message": f"Add {rel} for goldbach-harvest",
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "branch": branch,
            },
        )
    body = (
        "Onboards this repository with `goldbach-harvest`:\n\n"
        f"- `harvest.toml`: source prefixes {', '.join(f'`{normalize_source_prefix(x)}`' for x in source_prefix)}\n"
        f"- `.github/workflows/harvest.yml`: twice-hourly call to "
        f"`OurGoldbachProofs/goldbach-harvest/.github/workflows/harvest-reusable.yml@{ref}`\n\n"
        "Review `harvest.toml`, then merge to start harvesting CI-verified modules.\n"
    )
    pr = api.request(
        "POST",
        f"/repos/{repo}/pulls",
        {"title": title, "head": branch, "base": default_branch, "body": body},
    )
    return str((pr or {}).get("html_url") or "")


def re_slug(value: str) -> bool:
    parts = value.split("/")
    return len(parts) == 2 and all(p and all(c.isalnum() or c in "._-" for c in p) for p in parts)
