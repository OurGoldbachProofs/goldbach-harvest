"""Command-line interface for goldbach-harvest."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .core import (
    DEFAULT_UPSTREAM_REPO,
    DEFAULT_VERIFIED_INDEX,
    HarvestError,
    build_plan,
    load_config,
    load_lock_store,
    load_verified_index,
)
from .publish import materialize_plan, publish_plan


def _run_id() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")


def _summary_line(report: dict[str, Any]) -> str:
    counts = report.get("counts", {})
    return (
        f"ready={counts.get('ready', 0)} needs_shim={counts.get('needs_shim', 0)} "
        f"adopted={counts.get('adopted', 0)} blocked={counts.get('blocked', 0)} "
        f"refuted={counts.get('refuted', 0)} deferred={counts.get('deferred', 0)} "
        f"locked={counts.get('locked', 0)} open={counts.get('open', 0)}"
    )


def _print_human(report: dict[str, Any]) -> None:
    print(f"goldbach-harvest {__version__} — upstream {report.get('upstream_commit') or 'unknown'}")
    print(_summary_line(report))
    for key in ("ready", "needs_shim"):
        for task in report.get(key, []):
            kind = "adopt" if task.get("action") == "adopt" else "copy"
            print(f"  [{key}/{kind}] {task['id']}  {task['module']} ({len(task.get('files', []))} files)")
            for item in task.get("files", []):
                print(f"      {item['target']}  {item['sha256'][:16]}…")
    for item in report.get("blocked", []):
        print(f"  [blocked:{item.get('reason')}] {item.get('id')}: {item.get('detail')}")
    for item in report.get("refuted", []):
        print(f"  [refuted] {item.get('id')} ({item.get('module')})")
    for item in report.get("deferred", []):
        print(f"  [deferred:{item.get('reason')}] {item.get('id')}: {item.get('detail')}")
    warnings = report.get("warnings") or []
    for warning in warnings:
        print(f"  [warn] {warning}", file=sys.stderr)
    publish = report.get("publish") or {}
    if publish.get("mode") == "local_only":
        print(
            f"  local-only: {len(publish.get('tasks', []))} task(s), "
            f"{len(publish.get('written_files', []))} file(s) written"
        )
        for lock_file in publish.get("lock_files", []):
            print(f"  lock: {lock_file}")
        if publish.get("aggregate_file"):
            print(f"  aggregate: {publish['aggregate_file']}")
    for key in ("ready", "needs_shim"):
        urls = (publish.get("pr_urls") or {}).get(key) or []
        if urls:
            for index, url in enumerate(urls, start=1):
                suffix = f" #{index}" if len(urls) > 1 else ""
                print(f"  PR ({key}{suffix}): {url}")
        url = (publish.get("prs") or {}).get(key)
        if url and not urls:
            print(f"  PR ({key}): {url}")
        branch = (publish.get("branches") or {}).get(key)
        if branch:
            print(f"  branch ({key}): {branch}")
    for url in publish.get("issues") or []:
        print(f"  issue: {url}")
    if publish.get("skipped_existing_pr"):
        print(f"  skipped (already in open PR): {', '.join(publish['skipped_existing_pr'])}")


def _step_summary(report: dict[str, Any]) -> str:
    lines = [
        f"## goldbach-harvest {__version__}",
        "",
        f"- Upstream commit: `{report.get('upstream_commit') or 'unknown'}`",
        f"- {_summary_line(report)}",
        "",
    ]
    for key in ("ready", "needs_shim"):
        tasks = report.get(key, [])
        if tasks:
            lines.append(f"### {key} ({len(tasks)})")
            lines.append("")
            for task in tasks:
                lines.append(f"- `{task['id']}` — `{task['module']}` ({len(task.get('files', []))} files)")
            lines.append("")
    if report.get("blocked"):
        lines += ["### blocked", ""]
        for item in report["blocked"]:
            lines.append(f"- `{item.get('id')}` — {item.get('reason')}: {item.get('detail')}")
        lines.append("")
    if report.get("refuted"):
        lines += ["### refuted", ""]
        for item in report["refuted"]:
            extra = " (previously harvested)" if item.get("previously_harvested") else ""
            lines.append(f"- `{item.get('id')}` — `{item.get('module')}`{extra}")
        lines.append("")
    if report.get("deferred"):
        lines += ["### deferred", ""]
        for item in report["deferred"]:
            lines.append(f"- `{item.get('id')}` — {item.get('reason')}: {item.get('detail')}")
        lines.append("")
    if report.get("warnings"):
        lines += ["### warnings", ""]
        for warning in report["warnings"]:
            lines.append(f"- {warning}")
        lines.append("")
    publish = report.get("publish") or {}
    if publish.get("mode") == "local_only":
        lines += [
            f"- local-only: {len(publish.get('tasks', []))} task(s), "
            f"{len(publish.get('written_files', []))} file(s) written",
        ]
        for lock_file in publish.get("lock_files", []):
            lines.append(f"- lock: `{lock_file}`")
        if publish.get("aggregate_file"):
            lines.append(f"- aggregate: `{publish['aggregate_file']}`")
        lines.append("")
    for key in ("ready", "needs_shim"):
        urls = (publish.get("pr_urls") or {}).get(key) or []
        if urls:
            for index, url in enumerate(urls, start=1):
                lines.append(f"- PR ({key} #{index}): {url}")
        else:
            url = (publish.get("prs") or {}).get(key)
            if url:
                lines.append(f"- PR ({key}): {url}")
    for url in publish.get("issues") or []:
        lines.append(f"- Issue: {url}")
    return "\n".join(lines) + "\n"


def _write_github_output(report: dict[str, Any]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        publish = report.get("publish") or {}
        values = {
            "summary": _summary_line(report),
            "pr_ready": (publish.get("prs") or {}).get("ready") or "",
            "pr_needs_shim": (publish.get("prs") or {}).get("needs_shim") or "",
            "blocked": str(report.get("counts", {}).get("blocked", 0)),
        }
        with open(output_path, "a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(_step_summary(report))


def command_run(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        candidate = repo_root / config_path
        config_path = candidate if candidate.is_file() else (Path.cwd() / config_path)
    config_path = config_path.resolve()
    config = load_config(config_path)

    upstream = Path(args.upstream)
    if not upstream.is_absolute():
        upstream = (repo_root / upstream).resolve()
    if args.upstream_repo:
        config = type(config)(**{**config.__dict__, "upstream_repo": args.upstream_repo})

    index_spec = args.verified_index if args.verified_index is not None else config.verified_index_url
    index = load_verified_index(index_spec)
    warnings: list[str] = []
    if index.error:
        warnings.append(f"verified-imports index unavailable ({index.source}): {index.error}")

    lock_path = (repo_root / config.lock_rel).resolve()
    try:
        lock_path.relative_to(repo_root)
    except ValueError as exc:
        raise HarvestError(f"lock file escapes the repository: {lock_path}") from exc
    lock = load_lock_store(lock_path)

    plan = build_plan(
        config,
        repo_root,
        upstream,
        lock,
        index,
        adopt_existing=args.adopt_existing,
        focus_task_ids=tuple(args.focus_task_id or ()),
    )
    publish_result: dict[str, Any] | None = None
    if not args.dry_run:
        if args.local_only:
            publish_result = materialize_plan(
                config,
                repo_root,
                lock_path,
                lock,
                plan,
            )
        else:
            publish_result = publish_plan(
                config,
                repo_root,
                lock_path,
                lock,
                plan,
                dry_run=False,
                no_pr=bool(args.no_pr),
                run_id=args.run_id or _run_id(),
            )
    plan_report = plan.to_report()
    plan_warnings = plan_report.pop("warnings", [])
    report: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "upstream_repo": config.upstream_repo,
        "verified_index": {
            "source": index.source,
            "available": index.entries is not None,
            "error": index.error,
        },
        "warnings": warnings + list(plan_warnings),
        **plan_report,
    }
    if publish_result is not None:
        report["publish"] = publish_result
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        _print_human(report)
    _write_github_output(report)
    if args.fail_on_blocked and report["counts"]["blocked"]:
        return 2
    return 0


def command_onboard(args: argparse.Namespace) -> int:
    from . import onboard

    if args.onboard_command == "inventory":
        data = onboard.inventory(
            args.org,
            upstream=Path(args.upstream).resolve() if args.upstream else None,
            token=args.token,
        )
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            onboard.print_inventory(data)
        return 0
    if args.onboard_command == "generate":
        written = onboard.generate(
            Path(args.repo_path).resolve(),
            source_prefix=args.source_prefix,
            target_dir=args.target_dir,
            cron=args.cron,
            ref=args.ref,
            force=args.force,
        )
        for path in written:
            print(f"wrote {path}")
        return 0
    if args.onboard_command == "apply":
        url = onboard.apply_pr(
            args.repo,
            source_prefix=args.source_prefix,
            target_dir=args.target_dir,
            cron=args.cron,
            ref=args.ref,
            branch=args.branch,
            token=args.token,
            title=args.title,
            dry_run=args.dry_run,
        )
        print(json.dumps({"ok": True, "pr": url}, ensure_ascii=False))
        return 0
    raise HarvestError(f"unknown onboard command {args.onboard_command!r}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goldbach-harvest",
        description="Harvest CI-verified Goldbach proof modules into a target proof repository.",
    )
    parser.add_argument("--version", action="version", version=f"goldbach-harvest {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="scan upstream, verify modules and optionally open PRs/issues")
    run.add_argument("--config", default="harvest.toml", help="path to harvest.toml (default: harvest.toml)")
    run.add_argument("--repo-root", default=".", help="target repository root (default: current directory)")
    run.add_argument("--upstream", default=".goldbach-upstream", help="local checkout of goldbach-proofs")
    run.add_argument("--upstream-repo", default="", help="override upstream repository slug (for reports)")
    run.add_argument(
        "--verified-index",
        default=None,
        help=f"verified-imports.json URL/path, 'none' to disable (default: {DEFAULT_VERIFIED_INDEX})",
    )
    run.add_argument("--dry-run", action="store_true", help="verify and report without writing or opening PRs")
    run.add_argument(
        "--adopt-existing",
        action="store_true",
        help="record tasks whose files already exist with matching content in the lock file",
    )
    run.add_argument("--no-pr", action="store_true", help="commit and push branches but do not call the GitHub API")
    run.add_argument(
        "--focus-task-id",
        action="append",
        default=[],
        metavar="TASK_ID",
        help="restrict candidates to this task ID (repeatable; used for event-triggered runs)",
    )
    run.add_argument(
        "--local-only",
        action="store_true",
        help="materialize verified files, per-task locks, and aggregate imports locally without git commits/push/PRs",
    )
    run.add_argument("--run-id", default="", help="suffix for harvest branch names (default: UTC timestamp)")
    run.add_argument("--json", action="store_true", help="emit a single-line JSON report")
    run.add_argument("--fail-on-blocked", action="store_true", help="exit with status 2 when any task is blocked")
    run.set_defaults(func=command_run)

    onboard_parser = sub.add_parser("onboard", help="inventory org repositories and generate harvest configs")
    onboard_sub = onboard_parser.add_subparsers(dest="onboard_command", required=True)
    inv = onboard_sub.add_parser("inventory", help="list org repositories and their harvest status")
    inv.add_argument("--org", required=True)
    inv.add_argument("--upstream", default="", help="optional local goldbach-proofs checkout to suggest source prefixes")
    inv.add_argument("--token", default="", help="GitHub token (default: GH_TOKEN/GITHUB_TOKEN)")
    inv.add_argument("--json", action="store_true")
    inv.set_defaults(func=command_onboard)

    gen = onboard_sub.add_parser("generate", help="write harvest.toml and caller workflow into a local checkout")
    gen.add_argument("--repo-path", required=True)
    gen.add_argument("--source-prefix", action="append", required=True, help="source URL or owner/repo (repeatable)")
    gen.add_argument("--target-dir", default="Harvested")
    gen.add_argument("--cron", default="", help="cron schedule (default: staggered from repository path)")
    gen.add_argument("--ref", default="v0.2.2", help="goldbach-harvest reusable workflow ref")
    gen.add_argument("--force", action="store_true")
    gen.set_defaults(func=command_onboard)

    app = onboard_sub.add_parser("apply", help="open an onboarding PR against a GitHub repository")
    app.add_argument("--repo", required=True, help="owner/name")
    app.add_argument("--source-prefix", action="append", required=True)
    app.add_argument("--target-dir", default="Harvested")
    app.add_argument("--cron", default="")
    app.add_argument("--ref", default="v0.2.2")
    app.add_argument("--branch", default="harvest/onboard")
    app.add_argument("--token", default="")
    app.add_argument("--title", default="Add goldbach-harvest workflow")
    app.add_argument("--dry-run", action="store_true")
    app.set_defaults(func=command_onboard)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except HarvestError as exc:
        print(f"goldbach-harvest: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
