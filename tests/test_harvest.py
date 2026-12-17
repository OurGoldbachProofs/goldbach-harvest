from __future__ import annotations

import contextlib
import dataclasses
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from goldbach_harvest import onboard  # noqa: E402
from goldbach_harvest.core import (  # noqa: E402
    HarvestError,
    load_lock as core_load_lock,
    VerifiedIndex,
    audit_source,
    build_plan,
    load_config,
    load_lock,
    load_lock_store,
    load_verified_index,
    find_case_collisions,
    normalize_source_prefix,
    source_matches,
    strip_lean_comments_and_strings,
)
from goldbach_harvest.publish import PublishError, publish_plan  # noqa: E402

PREFIX = "https://github.com/acme/demo/"
MAIN_FILE = "lean/Conjectures/Demo/MainThm.lean"
HELPER_FILE = "lean/Conjectures/Demo/Helper.lean"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    if env:
        full_env.update(env)
    proc = subprocess.run(["git", "-C", str(cwd), *args], text=True, capture_output=True, env=full_env)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc.stdout.strip()


def init_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", branch)
    git(path, "config", "user.name", "Tester")
    git(path, "config", "user.email", "tester@example.com")


def make_upstream(root: Path) -> Path:
    upstream = root / "upstream"
    init_repo(upstream)
    write(upstream / "research" / "gaps.json", json.dumps({
        "gaps": [
            {
                "id": "task-proof",
                "file": MAIN_FILE,
                "module": "Conjectures.Demo.MainThm",
                "source": PREFIX + "blob/abc/Main.lean",
                "statement": "P",
            },
            {
                "id": "task-sorry",
                "file": "lean/Conjectures/Demo/SorryThm.lean",
                "module": "Conjectures.Demo.SorryThm",
                "source": PREFIX + "blob/abc/Sorry.lean",
            },
            {
                "id": "task-unsupported",
                "file": "lean/Conjectures/Demo/UnsupportedThm.lean",
                "module": "Conjectures.Demo.UnsupportedThm",
                "source": PREFIX + "blob/abc/Unsupported.lean",
            },
            {
                "id": "task-refuted",
                "file": "lean/Conjectures/Demo/Refuted.lean",
                "module": "Conjectures.Demo.Refuted",
                "source": PREFIX + "tree/abc/refuted",
                "refutation": {"status": "pending", "pr": 1},
            },
            {
                "id": "task-open",
                "file": "lean/Conjectures/Demo/Open.lean",
                "module": "Conjectures.Demo.Open",
                "source": PREFIX + "tree/abc/open",
            },
            {
                "id": "task-conflict",
                "file": "lean/Conjectures/Demo/ConflictThm.lean",
                "module": "Conjectures.Demo.ConflictThm",
                "source": PREFIX + "blob/abc/Conflict.lean",
            },
            {
                "id": "task-locked",
                "file": "lean/Conjectures/Demo/LockedThm.lean",
                "module": "Conjectures.Demo.LockedThm",
                "source": PREFIX + "blob/abc/Locked.lean",
            },
            {
                "id": "task-contains",
                "file": "lean/Conjectures/Demo/Contains.lean",
                "module": "Conjectures.Demo.Contains",
                "source": "dataset special-token appendix",
            },
            {
                "id": "task-unmatched",
                "file": "lean/Conjectures/Demo/Other.lean",
                "module": "Conjectures.Demo.Other",
                "source": "https://github.com/acme/demo2/blob/abc/X.lean",
            },
        ]
    }))
    write(upstream / "research" / "problems.json", json.dumps({
        "demo": {
            "gaps": [
                {
                    "id": "task-problem",
                    "file": "lean/Conjectures/Demo/Problem.lean",
                    "module": "Conjectures.Demo.Problem",
                    "source": PREFIX + "blob/abc/Problem.lean",
                }
            ]
        }
    }))
    task_file = upstream / "research" / "problems" / "demo" / "routes" / "r" / "tasks" / "task-shim.json"
    write(task_file, json.dumps({
        "id": "task-shim",
        "file": "lean/Conjectures/Demo/ShimThm.lean",
        "module": "Conjectures.Demo.ShimThm",
        "source": PREFIX + "blob/abc/Shim.lean",
    }))
    write(upstream / MAIN_FILE, "import Conjectures.Demo.Helper\n\ntheorem main_thm : True := Helper.helper\n")
    write(upstream / HELPER_FILE, "import Mathlib\n\nlemma helper : True := trivial\n")
    write(upstream / "lean/Conjectures/Demo/Problem.lean", "import Mathlib\n\ntheorem problem : True := trivial\n")
    write(upstream / "lean/Conjectures/Demo/ShimThm.lean", "import Main\nimport Conjectures.Demo.Helper\n\ntheorem shim : True := Helper.helper\n")
    write(upstream / "lean/Conjectures/Demo/SorryThm.lean", "import Mathlib\n\ntheorem bad : False := by sorry\n")
    write(upstream / "lean/Conjectures/Demo/UnsupportedThm.lean", "import Foo.Bar\n")
    write(upstream / "lean/Conjectures/Demo/ConflictThm.lean", "import Mathlib\n\ntheorem conflict : True := trivial\n")
    write(upstream / "lean/Conjectures/Demo/LockedThm.lean", "import Mathlib\n\ntheorem locked : True := trivial\n")
    write(upstream / "lean/Conjectures/Demo/Other.lean", "import Mathlib\n")
    write(upstream / "lean/Conjectures/Demo/Contains.lean", "import Mathlib\n\ntheorem contains : True := trivial\n")
    write(upstream / "lean/Conjectures/Demo/Dynamic.lean", "import Mathlib\n\ntheorem dyn : True := trivial\n")
    write(upstream / "lean/lean-toolchain", "leanprover/lean4:v4.36.0\n")
    git(upstream, "add", "-A")
    git(
        upstream,
        "commit",
        "-q",
        "-m",
        "upstream",
        env={"GIT_AUTHOR_NAME": "Original Author", "GIT_AUTHOR_EMAIL": "orig@example.com"},
    )
    return upstream


