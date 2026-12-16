from __future__ import annotations

import hashlib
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
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from goldbach_harvest import onboard  # noqa: E402
from goldbach_harvest.core import (  # noqa: E402
    HarvestError,
    VerifiedIndex,
    audit_source,
    build_plan,
    load_config,
    load_lock,
    load_verified_index,
    normalize_source_prefix,
    source_matches,
    strip_lean_comments_and_strings,
)
from goldbach_harvest.publish import publish_plan  # noqa: E402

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
        remote_ready = git(self.target, "show", "harvest/ready/t1:Harvested/Conjectures/Demo/MainThm.lean")
        self.assertIn("theorem main_thm", remote_ready)
        lock_ready = json.loads(git(self.target, "show", "harvest/ready/t1:Harvested/harvest-lock.json"))
        self.assertIn("task-proof", lock_ready["tasks"])
        self.assertIn("Conjectures/Demo/MainThm.lean", lock_ready["tasks"]["task-proof"]["files"])
        self.assertNotIn("task-shim", lock_ready["tasks"])
        shim_lock = json.loads(git(self.target, "show", "harvest/needs-shim/t1:Harvested/harvest-lock.json"))
        self.assertIn("task-shim", shim_lock["tasks"])
        self.assertNotIn("task-proof", shim_lock["tasks"])
        shim_files = git(self.target, "ls-tree", "-r", "--name-only", "harvest/needs-shim/t1")
        self.assertIn("Harvested/Conjectures/Demo/ShimThm.lean", shim_files)
        self.assertNotIn("Harvested/Conjectures/Demo/MainThm.lean", shim_files)
        authors = git(self.target, "log", "--format=%an", "main..harvest/ready/t1").splitlines()
        self.assertTrue(authors and all(a == "Original Author" for a in authors))
        refs = git(self.remote, "for-each-ref", "--format=%(refname)", "refs/heads")
        self.assertIn("refs/heads/harvest/ready/t1", refs)
        self.assertIn("refs/heads/harvest/needs-shim/t1", refs)

    def test_lock_skips_on_second_plan(self) -> None:
        plan = self.plan()
        publish_plan(
            self.config, self.target, self.lock_path, load_lock(self.lock_path), plan,
            dry_run=False, no_pr=True, run_id="t2",
        )
        lock_text = git(self.target, "show", "harvest/ready/t2:Harvested/harvest-lock.json")
        lock_file = self.root / "lock.json"
        lock_file.write_text(lock_text, encoding="utf-8")
        lock = load_lock(lock_file)
        plan2 = build_plan(self.config, self.target, self.upstream, lock, VerifiedIndex.disabled())
        self.assertIn("task-proof", plan2.locked)
        self.assertIn("task-problem", plan2.locked)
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
        self._send(404, {"message": "not found"})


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
            git(self.target, "checkout", "-q", "-B", "main", self.base_sha)
            git(self.target, "clean", "-qfd")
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
            written = onboard.generate(repo, source_prefix=["acme/demo"], cron="7,37 * * * *", ref="v0.1.0")
            self.assertEqual(len(written), 2)
            toml = (repo / "harvest.toml").read_text()
            self.assertIn('"https://github.com/acme/demo"', toml)
            yml = (repo / ".github/workflows/harvest.yml").read_text()
            self.assertIn('cron: "7,37 * * * *"', yml)
            self.assertIn("harvest-reusable.yml@v0.1.0", yml)
            with self.assertRaises(HarvestError):
                onboard.generate(repo, source_prefix=["acme/demo"])
            onboard.generate(repo, source_prefix=["acme/other"], force=True)


if __name__ == "__main__":
    unittest.main()
