"""Configuration, upstream scanning, closure resolution and verification.

The module is deliberately standard-library only so it runs on any GitHub
Actions runner and in a plain checkout without a build step.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import re
import subprocess
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_UPSTREAM_REPO = "CGandGameEngineLearner/goldbach-proofs"
DEFAULT_VERIFIED_INDEX = "https://www.goldbach.tech/verified-imports.json"
DEFAULT_EXTERNAL_ALLOWLIST = ("Mathlib",)
GRH_EXACT_IMPORTS = frozenset({"Main", "Statements"})
GRH_PREFIX_IMPORTS = ("Lib.", "New.")

MODULE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_']*(?:\.[A-Za-z0-9_']+)*$")
IMPORT_RE = re.compile(r"(?m)^\s*(?:(?:public|private|meta)\s+)*import\s+([A-Za-z][A-Za-z0-9_.']*)")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class HarvestError(Exception):
    """A configuration or upstream error that should abort the run."""


@dataclasses.dataclass(frozen=True)
class Config:
    source_prefixes: tuple[str, ...]
    target_dir: str = "Harvested"
    task_ids: tuple[str, ...] = ()
    lock_file: str | None = None
    upstream_repo: str = DEFAULT_UPSTREAM_REPO
    base_branch: str = ""
    verified_index_url: str = DEFAULT_VERIFIED_INDEX
    max_closure: int = 64

    @property
    def lock_rel(self) -> str:
        if self.lock_file:
            return self.lock_file
        target = self.target_dir.strip("/")
        return f"{target}/harvest-lock.json" if target not in ("", ".") else "harvest-lock.json"


def _clean_rel(raw: str, field: str) -> str:
    value = str(raw).strip().replace("\\", "/")
    if not value or value.startswith("/") or value.startswith("~"):
        raise HarvestError(f"{field} must be a relative path, got {raw!r}")
    parts = [p for p in value.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise HarvestError(f"{field} must not contain '..': {raw!r}")
    return "/".join(parts)


def normalize_source_prefix(prefix: str) -> str:
    value = prefix.strip()
    if not value:
        raise HarvestError("empty source prefix")
    if "://" not in value:
        value = value.strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
            raise HarvestError(f"invalid source prefix {prefix!r}; use a URL or owner/repo")
        value = f"https://github.com/{value}"
    value = value.rstrip("/")
    value = re.sub(r"\.git$", "", value)
    return value


def source_matches(source: str | None, prefixes: tuple[str, ...]) -> bool:
    if not isinstance(source, str) or not source.strip():
        return False
    src = source.strip().lower()
    for prefix in prefixes:
        p = prefix.lower().rstrip("/")
        if src == p or src.startswith(p + "/") or src.startswith(p + "?") or src.startswith(p + "#"):
            return True
    return False


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise HarvestError(f"config file not found: {path}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise HarvestError(f"invalid TOML in {path}: {exc}") from exc
    section = data.get("harvest")
    if not isinstance(section, dict):
        raise HarvestError("config must contain a [harvest] table")
    prefixes = section.get("source_prefixes")
    if not isinstance(prefixes, list) or not prefixes or not all(isinstance(x, str) for x in prefixes):
        raise HarvestError("[harvest].source_prefixes must be a non-empty list of strings")
    task_ids = section.get("task_ids", [])
    if not isinstance(task_ids, list) or not all(isinstance(x, str) for x in task_ids):
        raise HarvestError("[harvest].task_ids must be a list of strings")
    for tid in task_ids:
        if not TASK_ID_RE.fullmatch(tid):
            raise HarvestError(f"invalid task id in config: {tid!r}")
    target_dir = _clean_rel(section.get("target_dir", "Harvested"), "target_dir")
    lock_file = section.get("lock_file")
    if lock_file is not None:
        lock_file = _clean_rel(lock_file, "lock_file")
    max_closure = section.get("max_closure", 64)
    if not isinstance(max_closure, int) or max_closure < 1:
        raise HarvestError("[harvest].max_closure must be a positive integer")
    base_branch = str(section.get("base_branch", "") or "").strip()
    if base_branch and not re.fullmatch(r"[A-Za-z0-9._/-]+", base_branch):
        raise HarvestError(f"invalid base_branch: {base_branch!r}")
    upstream_repo = str(section.get("upstream_repo", DEFAULT_UPSTREAM_REPO) or DEFAULT_UPSTREAM_REPO).strip()
    verified_index = str(section.get("verified_index_url", DEFAULT_VERIFIED_INDEX) or "").strip()
    return Config(
        source_prefixes=tuple(dict.fromkeys(normalize_source_prefix(p) for p in prefixes)),
        target_dir=target_dir,
        task_ids=tuple(task_ids),
        lock_file=lock_file,
        upstream_repo=upstream_repo,
        base_branch=base_branch,
        verified_index_url=verified_index,
        max_closure=max_closure,
    )


def load_lock(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": 1, "tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarvestError(f"cannot read lock file {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tasks", {}), dict):
        raise HarvestError(f"lock file {path} must be an object with a 'tasks' object")
    if data.get("schema_version", 1) != 1:
        raise HarvestError(f"unsupported lock schema_version in {path}")
    data.setdefault("schema_version", 1)
    data.setdefault("tasks", {})
    return data


def write_lock(path: Path, lock: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(lock, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _merge_record(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key, value in incoming.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        target[key] = value


def load_records(upstream: Path) -> dict[str, dict[str, Any]]:
    """Load every task record from gaps.json, problems.json and task files."""
    if not upstream.is_dir():
        raise HarvestError(f"upstream checkout not found: {upstream}")
    records: dict[str, dict[str, Any]] = {}

    def add(item: Any) -> None:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return
        records.setdefault(item["id"], {})
        _merge_record(records[item["id"]], item)

    gaps_path = upstream / "research" / "gaps.json"
    if gaps_path.is_file():
        payload = json.loads(gaps_path.read_text(encoding="utf-8"))
        gaps = payload.get("gaps") if isinstance(payload, dict) else payload
        if isinstance(gaps, list):
            for item in gaps:
                add(item)

    problems_path = upstream / "research" / "problems.json"
    if problems_path.is_file():
        payload = json.loads(problems_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            for desk in payload.values():
                if isinstance(desk, dict) and isinstance(desk.get("gaps"), list):
                    for item in desk["gaps"]:
                        add(item)

    for task_file in sorted((upstream / "research" / "problems").glob("*/routes/*/tasks/*.json")):
        try:
            item = json.loads(task_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        add(item)
    return records


def git_head(repo: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        )
        return out.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def expected_file_for_module(module: str) -> str:
    return "lean/" + module.replace(".", "/") + ".lean"


def resolve_record_file(record: dict[str, Any]) -> tuple[str, str]:
    """Return (module, upstream-relative lean file) or raise HarvestError."""
    module = record.get("module")
    if not isinstance(module, str) or not MODULE_RE.fullmatch(module) or not module.startswith("Conjectures."):
        raise HarvestError("record has no valid Conjectures.* module")
    file_value = record.get("file") or expected_file_for_module(module)
    if not isinstance(file_value, str):
        raise HarvestError("record file is not a string")
    file_path = _clean_rel(file_value, "record file")
    if not file_path.startswith("lean/Conjectures/") or not file_path.endswith(".lean"):
        raise HarvestError(f"module file must live under lean/Conjectures/: {file_path}")
    derived = file_path[len("lean/") : -len(".lean")].replace("/", ".")
    if derived != module:
        raise HarvestError(f"module {module} does not match file path {file_path} (expected {derived})")
    return module, file_path


def strip_lean_comments_and_strings(text: str) -> str:
    """Remove Lean line/block comments and string literals before static scans."""
    out: list[str] = []
    i = 0
    n = len(text)
    block = 0
    while i < n:
        if block:
            if text.startswith("/-", i):
                block += 1
                i += 2
            elif text.startswith("-/", i):
                block -= 1
                i += 2
            else:
                i += 1
            continue
        if text.startswith("--", i):
            j = text.find("\n", i)
            if j == -1:
                break
            out.append("\n")
            i = j + 1
            continue
        if text.startswith("/-", i):
            block = 1
            i += 2
            continue
        if text[i] == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            out.append('""')
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


AUDIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sorry", re.compile(r"\bsorry\b")),
    ("admit", re.compile(r"\badmit\b")),
    ("native_decide", re.compile(r"\bnative_decide\b")),
    ("implemented_by", re.compile(r"\bimplemented_by\b")),
    ("extern", re.compile(r"@\[\s*extern\b")),
    ("axiom", re.compile(r"\baxiom\b")),
    ("sorryAx", re.compile(r"\bsorryAx\b")),
    ("unsafe", re.compile(r"\bunsafe\s+(?:def|theorem|lemma|abbrev|instance|opaque|structure)\b")),
)


def audit_source(text: str) -> list[str]:
    cleaned = strip_lean_comments_and_strings(text)
    findings = []
    for name, pattern in AUDIT_PATTERNS:
        if pattern.search(cleaned):
            findings.append(name)
    return findings


def is_grh_import(module: str) -> bool:
    return module in GRH_EXACT_IMPORTS or module.startswith(GRH_PREFIX_IMPORTS)


@dataclasses.dataclass
class VerifiedIndex:
    entries: dict[str, str] | None
    source: str
    error: str = ""

    @classmethod
    def disabled(cls) -> "VerifiedIndex":
        return cls(entries=None, source="disabled")

    @classmethod
    def from_json(cls, payload: str, source: str) -> "VerifiedIndex":
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("verified-imports payload must be a JSON object")
        return cls(entries={str(k): str(v).lower() for k, v in data.items()}, source=source)

    def lookup(self, module: str) -> tuple[str | None, str]:
        """Return (expected_digest, status) with status in present/missing/unavailable."""
        if self.entries is None:
            return None, "unavailable"
        digest = self.entries.get(module)
        if digest is None:
            return None, "missing"
        return digest, "present"


def load_verified_index(spec: str, *, timeout: int = 60) -> VerifiedIndex:
    value = (spec or "").strip()
    if not value or value.lower() == "none":
        return VerifiedIndex.disabled()
    if value.startswith(("http://", "https://")):
        request = urllib.request.Request(value, headers={"User-Agent": "goldbach-harvest/0.1.0"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read().decode("utf-8")
            return VerifiedIndex.from_json(payload, value)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            return VerifiedIndex(entries=None, source=value, error=str(exc))
    path = Path(value)
    try:
        return VerifiedIndex.from_json(path.read_text(encoding="utf-8"), str(path))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return VerifiedIndex(entries=None, source=value, error=str(exc))


@dataclasses.dataclass
class UpstreamFile:
    module: str
    upstream_rel: str
    target_rel: str
    sha256: str
    size: int
    imports: tuple[str, ...]
    audit_findings: list[str]
    data: bytes


@dataclasses.dataclass
class TaskPlan:
    task_id: str
    module: str
    source: str
    file: str
    module_sha256: str
    files: list[UpstreamFile]
    needs_shim: bool
    grh_imports: list[str]
    action: str  # "copy" or "adopt"
    index_status: dict[str, str]
    upstream_author: dict[str, str] = dataclasses.field(default_factory=dict)

    def to_report(self) -> dict[str, Any]:
        return {
            "id": self.task_id,
            "module": self.module,
            "source": self.source,
            "file": self.file,
            "sha256": self.module_sha256,
            "needs_shim": self.needs_shim,
            "grh_imports": self.grh_imports,
            "action": self.action,
            "files": [
                {
                    "module": item.module,
                    "upstream": item.upstream_rel,
                    "target": item.target_rel,
                    "sha256": item.sha256,
                    "size": item.size,
                    "imports": list(item.imports),
                    "audit_findings": item.audit_findings,
                }
                for item in self.files
            ],
            "verified_index": self.index_status,
            "author": self.upstream_author,
        }


def _api_upstream_author(rel_path: str, upstream_repo: str) -> dict[str, str]:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token or not upstream_repo:
        return {}
    api_url = (os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    url = f"{api_url}/repos/{upstream_repo}/commits?path={urllib.parse.quote(rel_path, safe='/')}&per_page=1"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "goldbach-harvest/0.1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
        item = payload[0]
        author = ((item.get("commit") or {}).get("author") or {})
        if author.get("name"):
            return {
                "name": str(author["name"]),
                "email": str(author.get("email") or "goldbach-proof-ci[bot]@users.noreply.github.com"),
                "commit": str(item.get("sha") or ""),
            }
    except (OSError, ValueError, KeyError, IndexError, urllib.error.URLError, json.JSONDecodeError):
        pass
    return {}


def _upstream_author(upstream: Path, rel_path: str, upstream_repo: str = "") -> dict[str, str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(upstream), "log", "-1", "--format=%an%x00%ae%x00%H", "--", rel_path],
            stderr=subprocess.DEVNULL,
        )
        parts = out.decode("utf-8", "replace").strip("\n").split("\x00")
        if len(parts) == 3 and parts[0]:
            return {"name": parts[0], "email": parts[1], "commit": parts[2]}
    except (OSError, subprocess.CalledProcessError):
        pass
    return _api_upstream_author(rel_path, upstream_repo)


def _safe_join(root: Path, rel: str, label: str) -> Path:
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise HarvestError(f"{label} escapes its root: {rel}") from exc
    return candidate


def _load_upstream_file(
    upstream: Path,
    module: str,
    target_dir: str,
) -> UpstreamFile:
    source_rel = expected_file_for_module(module)
    source_path = _safe_join(upstream, source_rel, "upstream module path")
    if not source_path.is_file():
        raise HarvestError(f"module file missing: {source_rel}")
    data = source_path.read_bytes()
    text = data.decode("utf-8")
    cleaned = strip_lean_comments_and_strings(text)
    imports = tuple(dict.fromkeys(IMPORT_RE.findall(cleaned)))
    rel_under_lean = source_rel[len("lean/") :]
    target_rel = f"{target_dir.rstrip('/')}/{rel_under_lean}" if target_dir.rstrip("/") not in ("", ".") else rel_under_lean
    digest = hashlib.sha256(data).hexdigest()
    return UpstreamFile(
        module=module,
        upstream_rel=source_rel,
        target_rel=target_rel,
        sha256=digest,
        size=len(data),
        imports=imports,
        audit_findings=audit_source(text),
        data=data,
    )


def resolve_closure(
    upstream: Path,
    start_module: str,
    target_dir: str,
    config: Config,
    index: VerifiedIndex,
) -> tuple[list[UpstreamFile], bool, list[str], dict[str, str]]:
    """Resolve and verify the transitive Conjectures.* closure of a module.

    Returns (files, needs_shim, grh_imports, index_status). Raises HarvestError
    when verification fails.
    """
    allowed_external = DEFAULT_EXTERNAL_ALLOWLIST
    files: dict[str, UpstreamFile] = {}
    grh_imports: set[str] = set()
    index_status: dict[str, str] = {}
    queue: list[str] = [start_module]
    while queue:
        module = queue.pop(0)
        if module in files:
            continue
        if len(files) >= config.max_closure:
            raise HarvestError(f"closure exceeds max_closure={config.max_closure}")
        try:
            item = _load_upstream_file(upstream, module, target_dir)
        except (HarvestError, UnicodeDecodeError) as exc:
            raise HarvestError(f"cannot read {module}: {exc}") from exc
        files[module] = item
        if item.audit_findings:
            raise HarvestError(f"{module} failed static audit: {', '.join(item.audit_findings)}")
        expected, status = index.lookup(module)
        if status == "present" and (expected is None or expected != item.sha256):
            raise HarvestError(
                f"{module} digest mismatch against verified-imports.json "
                f"(index {expected[:12]}… != file {item.sha256[:12]}…)"
            )
        if status == "present":
            index_status[module] = "verified"
        elif status == "unavailable":
            index_status[module] = "index_unavailable"
        else:
            index_status[module] = "not_listed"
        for imported in item.imports:
            if imported.startswith("Conjectures."):
                if imported not in files:
                    queue.append(imported)
            elif any(imported == p or imported.startswith(p + ".") for p in allowed_external):
                continue
            elif is_grh_import(imported):
                grh_imports.add(imported)
            else:
                raise HarvestError(f"{module} imports unsupported external module {imported!r}")
    ordered = [files[start_module]] + [files[m] for m in sorted(files) if m != start_module]
    return ordered, bool(grh_imports), sorted(grh_imports), index_status


@dataclasses.dataclass
class Plan:
    ready: list[TaskPlan]
    needs_shim: list[TaskPlan]
    blocked: list[dict[str, str]]
    refuted: list[dict[str, Any]]
    locked: list[str]
    open_count: int
    candidates: int
    upstream_commit: str

    @property
    def adopt_only(self) -> list[TaskPlan]:
        return [t for t in self.ready + self.needs_shim if t.action == "adopt"]

    @property
    def copy_tasks(self) -> list[TaskPlan]:
        return [t for t in self.ready + self.needs_shim if t.action == "copy"]

    def counts(self) -> dict[str, int]:
        return {
            "candidates": self.candidates,
            "ready": len(self.ready),
            "needs_shim": len(self.needs_shim),
            "adopted": len(self.adopt_only),
            "blocked": len(self.blocked),
            "refuted": len(self.refuted),
            "locked": len(self.locked),
            "open": self.open_count,
        }

    def to_report(self) -> dict[str, Any]:
        return {
            "upstream_commit": self.upstream_commit,
            "counts": self.counts(),
            "ready": [t.to_report() for t in self.ready],
            "needs_shim": [t.to_report() for t in self.needs_shim],
            "blocked": self.blocked,
            "refuted": self.refuted,
            "locked": self.locked,
        }


def build_plan(
    config: Config,
    repo_root: Path,
    upstream: Path,
    lock: dict[str, Any],
    index: VerifiedIndex,
    *,
    adopt_existing: bool = False,
) -> Plan:
    records = load_records(upstream)
    upstream_commit = git_head(upstream)
    lock_tasks: dict[str, Any] = lock.get("tasks", {})
    locked_ids: list[str] = []
    ready: list[TaskPlan] = []
    shim: list[TaskPlan] = []
    blocked: list[dict[str, str]] = []
    refuted: list[dict[str, Any]] = []
    candidates = 0
    open_count = 0
    whitelist = set(config.task_ids)

    for task_id, record in sorted(records.items()):
        if whitelist and task_id not in whitelist:
            continue
        source = record.get("source")
        if not source_matches(source, config.source_prefixes):
            continue
        candidates += 1
        if task_id in lock_tasks:
            locked_ids.append(task_id)
            continue
        try:
            module, file_rel = resolve_record_file(record)
        except HarvestError as exc:
            blocked.append({"id": task_id, "reason": "invalid_record", "detail": str(exc)})
            continue
        upstream_file = upstream / file_rel
        if not upstream_file.is_file():
            refutation = record.get("refutation")
            if isinstance(refutation, dict) and refutation.get("status") not in ("rejected", "withdrawn"):
                refuted.append(
                    {
                        "id": task_id,
                        "module": module,
                        "source": source,
                        "refutation": refutation,
                    }
                )
            else:
                open_count += 1
            continue
        try:
            files, needs_shim, grh_imports, index_status = resolve_closure(
                upstream, module, config.target_dir, config, index
            )
        except HarvestError as exc:
            blocked.append({"id": task_id, "reason": "verification_failed", "detail": str(exc)})
            continue
        # Target tree checks: never overwrite differing files.
        conflicts: list[str] = []
        missing: list[str] = []
        for item in files:
            rel_parts = Path(item.target_rel).parts
            base = repo_root.resolve()
            bad_parent = any((base.joinpath(*rel_parts[:i])).is_symlink() for i in range(1, len(rel_parts)))
            target_path = base.joinpath(*rel_parts)
            if bad_parent or target_path.is_symlink():
                conflicts.append(f"{item.target_rel} (symlink)")
            elif target_path.exists():
                if not target_path.is_file():
                    conflicts.append(f"{item.target_rel} (not a regular file)")
                elif target_path.read_bytes() != item.data:
                    conflicts.append(f"{item.target_rel} (content differs)")
            else:
                missing.append(item.target_rel)
        if conflicts:
            blocked.append(
                {
                    "id": task_id,
                    "reason": "target_conflict",
                    "detail": "; ".join(conflicts[:5]),
                }
            )
            continue
        if not missing and not adopt_existing:
            blocked.append(
                {
                    "id": task_id,
                    "reason": "target_exists",
                    "detail": "all target files already exist with matching content; rerun with --adopt-existing to record them in the lock",
                }
            )
            continue
        action = "adopt" if not missing else "copy"
        plan = TaskPlan(
            task_id=task_id,
            module=module,
            source=str(source),
            file=file_rel,
            module_sha256=files[0].sha256,
            files=files,
            needs_shim=needs_shim,
            grh_imports=grh_imports,
            action=action,
            index_status=index_status,
            upstream_author=_upstream_author(upstream, file_rel, config.upstream_repo),
        )
        (shim if needs_shim else ready).append(plan)

    return Plan(
        ready=ready,
        needs_shim=shim,
        blocked=blocked,
        refuted=refuted,
        locked=locked_ids,
        open_count=open_count,
        candidates=candidates,
        upstream_commit=upstream_commit,
    )


def lock_entry(task: TaskPlan, upstream_commit: str, target_dir: str) -> dict[str, Any]:
    timestamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = target_dir.rstrip("/") + "/"
    files = {}
    for item in task.files:
        rel = item.target_rel[len(prefix) :] if item.target_rel.startswith(prefix) else item.target_rel
        files[rel] = item.sha256
    return {
        "module": task.module,
        "source": task.source,
        "upstream_commit": upstream_commit,
        "needs_shim": task.needs_shim,
        "harvested_at": timestamp,
        "files": files,
    }
