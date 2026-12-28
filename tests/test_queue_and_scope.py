#!/usr/bin/env python3
"""Tests for QUEUE.json DAG, quota backoff, LANES.jsonl, and scope-check."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import cli as rcli  # noqa: E402
from core import health as rhealth  # noqa: E402
from core import relay as rrelay  # noqa: E402

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def node(nid: str, **overrides) -> dict:
    return {
        "id": nid, "title": f"Task {nid}", "kind": "task", "epic": "core", "release": "v0.1",
        "priority": 10, "effort": "medium", "hardware": "local", "loc_cap": 20,
        "depends_on": [], "paths": [f"src/{nid}"], "capability": f"cap.{nid}",
        "consumer": f"src/{nid}/main.py", "oracle_fails_on_base": True, "status": "READY",
        "attempts": 0, "max_attempts": 2, "updated_at": rrelay.format_utc(NOW - timedelta(hours=1)),
        **overrides,
    }


class QueueAndScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], env=GIT_ENV, check=True)
        (self.repo / "src/a").mkdir(parents=True)
        (self.repo / "src/a/main.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], env=GIT_ENV, check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], env=GIT_ENV, check=True)
        sha = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], env=GIT_ENV, text=True).strip()
        subprocess.run(["git", "-C", str(self.repo), "update-ref", "refs/remotes/origin/main", sha], env=GIT_ENV, check=True)
        self.host = rhealth.Host(home=self.tmp / "home", proc=self.tmp / "proc", tmp_dirs=(self.tmp / "tmp",))
        self.ctl("init", "--gh-repo", "acme/repo")
        self.ctl("claim-lease", "--bootstrap", "--owner-id", "tower")

    def run_cmd(self, cmd: list[str], timeout: int) -> tuple[int, str, str]:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=GIT_ENV)
        return p.returncode, p.stdout, p.stderr

    def ctl(self, *argv: str, cwd: Path | None = None) -> tuple[int, object]:
        base = rcli.default_deps()
        deps = rcli.Deps(self.run_cmd, lambda: NOW, base.read_text, base.write_text, env={"RONOVE_SESSION_ID": "tower"}, host=self.host)
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(Path, "cwd", return_value=cwd or self.repo):
            rc = rcli.run_cli(list(argv), deps=deps)
        out = buf.getvalue()
        return rc, json.loads(out) if "--json" in argv else out

    def write_queue(self, *nodes: dict) -> None:
        (self.repo / ".ronove/QUEUE.json").write_text(json.dumps({"schema_version": 1, "nodes": list(nodes)}), encoding="utf-8")

    def test_validate_catches_cycles_and_overlapping_running(self) -> None:
        self.write_queue(node("a", depends_on=["b"]), node("b", depends_on=["a"]))
        rc, res = self.ctl("queue", "validate", "--json")
        self.assertEqual(rc, 1)
        self.assertTrue(any("cycle" in e for e in res["errors"]))

        self.write_queue(node("a", status="RUNNING", paths=["src/a"]), node("b", status="RUNNING", paths=["src/a/sub"]))
        rc2, res2 = self.ctl("queue", "validate", "--json")
        self.assertEqual(rc2, 1)
        self.assertTrue(any("overlapping" in e for e in res2["errors"]))

    def test_quota_fail_preserves_attempts_and_respects_not_before(self) -> None:
        self.write_queue(node("a"), node("b", priority=20))
        self.assertEqual(self.ctl("queue", "claim", "a", "--lane", "l1", "--offline", "--json")[0], 0)
        # Reject naive timestamp without offset.
        rc_bad, bad = self.ctl("queue", "fail", "a", "--quota", "--not-before", "2026-06-01T14:00:00", "--json")
        self.assertEqual((rc_bad, bad["error"]), (1, "INVALID_NOT_BEFORE"))

        rc, res = self.ctl("queue", "fail", "a", "--quota", "--not-before", "2026-06-01T15:00:00+02:00", "--json")
        self.assertEqual((rc, res["node"]["status"], res["node"]["attempts"], res["node"]["not_before"]), (0, "READY", 0, "2026-06-01T13:00:00Z"))

        # `next` skips `a` while waiting and picks `b`.
        rc_n, nxt = self.ctl("queue", "next", "--json")
        self.assertEqual((rc_n, [n["id"] for n in nxt["items"]], nxt["waiting"]), (0, ["b"], {"a": "2026-06-01T13:00:00Z"}))
        # Claiming `a` before reset is blocked.
        rc_c, cl = self.ctl("queue", "claim", "a", "--lane", "l1", "--offline", "--json")
        self.assertEqual((rc_c, cl["error"]), (1, "NOT_BEFORE_ACTIVE"))
        # LANES.jsonl logged QUOTA_HIT.
        lanes = (self.repo / ".ronove/LANES.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(lanes[-1])["status"], "QUOTA_HIT")

    def test_approve_render_and_max_effort_guard(self) -> None:
        self.write_queue(node("p1", status="PROPOSED", effort="max"))
        rc_a, app = self.ctl("queue", "approve", "--id", "p1", "--json")
        self.assertEqual((rc_a, app["approved"]), (0, ["p1"]))
        rc_c, cl = self.ctl("queue", "claim", "p1", "--lane", "l1", "--offline", "--json")
        self.assertEqual((rc_c, cl["error"]), (1, "MAX_EFFORT_JUSTIFICATION_REQUIRED"))
        rc_r, ren = self.ctl("queue", "render", "--json")
        self.assertEqual(rc_r, 0)
        self.assertIn("`p1`", Path(ren["out"]).read_text())

    def test_scope_check_counts_product_lines_checks_consumer_and_works_in_worktree(self) -> None:
        self.write_queue(node("a", status="RUNNING", loc_cap=5, paths=["src/a"], consumer="src/a/main.py:run"))
        wt = self.tmp / "wt-a"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "feat/a", str(wt), "main"], env=GIT_ENV, check=True)
        # Adding a large test file + untouched consumer fails CONSUMER_NOT_TOUCHED, not LOC cap.
        (wt / "tests").mkdir()
        (wt / "tests/test_a.py").write_text("\n".join(f"line_{i} = {i}" for i in range(50)) + "\n", encoding="utf-8")
        (wt / "src/a/helper.py").write_text("h = 1\n", encoding="utf-8")
        rc, res = self.ctl("scope-check", "--json", cwd=wt)
        self.assertEqual((rc, res["product_added"], res["failures"][0]["gate"]), (1, 1, "CONSUMER_NOT_TOUCHED"))

        # Touching consumer under cap passes.
        (wt / "src/a/main.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        rc2, res2 = self.ctl("scope-check", "--json", cwd=wt)
        self.assertEqual((rc2, res2["ok"], res2["product_added"]), (0, True, 2))

        # Exceeding cap fails unless Scope-exception trailer is in commit log.
        (wt / "src/a/main.py").write_text("\n".join(f"v{i} = {i}" for i in range(12)) + "\n", encoding="utf-8")
        rc3, res3 = self.ctl("scope-check", "--json", cwd=wt)
        self.assertEqual((rc3, res3["failures"][0]["gate"]), (1, "LOC_CAP_EXCEEDED"))

        subprocess.run(["git", "-C", str(wt), "add", "."], env=GIT_ENV, check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "feat: big\n\nScope-exception: generated table"], env=GIT_ENV, check=True)
        rc4, res4 = self.ctl("scope-check", "--json", cwd=wt)
        self.assertEqual((rc4, res4["ok"], res4["scope_exception"]), (0, True, "generated table"))


if __name__ == "__main__":
    unittest.main()