def make_target(root: Path) -> tuple[Path, Path]:
    target = root / "target"
    init_repo(target)
    write(target / "README.md", "# demo\n")
    write(target / "Harvested/Conjectures/Demo/ConflictThm.lean", "different content\n")
    git(target, "add", "-A")
    git(target, "commit", "-q", "-m", "initial")
    remote = root / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(target, "remote", "add", "origin", str(remote))
    git(target, "push", "-q", "-u", "origin", "main")
    return target, remote


def make_config(root: Path, extra: str = "") -> Path:
    path = root / "harvest.toml"
    write(
        path,
        "[harvest]\n"
        f'source_prefixes = ["{PREFIX}"]\n'
        'target_dir = "Harvested"\n'
        'base_branch = "main"\n' + extra,
    )
    return path


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.upstream = make_upstream(self.root)
        self.target, self.remote = make_target(self.root)
        self.config = load_config(make_config(self.root))
        self.lock_path = self.target / "Harvested" / "harvest-lock.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def plan(self, **kwargs):
        lock = load_lock(self.lock_path)
        return build_plan(self.config, self.target, self.upstream, lock, VerifiedIndex.disabled(), **kwargs)

    def test_config_validation_and_matching(self) -> None:
        self.assertEqual(normalize_source_prefix("acme/demo/"), "https://github.com/acme/demo")
        self.assertTrue(source_matches(PREFIX + "blob/x", (PREFIX.rstrip("/"),)))
        self.assertFalse(source_matches("https://github.com/acme/demo2/blob/x", (PREFIX.rstrip("/"),)))
        with self.assertRaises(HarvestError):
            normalize_source_prefix("not a prefix")
        bad = self.root / "bad.toml"
        write(bad, '[harvest]\nsource_prefixes=["acme/demo"]\ntarget_dir="../escape"\n')
        with self.assertRaises(HarvestError):
            load_config(bad)
        with self.assertRaises(HarvestError):
            load_config(self.root / "missing.toml")

    def test_audit_and_comment_stripping(self) -> None:
        self.assertEqual(audit_source("-- sorry\n/- axiom foo -/\ndef x := \"sorry\"\n"), [])
        self.assertIn("sorry", audit_source("theorem bad : False := by sorry\n"))
        self.assertIn("axiom", audit_source("axiom foo : False\n"))
        self.assertIn("native_decide", audit_source("example : True := by native_decide\n"))
        self.assertIn("extern", audit_source('@[extern "x"] opaque f : Nat\n'))
        nested = "/- outer /- inner -/ still comment sorry -/ theorem ok : True := trivial"
        self.assertNotIn("sorry", strip_lean_comments_and_strings(nested))

    def test_build_plan_classification(self) -> None:
        lock = load_lock(self.lock_path)
        lock["tasks"]["task-locked"] = {"module": "Conjectures.Demo.LockedThm", "files": {}}
        plan = build_plan(self.config, self.target, self.upstream, lock, VerifiedIndex.disabled())
        self.assertEqual([t.task_id for t in plan.ready], ["task-problem", "task-proof"])
        self.assertEqual([t.task_id for t in plan.needs_shim], ["task-shim"])
        self.assertEqual([r["id"] for r in plan.refuted], ["task-refuted"])
        self.assertEqual(plan.locked, ["task-locked"])
        self.assertEqual(plan.open_count, 1)
        reasons = {b["id"]: b["reason"] for b in plan.blocked}
        self.assertEqual(reasons["task-sorry"], "verification_failed")
        self.assertEqual(reasons["task-unsupported"], "verification_failed")
        self.assertEqual(reasons["task-conflict"], "target_conflict")
        proof = next(t for t in plan.ready if t.task_id == "task-proof")
        self.assertEqual([f.module for f in proof.files], ["Conjectures.Demo.MainThm", "Conjectures.Demo.Helper"])
        self.assertEqual(proof.files[0].target_rel, "Harvested/Conjectures/Demo/MainThm.lean")
        self.assertEqual(proof.upstream_author["name"], "Original Author")
        self.assertFalse(proof.needs_shim)
        shim = plan.needs_shim[0]
        self.assertTrue(shim.needs_shim)
        self.assertEqual(shim.grh_imports, ["Main"])
        self.assertNotIn("task-unmatched", [t.task_id for t in plan.ready + plan.needs_shim])

    def test_verified_index_mismatch_and_match(self) -> None:
        digest = hashlib.sha256((self.upstream / MAIN_FILE).read_bytes()).hexdigest()
        index = VerifiedIndex.from_json(json.dumps({"Conjectures.Demo.MainThm": digest}), "test")
        plan = build_plan(self.config, self.target, self.upstream, load_lock(self.lock_path), index)
        self.assertIn("task-proof", [t.task_id for t in plan.ready])
        bad = VerifiedIndex.from_json(json.dumps({"Conjectures.Demo.MainThm": "0" * 64}), "test")
        plan = build_plan(self.config, self.target, self.upstream, load_lock(self.lock_path), bad)
        blocked = {b["id"]: b for b in plan.blocked}
        self.assertEqual(blocked["task-proof"]["reason"], "verification_failed")
        self.assertIn("digest mismatch", blocked["task-proof"]["detail"])
        self.assertIsInstance(load_verified_index("none"), VerifiedIndex)
        self.assertFalse(load_verified_index("none").entries)
        missing = load_verified_index(str(self.root / "nope.json"))
        self.assertIsNotNone(missing.error)

    def test_adopt_existing(self) -> None:
        for rel in ("Conjectures/Demo/MainThm.lean", "Conjectures/Demo/Helper.lean"):
            src = self.upstream / "lean" / rel
            dst = self.target / "Harvested" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        plan = self.plan()
        self.assertIn("target_exists", {b["id"]: b["reason"] for b in plan.blocked}.values())
        self.assertNotIn("task-proof", [t.task_id for t in plan.ready])
        adopted = self.plan(adopt_existing=True)
        proof = next(t for t in adopted.ready if t.task_id == "task-proof")
        self.assertEqual(proof.action, "adopt")

    def test_publish_no_pr_branches_and_lock(self) -> None:
        plan = self.plan()
        result = publish_plan(
            self.config, self.target, self.lock_path, load_lock(self.lock_path), plan,
            dry_run=False, no_pr=True, run_id="t1",
        )
        self.assertEqual(result["branches"]["ready"], "harvest/ready/t1")
        self.assertEqual(result["branches"]["needs_shim"], "harvest/needs-shim/t1")
        self.assertIsNone(result["prs"].get("ready"))
        remote_ready = git(self.remote, "show", "harvest/ready/t1:Harvested/Conjectures/Demo/MainThm.lean")
        self.assertIn("theorem main_thm", remote_ready)
        lock_proof = json.loads(git(self.remote, "show", "harvest/ready/t1:Harvested/.locks/task-proof.json"))
        self.assertEqual(lock_proof["schema_version"], 2)
        self.assertEqual(lock_proof["task_id"], "task-proof")
        self.assertIn("Conjectures/Demo/MainThm.lean", lock_proof["files"])
        ready_files = git(self.remote, "ls-tree", "-r", "--name-only", "harvest/ready/t1").splitlines()
        self.assertNotIn("Harvested/harvest-lock.json", ready_files)
        self.assertIn("Harvested/.locks/task-proof.json", ready_files)
        self.assertNotIn("Harvested/.locks/task-shim.json", ready_files)
        shim_lock = json.loads(git(self.remote, "show", "harvest/needs-shim/t1:Harvested/.locks/task-shim.json"))
        self.assertEqual(shim_lock["task_id"], "task-shim")
        shim_files = git(self.remote, "ls-tree", "-r", "--name-only", "harvest/needs-shim/t1")
        self.assertIn("Harvested/Conjectures/Demo/ShimThm.lean", shim_files)
        self.assertNotIn("Harvested/Conjectures/Demo/MainThm.lean", shim_files)
        self.assertNotIn("Harvested/.locks/task-proof.json", shim_files)
        authors = git(self.remote, "log", "--format=%an", "main..harvest/ready/t1").splitlines()
        self.assertTrue(authors and all(a == "Original Author" for a in authors))
        # The main working tree is never modified by publishing.
        self.assertEqual(git(self.target, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(git(self.target, "status", "--porcelain"), "")
        self.assertFalse((self.target / "Harvested/Conjectures/Demo/MainThm.lean").exists())
        refs = git(self.remote, "for-each-ref", "--format=%(refname)", "refs/heads")
        self.assertIn("refs/heads/harvest/ready/t1", refs)
        self.assertIn("refs/heads/harvest/needs-shim/t1", refs)

    def test_lock_skips_on_second_plan_and_legacy_compat(self) -> None:
        plan = self.plan()
        publish_plan(
            self.config, self.target, self.lock_path, load_lock(self.lock_path), plan,
            dry_run=False, no_pr=True, run_id="t2",
        )
        legacy_dir = self.root / "lockstore" / "Harvested"
        locks_dir = legacy_dir / ".locks"
        locks_dir.mkdir(parents=True)
        for task_id in ("task-proof", "task-problem"):
            locks_dir.joinpath(f"{task_id}.json").write_text(
                git(self.remote, "show", f"harvest/ready/t2:Harvested/.locks/{task_id}.json"),
                encoding="utf-8",
            )
        # Legacy single-file entries still load alongside per-task locks.
        legacy_dir.joinpath("harvest-lock.json").write_text(
            json.dumps({"schema_version": 1, "tasks": {"task-locked": {"module": "Conjectures.Demo.LockedThm", "files": {}}}}),
            encoding="utf-8",
        )
        store = load_lock_store(legacy_dir / "harvest-lock.json")
        self.assertIn("task-locked", store.tasks)
        plan2 = build_plan(self.config, self.target, self.upstream, store, VerifiedIndex.disabled())
        self.assertIn("task-proof", plan2.locked)
        self.assertIn("task-problem", plan2.locked)
        self.assertIn("task-locked", plan2.locked)
        self.assertNotIn("task-proof", [t.task_id for t in plan2.ready])


class MockHandler(BaseHTTPRequestHandler):
    server_state: dict = {}

    def log_message(self, *args):  # noqa: D401
        return

    def _send(self, code: int, payload) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        state = self.server_state
        state["requests"].append(("GET", parsed.path + ("?" + parsed.query if parsed.query else ""), None))
        if parsed.path == "/repos/acme/demo/pulls":
            self._send(200, state["pulls"])
            return
        if parsed.path == "/repos/acme/demo/issues":
            self._send(200, [{"title": t} for t in state["issues"]])
            return
        if parsed.path == "/api/v1/tasks":
            if state.get("api_failures", 0) > 0:
                state["api_failures"] -= 1
                self._send(503, {"message": "busy"})
                return
            query = parse_qs(parsed.query)
            tasks = state.get("api_tasks", [])
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["200"])[0])
            page = tasks[offset : offset + limit]
            self._send(200, {"total": len(tasks), "limit": limit, "offset": offset, "tasks": page})
            return
        if parsed.path.startswith("/api/v1/tasks/"):
            task_id = parsed.path.rsplit("/", 1)[-1]
            for task in state.get("api_tasks", []):
                if task.get("id") == task_id:
                    self._send(200, task)
                    return
            self._send(404, {"error": "task not found"})
            return
        if parsed.path == "/verified-imports.json":
            state["requests"].append(("GET", parsed.path, None))
            payload = gzip.compress(json.dumps(state.get("verified_index", {})).encode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if parsed.path == "/repos/acme/up/commits":
            self._send(200, [{
                "sha": "deadbeef",
                "commit": {"author": {"name": "API Author", "email": "api@example.com"}},
            }])
            return
        if parsed.path == "/orgs/acme/repos":
            self._send(200, state.get("org_repos", []))
            return
        if parsed.path == "/repos/acme/demo/git/trees/main":
            self._send(200, {"tree": [
                {"path": "README.md", "type": "blob"},
                {"path": "harvest.toml", "type": "blob"},
                {"path": ".github/workflows/harvest.yml", "type": "blob"},
            ], "truncated": False})
            return
        if parsed.path == "/repos/acme/other/git/trees/main":
            self._send(200, {"tree": [{"path": "README.md", "type": "blob"}], "truncated": False})
            return
        if parsed.path == "/repos/acme/newrepo":
            self._send(200, {"default_branch": "main"})
            return
        if parsed.path == "/repos/acme/newrepo/git/ref/heads/main":
            self._send(200, {"object": {"sha": "abc123"}})
            return
        if parsed.path.startswith("/repos/acme/newrepo/contents/"):
            self._send(404, {"message": "Not Found"})
            return
        if parsed.path.startswith("/repos/acme/newrepo/git/ref/heads/"):
            self._send(404, {"message": "Not Found"})
            return
        self._send(404, {"message": "not found"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        path = urlparse(self.path).path
        state = self.server_state
        state["requests"].append(("POST", path, body))
        if path == "/repos/acme/demo/pulls":
            state["pulls"].append({"body": body["body"], "html_url": f"https://example.test/pr/{len(state['pulls']) + 1}"})
            self._send(201, {"html_url": state["pulls"][-1]["html_url"]})
            return
        if path == "/repos/acme/demo/issues":
            state["issues"].append(body["title"])
            self._send(201, {"html_url": f"https://example.test/issues/{len(state['issues'])}"})
            return
        if path == "/repos/acme/newrepo/git/refs":
            self._send(201, {"ref": body.get("ref")})
            return
        if path == "/repos/acme/newrepo/pulls":
            state.setdefault("new_prs", []).append(body)
            self._send(201, {"html_url": "https://example.test/newpr/1"})
            return
        self._send(404, {"message": "not found"})

    def do_PUT(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        path = urlparse(self.path).path
        self.server_state["requests"].append(("PUT", path, body))
        self._send(201, {"content": {"path": path}})


class NewFeatureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.upstream = make_upstream(self.root)
        self.target, self.remote = make_target(self.root)
        self.config = load_config(make_config(self.root))
        self.lock_path = self.target / "Harvested" / "harvest-lock.json"
        self.state = {"requests": [], "pulls": [], "issues": []}
        MockHandler.server_state = self.state
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.api_base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _write_config(self, body: str):
        path = self.root / "custom.toml"
        write(path, "[harvest]\n" + body)
        return load_config(path)

    def test_audit_covers_new_escape_patterns(self) -> None:
        cases = {
            "bv_decide": "example : True := by bv_decide\n",
            "Float": "def x : Float := 1.0\n",
            "backward_option": "set_option backward.isDefEq.respectTransparency false\n",
            "partial": "partial def loop : Nat := loop\n",
            "initialize": "initialize foo : IO Unit := pure ()\n",
            "ofReduceBool": "theorem t : True := Lean.ofReduceBool _\n",
            "unsafe": "unsafe def bad : Nat := 0\n",
        }
        for expected, source in cases.items():
            self.assertIn(expected, audit_source(source), expected)

    def test_dynamic_api_tasks_batch_manifest_and_retries(self) -> None:
        dynamic_sha = hashlib.sha256((self.upstream / "lean/Conjectures/Demo/Dynamic.lean").read_bytes()).hexdigest()
        self.state["api_tasks"] = [
            {
                "id": "L-dyn-1",
                "status": "proved",
                "source": "https://github.com/other/paper",
                "verified_proof": {
                    "module": "Conjectures.Demo.Dynamic",
                    "entry_file": "lean/Conjectures/Demo/Dynamic.lean",
                    "entry_sha256": dynamic_sha,
                },
            },
            {
                "id": "L-dyn-missing",
                "status": "proved",
                "verified_proof": {
                    "module": "Conjectures.Demo.Missing",
                    "entry_file": "lean/Conjectures/Demo/Missing.lean",
                },
            },
            {
                "id": "L-other-1",
                "status": "proved",
                "verified_proof": {
                    "module": "Conjectures.Demo.MainThm",
                    "entry_file": "lean/Conjectures/Demo/MainThm.lean",
                },
            },
        ]
        self.state["api_failures"] = 2
        cfg = self._write_config(
            f'task_id_prefixes = ["L-dyn-"]\n'
            f'api_base_url = "{self.api_base}"\n'
            f'target_dir = "Harvested"\n'
        )
        with mock.patch.dict(os.environ, {
            "GOLDBACH_HARVEST_RETRY_BASE": "0.01",
            "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1",
        }):
            plan = build_plan(cfg, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        self.assertEqual([t.task_id for t in plan.ready], ["L-dyn-1"])
        self.assertEqual(plan.ready[0].upstream_author["name"], "Original Author")
        deferred = {d["id"]: d for d in plan.deferred}
        self.assertEqual(deferred["L-dyn-missing"]["reason"], "verified_proof_not_in_upstream")
        self.assertEqual(plan.counts()["deferred"], 1)
        api_requests = [r for r in self.state["requests"] if r[1].startswith("/api/v1/tasks")]
        self.assertEqual(len(api_requests), 3)  # two 503s then success

        write(
            self.target / "manifest.json",
            json.dumps({"tasks": [{
                "id": "L-batch-1",
                "module": "Conjectures.Demo.Dynamic",
                "file": "lean/Conjectures/Demo/Dynamic.lean",
                "source": "paper special-token",
            }]}),
        )
        cfg2 = self._write_config(
            'source_contains = ["special-token"]\n'
            'batch_manifest_paths = ["manifest.json"]\n'
            'target_dir = "Harvested"\n'
        )
        plan2 = build_plan(cfg2, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        self.assertEqual([t.task_id for t in plan2.ready], ["L-batch-1", "task-contains"])
        self.assertEqual(next(t for t in plan2.ready if t.task_id == "L-batch-1").source, "paper special-token")

        self.state["requests"].clear()
        cfg3 = self._write_config(
            f'task_ids = ["L-dyn-1", "L-shared-missing"]\n'
            f'api_base_url = "{self.api_base}"\n'
            f'target_dir = "Harvested"\n'
        )
        plan3 = build_plan(cfg3, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        self.assertEqual([t.task_id for t in plan3.ready], ["L-dyn-1"])
        single_requests = [r for r in self.state["requests"] if r[1].startswith("/api/v1/tasks/")]
        self.assertEqual(len(single_requests), 2)

    def test_request_with_retries_sends_gzip_and_decompresses(self) -> None:
        from goldbach_harvest.core import request_with_retries

        seen_headers: list[str] = []

        class GzipHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen_headers.append(self.headers.get("Accept-Encoding", ""))
                body = gzip.compress(json.dumps({"tasks": [{"id": "L-gz-1"}]}).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), GzipHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/api/v1/tasks"
            status, headers, raw = request_with_retries(url, timeout=10)
            self.assertEqual(status, 200)
            self.assertIn("gzip", seen_headers[0].lower())
            self.assertNotIn("content-encoding", {k.lower() for k in headers})
            self.assertEqual(json.loads(raw.decode("utf-8"))["tasks"][0]["id"], "L-gz-1")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_require_verified_index(self) -> None:
        strict = dataclasses.replace(self.config, require_verified_index=True)
        plan = build_plan(strict, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        self.assertEqual(plan.ready, [])
        self.assertEqual(plan.needs_shim, [])
        reasons = {b["id"]: b["detail"] for b in plan.blocked}
        self.assertIn("index unavailable", reasons["task-proof"])
        digest = lambda rel: hashlib.sha256((self.upstream / rel).read_bytes()).hexdigest()
        entries = {
            "Conjectures.Demo.MainThm": digest(MAIN_FILE),
            "Conjectures.Demo.Helper": digest(HELPER_FILE),
            "Conjectures.Demo.Problem": digest("lean/Conjectures/Demo/Problem.lean"),
            "Conjectures.Demo.ShimThm": digest("lean/Conjectures/Demo/ShimThm.lean"),
        }
        index = VerifiedIndex.from_json(json.dumps(entries), "test")
        plan2 = build_plan(strict, self.target, self.upstream, load_lock(self.lock_path), index)
        self.assertEqual([t.task_id for t in plan2.ready], ["task-problem", "task-proof"])
        self.assertEqual([t.task_id for t in plan2.needs_shim], ["task-shim"])
        self.assertEqual(plan2.counts()["verified_files"], 5)

    def test_toolchain_mismatch_warning(self) -> None:
        write(self.target / "lean-toolchain", "leanprover/lean4:v4.0.0\n")
        plan = build_plan(self.config, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        self.assertTrue(any("lean-toolchain mismatch" in w for w in plan.warnings), plan.warnings)

    def test_publish_failure_leaves_target_clean(self) -> None:
        plan = build_plan(self.config, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        git(self.target, "remote", "set-url", "origin", str(self.root / "missing-remote.git"))
        with self.assertRaises(PublishError):
            publish_plan(
                self.config, self.target, self.lock_path, load_lock(self.lock_path), plan,
                dry_run=False, no_pr=True, run_id="fail1",
            )
        self.assertEqual(git(self.target, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(git(self.target, "status", "--porcelain"), "")
        self.assertFalse((self.target / "Harvested/Conjectures/Demo/MainThm.lean").exists())
        worktrees = git(self.target, "worktree", "list", "--porcelain")
        self.assertEqual(worktrees.count("worktree "), 1)

    def test_gzip_verified_index_and_lock_validation(self) -> None:
        self.state["verified_index"] = {"Conjectures.Demo.Dynamic": "a" * 64}
        with mock.patch.dict(os.environ, {
            "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1",
            "GOLDBACH_HARVEST_RETRY_BASE": "0.01",
        }):
            index = load_verified_index(f"{self.api_base}/verified-imports.json")
        self.assertEqual(index.error, "")
        self.assertEqual(index.entries, {"Conjectures.Demo.Dynamic": "a" * 64})
        bad = self.root / "bad-lock.json"
        write(bad, json.dumps({"schema_version": 1, "tasks": {"task-x": {"module": "Conjectures.X", "files": {"a.lean": "not-a-sha"}}}}))
        with self.assertRaises(HarvestError):
            core_load_lock(bad)
        write(bad, json.dumps({"schema_version": 2, "tasks": {}}))
        with self.assertRaises(HarvestError):
            core_load_lock(bad)

    def test_batched_publishing_and_per_task_locks(self) -> None:
        cfg = dataclasses.replace(self.config, max_tasks_per_pr=1)
        locked = {"schema_version": 1, "tasks": {"task-locked": {"module": "Conjectures.Demo.LockedThm", "files": {}}}}
        plan = build_plan(cfg, self.target, self.upstream, locked, VerifiedIndex.disabled())
        result = publish_plan(
            cfg, self.target, self.lock_path, load_lock(self.lock_path), plan,
            dry_run=False, no_pr=True, run_id="batch1",
        )
        self.assertEqual(result["branches"]["ready"], "harvest/ready/batch1-p1")
        self.assertEqual(len(result["batches"]["ready"]), 2)
        self.assertEqual(result["batches"]["ready"][0]["branch"], "harvest/ready/batch1-p1")
        self.assertEqual(result["batches"]["ready"][1]["branch"], "harvest/ready/batch1-p2")
        self.assertEqual(result["batches"]["needs_shim"][0]["branch"], "harvest/needs-shim/batch1")
        # Each ready batch carries its own per-task lock, never a shared lock file.
        p1 = git(self.remote, "ls-tree", "-r", "--name-only", "harvest/ready/batch1-p1").splitlines()
        p2 = git(self.remote, "ls-tree", "-r", "--name-only", "harvest/ready/batch1-p2").splitlines()
        self.assertIn("Harvested/.locks/task-problem.json", p1)
        self.assertNotIn("Harvested/.locks/task-proof.json", p1)
        self.assertIn("Harvested/.locks/task-proof.json", p2)
        self.assertNotIn("Harvested/.locks/task-problem.json", p2)

    def test_locked_refuted_alert_case_collision_and_symlink(self) -> None:
        lock = {"schema_version": 1, "tasks": {
            "task-locked": {"module": "Conjectures.Demo.LockedThm", "files": {}},
        }}
        # A previously harvested task whose record is now refuted still alerts.
        gaps_path = self.upstream / "research" / "gaps.json"
        gaps = json.loads(gaps_path.read_text())
        for entry in gaps["gaps"]:
            if entry["id"] == "task-locked":
                entry["refutation"] = {"status": "verified", "pr": 9}
        gaps_path.write_text(json.dumps(gaps))
        plan = build_plan(self.config, self.target, self.upstream, lock, VerifiedIndex.disabled())
        alerts = {a["id"]: a for a in plan.refuted}
        self.assertIn("task-locked", alerts)
        self.assertTrue(alerts["task-locked"]["previously_harvested"])
        self.assertNotIn("task-locked", plan.locked)

        # Pure case collision detection.
        self.assertEqual(find_case_collisions(["A/X.lean", "a/x.lean"]), [("A/X.lean", "a/x.lean")])
        self.assertEqual(find_case_collisions(["A/X.lean", "B/x.lean"]), [])

        # Existing target file with different casing blocks the task.
        existing = self.target / "Harvested/Conjectures/Demo/mainthm.lean"
        existing.write_bytes((self.upstream / MAIN_FILE).read_bytes())
        plan2 = build_plan(self.config, self.target, self.upstream, {}, VerifiedIndex.disabled())
        blocked = {b["id"]: b for b in plan2.blocked}
        self.assertEqual(blocked["task-proof"]["reason"], "target_conflict")
        self.assertIn("case collision", blocked["task-proof"]["detail"])

        # Upstream symlink is rejected by the reader.
        sym_repo = self.root / "symup"
        init_repo(sym_repo)
        outside = self.root / "outside.lean"
        write(outside, "import Mathlib\n")
        link = sym_repo / "lean/Conjectures/Demo/Link.lean"
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, link)
        from goldbach_harvest.core import UpstreamView
        view = UpstreamView(sym_repo)
        with self.assertRaises(HarvestError):
            view.read("lean/Conjectures/Demo/Link.lean")

    def test_aggregate_imports_and_conflict(self) -> None:
        cfg = dataclasses.replace(self.config, aggregate_imports=True)
        plan = build_plan(cfg, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
        publish_plan(
            cfg, self.target, self.lock_path, load_lock(self.lock_path), plan,
            dry_run=False, no_pr=True, run_id="agg1",
        )
        aggregate = git(self.remote, "show", "harvest/ready/agg1:Harvested.lean")
        self.assertTrue(aggregate.startswith("-- Generated by goldbach-harvest."))
        self.assertIn("import Conjectures.Demo.MainThm", aggregate)
        self.assertIn("import Conjectures.Demo.Problem", aggregate)
        shim_files = git(self.remote, "ls-tree", "-r", "--name-only", "harvest/needs-shim/agg1").splitlines()
        self.assertNotIn("Harvested.lean", shim_files)
        self.assertIn("Harvested/.locks/task-shim.json", shim_files)

        write(self.target / "Harvested.lean", "-- hand written\n")
        plan2 = build_plan(cfg, self.target, self.upstream, {"schema_version": 1, "tasks": {}}, VerifiedIndex.disabled())
        self.assertEqual(plan2.ready, [])
        self.assertTrue(plan2.blocked and all(b["reason"] == "aggregate_conflict" for b in plan2.blocked))

    def test_shallow_clone_author_uses_api_fallback(self) -> None:
        up2 = self.root / "up2"
        init_repo(up2)
        write(up2 / "research/gaps.json", json.dumps({"gaps": [{
            "id": "task-shallow",
            "file": "lean/Conjectures/Demo/Shallow.lean",
            "module": "Conjectures.Demo.Shallow",
            "source": "https://github.com/acme/demo/blob/x/Shallow.lean",
        }]}))
        write(up2 / "lean/Conjectures/Demo/Shallow.lean", "import Mathlib\n\ntheorem s : True := trivial\n")
        write(up2 / "lean/lean-toolchain", "leanprover/lean4:v4.36.0\n")
        git(up2, "add", "-A")
        git(up2, "commit", "-q", "-m", "add lemma", env={
            "GIT_AUTHOR_NAME": "Original Author", "GIT_AUTHOR_EMAIL": "orig@example.com",
        })
        write(up2 / "README.md", "later\n")
        git(up2, "add", "README.md")
        git(up2, "commit", "-q", "-m", "bot merge", env={
            "GIT_AUTHOR_NAME": "goldbach-proof-ci[bot]",
            "GIT_AUTHOR_EMAIL": "bot@example.com",
        })
        shallow = self.root / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{up2}", str(shallow)],
            check=True, capture_output=True,
        )
        self.assertTrue((shallow / ".git/shallow").exists())
        cfg = dataclasses.replace(self.config, upstream_repo="acme/up")
        env = {
            "GITHUB_API_URL": self.api_base,
            "GH_TOKEN": "dummy",
            "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1",
        }
        with mock.patch.dict(os.environ, env):
            plan = build_plan(cfg, self.target, shallow, {"schema_version": 1, "tasks": {}}, VerifiedIndex.disabled())
        self.assertEqual([t.task_id for t in plan.ready], ["task-shallow"])
        self.assertEqual(plan.ready[0].upstream_author["name"], "API Author")

    def test_local_only_materialize_without_git(self) -> None:
        from goldbach_harvest.cli import main as cli_main

        plain_dir = self.root / "plain_outbox"
        plain_dir.mkdir()
        cfg = plain_dir / "harvest.toml"
        cfg.write_text(
            '[harvest]\n'
            'source_prefixes = ["https://github.com/acme/demo"]\n'
            'target_dir = "Harvested"\n'
            'aggregate_imports = true\n',
            encoding="utf-8",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main([
                "run",
                "--config", str(cfg),
                "--repo-root", str(plain_dir),
                "--upstream", str(self.upstream),
                "--verified-index", "none",
                "--local-only",
                "--json",
            ])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["publish"]["mode"], "local_only")
        self.assertEqual(report["publish"]["aggregate_file"], "Harvested.lean")
        self.assertIn("Harvested/.locks/task-shim.json", report["publish"]["lock_files"])
        self.assertTrue((plain_dir / "Harvested/Conjectures/Demo/MainThm.lean").is_file())
        self.assertTrue((plain_dir / "Harvested/Conjectures/Demo/Helper.lean").is_file())
        self.assertTrue((plain_dir / "Harvested/Conjectures/Demo/ShimThm.lean").is_file())
        self.assertTrue((plain_dir / "Harvested/.locks/task-proof.json").is_file())
        self.assertTrue((plain_dir / "Harvested/.locks/task-shim.json").is_file())
        lock_doc = json.loads((plain_dir / "Harvested/.locks/task-proof.json").read_text(encoding="utf-8"))
        self.assertEqual(lock_doc["schema_version"], 2)
        self.assertEqual(lock_doc["task_id"], "task-proof")
        agg = (plain_dir / "Harvested.lean").read_text(encoding="utf-8")
        self.assertIn("import Conjectures.Demo.MainThm", agg)
        self.assertNotIn("Conjectures.Demo.ShimThm", agg)
        # Human output mentions local-only materialization details.
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = cli_main([
                "run",
                "--config", str(cfg),
                "--repo-root", str(plain_dir),
                "--upstream", str(self.upstream),
                "--verified-index", "none",
                "--local-only",
            ])
        self.assertEqual(rc2, 0)
        self.assertIn("local-only: 0 task(s), 0 file(s) written", buf2.getvalue())
        self.assertIn("locked=5", buf2.getvalue())
        # Second run should see everything locked and write nothing new.
        lock2 = load_lock_store(plain_dir / "Harvested/harvest-lock.json")
        plan2 = build_plan(load_config(cfg), plain_dir, self.upstream, lock2, VerifiedIndex.disabled())
        self.assertEqual(plan2.ready, [])
        self.assertEqual(plan2.needs_shim, [])
        self.assertIn("task-proof", plan2.locked)


class PublishAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.upstream = make_upstream(self.root)
        self.target, self.remote = make_target(self.root)
        self.config = load_config(make_config(self.root))
        self.lock_path = self.target / "Harvested" / "harvest-lock.json"
        self.base_sha = git(self.target, "rev-parse", "HEAD")

        self.state = {"requests": [], "pulls": [], "issues": []}
        MockHandler.server_state = self.state
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_open_pr_dedupe_and_refuted_issue(self) -> None:
        env = {
            "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
            "GITHUB_REPOSITORY": "acme/demo",
            "GH_TOKEN": "dummy",
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            # Pre-existing open PR claims task-problem.
            self.state["pulls"].append({
                "body": "<!-- goldbach-harvest:task:task-problem -->",
                "html_url": "https://example.test/pr/existing",
            })
            plan = build_plan(self.config, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
            result = publish_plan(
                self.config, self.target, self.lock_path, load_lock(self.lock_path), plan,
                dry_run=False, no_pr=False, run_id="api1",
            )
            self.assertIn("task-problem", result["skipped_existing_pr"])
            self.assertEqual(result["prs"]["ready"], "https://example.test/pr/2")
            self.assertEqual(result["prs"]["needs_shim"], "https://example.test/pr/3")
            self.assertEqual(len(result["issues"]), 1)
            ready_post = [b for m, p, b in self.state["requests"] if m == "POST" and p == "/repos/acme/demo/pulls"][0]
            self.assertNotIn("goldbach-harvest:task:task-problem -->", ready_post["body"])
            self.assertIn("goldbach-harvest:task:task-proof -->", ready_post["body"])
            self.assertTrue(ready_post["body"])
            shim_post = [b for m, p, b in self.state["requests"] if m == "POST" and p == "/repos/acme/demo/pulls"][1]
            self.assertTrue(shim_post["draft"])
            self.assertIn("task-shim", shim_post["body"])
            self.assertIn("grh_show_term", shim_post["body"])

            # Second run on the same base: every task is in an open PR, issue exists.
            self.assertEqual(git(self.target, "rev-parse", "HEAD"), self.base_sha)
            self.assertEqual(git(self.target, "status", "--porcelain"), "")
            self.state["requests"].clear()
            plan2 = build_plan(self.config, self.target, self.upstream, load_lock(self.lock_path), VerifiedIndex.disabled())
            result2 = publish_plan(
                self.config, self.target, self.lock_path, load_lock(self.lock_path), plan2,
                dry_run=False, no_pr=False, run_id="api2",
            )
            self.assertIn("task-proof", result2["skipped_existing_pr"])
            self.assertIn("task-shim", result2["skipped_existing_pr"])
            self.assertEqual(result2["issues"], [])
            posts = [r for r in self.state["requests"] if r[0] == "POST"]
            self.assertEqual(posts, [])


class OnboardTests(unittest.TestCase):
    def test_stagger_cron_and_generate(self) -> None:
        cron = onboard.stagger_cron("demo")
        parts = cron.split()
        self.assertEqual(cron, onboard.stagger_cron("demo"))
        self.assertEqual(parts[2:], ["*", "*", "*"])
        a, b = (int(x) for x in parts[0].split(","))
        self.assertEqual((b - a) % 60, 30)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            written = onboard.generate(repo, source_prefix=["acme/demo"], cron="7,37 * * * *", ref="v0.1.1")
            self.assertEqual(len(written), 2)
            toml = (repo / "harvest.toml").read_text()
            self.assertIn('"https://github.com/acme/demo"', toml)
            yml = (repo / ".github/workflows/harvest.yml").read_text()
            self.assertIn('cron: "7,37 * * * *"', yml)
            self.assertIn("harvest-reusable.yml@v0.1.1", yml)
            with self.assertRaises(HarvestError):
                onboard.generate(repo, source_prefix=["acme/demo"])
            onboard.generate(repo, source_prefix=["acme/other"], force=True)


class OnboardAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {"requests": [], "pulls": [], "issues": []}
        MockHandler.server_state = self.state
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_inventory_and_apply_pr_with_mock_api(self) -> None:
        self.state["org_repos"] = [
            {"name": "demo", "default_branch": "main", "private": False, "archived": False},
            {"name": "other", "default_branch": "main", "private": False, "archived": False},
        ]
        env = {
            "GITHUB_API_URL": self.base,
            "GITHUB_REPOSITORY": "",
            "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1",
            "GOLDBACH_HARVEST_RETRY_BASE": "0.01",
        }
        with mock.patch.dict(os.environ, env):
            data = onboard.inventory("acme", token="dummy")
            rows = {row["repo"]: row for row in data["repos"]}
            self.assertTrue(rows["demo"]["onboarded"])
            self.assertFalse(rows["other"]["onboarded"])
            tree_requests = [r for r in self.state["requests"] if "/git/trees/" in r[1]]
            self.assertEqual(len(tree_requests), 2)
            url = onboard.apply_pr(
                "acme/newrepo",
                source_prefix=["acme/demo"],
                cron="7,37 * * * *",
                ref="v0.1.2",
                token="dummy",
            )
        self.assertEqual(url, "https://example.test/newpr/1")
        puts = [r for r in self.state["requests"] if r[0] == "PUT"]
        self.assertEqual(len(puts), 2)
        self.assertIn("harvest.toml", puts[0][1])
        self.assertIn(".github/workflows/harvest.yml", puts[1][1])
        pr = self.state["new_prs"][0]
        self.assertEqual(pr["head"], "harvest/onboard")
        self.assertEqual(pr["base"], "main")


class GitHardeningTests(unittest.TestCase):
    def test_run_git_timeout_includes_stderr_diagnostics(self) -> None:
        from goldbach_harvest.publish import _run_git

        exc = subprocess.TimeoutExpired(
            cmd=["git", "push"],
            timeout=15,
            stderr=b"remote: stalled on HTTP/2 stream\n",
        )
        with mock.patch("goldbach_harvest.publish.subprocess.run", side_effect=exc):
            with self.assertRaises(PublishError) as ctx:
                _run_git(Path("."), ["push", "origin", "HEAD"], timeout=15)
        self.assertIn("timed out after 15s", str(ctx.exception))
        self.assertIn("stalled on HTTP/2 stream", str(ctx.exception))

    def test_unique_branch_and_push_use_http11(self) -> None:
        from goldbach_harvest.publish import _publish_group

        recorded_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            recorded_cmds.append(cmd)
            if "ls-remote" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "worktree" in cmd and "add" in cmd:
                Path(cmd[cmd.index("--detach") + 1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locks_dir = root / "Harvested" / ".locks"
            task = mock.Mock(task_id="L-demo-1")
            cfg = mock.Mock()
            with (
                mock.patch("goldbach_harvest.publish.subprocess.run", side_effect=fake_run),
                mock.patch("goldbach_harvest.publish._commit_task"),
            ):
                res = _publish_group(
                    root,
                    "deadbeef",
                    "main",
                    "acme/demo",
                    None,
                    cfg,
                    {},
                    locks_dir,
                    "cafebabe",
                    [task],
                    branch_prefix="harvest/ready",
                    run_id="test1",
                    title="t",
                    draft=False,
                    no_pr=True,
                )
        self.assertEqual(res["branch"], "harvest/ready/test1")
        ls_cmds = [c for c in recorded_cmds if "ls-remote" in c]
        push_cmds = [c for c in recorded_cmds if "push" in c]
        self.assertEqual(len(ls_cmds), 1)
        self.assertIn("http.version=HTTP/1.1", ls_cmds[0])
        self.assertEqual(len(push_cmds), 1)
        self.assertIn("http.version=HTTP/1.1", push_cmds[0])

    def test_upstream_view_caches_blobs_and_reports_timeout(self) -> None:
        from goldbach_harvest.core import UpstreamView

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_repo(repo)
            write(repo / "lean/Conjectures/Demo/A.lean", "theorem a : True := trivial\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "init")
            (repo / "lean/Conjectures/Demo/A.lean").unlink()

            view = UpstreamView(repo)
            view.tree()
            real_run = subprocess.run
            calls = 0

            def counting_run(*args: Any, **kwargs: Any) -> Any:
                nonlocal calls
                calls += 1
                return real_run(*args, **kwargs)

            with mock.patch("goldbach_harvest.core.subprocess.run", side_effect=counting_run):
                first = view.read("lean/Conjectures/Demo/A.lean")
                second = view.read("lean/Conjectures/Demo/A.lean")
            self.assertEqual(first, second)
            self.assertEqual(calls, 1)

            view2 = UpstreamView(repo)
            view2.tree()
            timeout_exc = subprocess.TimeoutExpired(
                cmd=["git", "show"], timeout=120, stderr=b"promisor fetch hung\n"
            )
            with mock.patch("goldbach_harvest.core.subprocess.run", side_effect=timeout_exc):
                with self.assertRaises(HarvestError) as ctx:
                    view2.read("lean/Conjectures/Demo/A.lean")
            self.assertIn("timed out after 120s", str(ctx.exception))
            self.assertIn("promisor fetch hung", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
