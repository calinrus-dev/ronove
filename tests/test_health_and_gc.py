#!/usr/bin/env python3
"""Tests for ronove doctor, gc, heavy-run, lane-run, and wt-run (100% offline)."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
sys.path.insert(0, str(ROOT))

from core import cli as rcli  # noqa: E402
from core import health as rhealth  # noqa: E402
from core import relay as rrelay  # noqa: E402

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
OWNER = "conv-tower"
GIB = 1 << 30
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def ago(**kw: float) -> str:
    return rrelay.format_utc(NOW - timedelta(**kw))


def later(**kw: float) -> str:
    return rrelay.format_utc(NOW + timedelta(**kw))


def write(path: Path, content, age: timedelta | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    if age is not None:
        stamp = (NOW - age).timestamp()
        os.utime(path, (stamp, stamp))
    return path


def jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)


def task(nid: str, **kw) -> dict:
    return {
        "id": nid, "kind": "task", "epic": "core", "priority": 10, "effort": "medium", "hardware": "local",
        "loc_cap": 600, "depends_on": [], "paths": [f"src/{nid}"], "capability": f"cap.{nid}",
        "consumer": f"src/{nid}/main.py", "oracle_fails_on_base": True, "status": "READY",
        "attempts": 0, "max_attempts": 2, "updated_at": ago(hours=4), **kw,
    }


class HealthAndScriptsTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name).resolve()
        self.home, self.proc = self.tmp / "home", self.tmp / "proc"
        self.repo = self.tmp / "app"
        self.control = self.repo / ".ronove"
        self.control.mkdir(parents=True)
        self.free = {"/": 60, "tmp": 90}
        self.prs: list[dict] = []
        self.ps = ""
        self.host = rhealth.Host(home=self.home, proc=self.proc, tmp_dirs=(self.tmp / "tmp",), disk_usage=self.disk_usage)
        write(self.proc / "meminfo", "MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\n")
        write(self.proc / "pressure/memory", "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        write(self.control / "TOWER.json", {"repo_name": "app", "gh_repo": "acme/app", "mirror_dir": str(self.tmp / "mirror")})
        write(self.control / "TOWER_LEASE.json", {"owner_id": OWNER, "generation": 1, "status": "ACTIVE"})

    def disk_usage(self, path: Path) -> tuple[int, int, int]:
        name = "tmp" if path == self.tmp / "tmp" else "/"
        total = (8 if name == "tmp" else 500) * GIB
        return total, 0, total * self.free[name] // 100

    def run_cmd(self, cmd: list[str], timeout: int) -> tuple[int, str, str]:
        if cmd[0] in ("git", "du"):
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=GIT_ENV)
            return p.returncode, p.stdout, p.stderr
        if cmd[0] == "ps":
            return 0, self.ps, ""
        if cmd[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(self.prs), ""
        raise AssertionError(f"unexpected command: {cmd}")

    def ctl(self, *argv: str, repo: bool = True, **env: str) -> tuple[int, object]:
        base = rcli.default_deps()
        deps = rcli.Deps(self.run_cmd, lambda: NOW, base.read_text, base.write_text, env={"ANTIGRAVITY_CONVERSATION_ID": OWNER, **env}, host=self.host)
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(Path, "cwd", return_value=self.tmp):
            rc = rcli.run_cli([*argv, *(["--repo", str(self.repo)] if repo else [])], deps=deps)
        out = buf.getvalue()
        return rc, json.loads(out) if "--json" in argv else out

    def alerts(self, *argv: str) -> dict[str, list[str]]:
        rc, data = self.ctl("doctor", "--json", *argv)
        self.assertEqual(rc, 0)
        out: dict[str, list[str]] = {}
        for a in data["alerts"]:
            out.setdefault(a["code"], []).append(a["detail"])
        return out

    def test_doctor_list_covers_every_alert_code(self) -> None:
        rc, text = self.ctl("doctor", "--list", repo=False)
        self.assertEqual((rc, len(text.splitlines())), (0, len(rhealth.ALERTS)))

    def test_session_relay_thresholds_and_null_token_resilience(self) -> None:
        tr = self.home / ".gemini/antigravity/brain" / OWNER / ".system_generated/logs/transcript.jsonl"
        write(tr, jsonl([
            {"type": "USER_INPUT", "created_at": ago(hours=2)},
            {"type": "CHECKPOINT"},
            {"type": "PLANNER_RESPONSE", "input_tokens": None},
            {"type": "PLANNER_RESPONSE", "input_tokens": 60_000, "cache_read_tokens": 380_000},
        ]))
        self.assertIn("RELAY_DRAIN", self.alerts("--offline"))
        write(tr, jsonl([{"type": "CHECKPOINT"}, {"type": "CHECKPOINT"}, {"type": "PLANNER_RESPONSE", "input_tokens": 20_000}]))
        self.assertIn("RELAY_REQUIRED", self.alerts("--offline"))

    def test_codex_and_claude_quota_alerts(self) -> None:
        resets = later(hours=2)
        ev = {
            "timestamp": ago(minutes=3), "type": "event_msg",
            "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 100_000}, "model_context_window": 250_000},
                        "rate_limits": {"plan_type": "plus", "primary": {"used_percent": 94.0, "resets_at": datetime.fromisoformat(resets.replace("Z", "+00:00")).timestamp()}}},
        }
        write(self.home / ".codex/sessions/2026/06/01/rollout-abc.jsonl", jsonl([ev]) + '{"truncated')
        self.assertIn("QUOTA_HIT", self.alerts("--offline"))

    def test_mem_pressure_stuck_lane_green_pr_and_tooling_drift(self) -> None:
        write(self.proc / "meminfo", "MemTotal: 16000000 kB\nMemAvailable: 2000000 kB\n")
        write(self.control / "QUEUE.json", {"schema_version": 1, "nodes": [
            task("r1", status="RUNNING", pid=99999, lease_until=later(hours=1), attempts=1),
            task("prod", status="READY", paths=["src/core"]),
            task("t1", status="DONE", paths=["scripts/a.py"]),
            task("t2", status="DONE", paths=["scripts/b.py"]),
            task("t3", status="DONE", paths=["scripts/c.py"]),
        ]})
        write(self.control / "LANES.jsonl", jsonl([{"ts": ago(hours=1), "node": n, "status": "DONE"} for n in ("t1", "t2", "t3")]))
        self.prs = [{
            "number": 5, "headRefName": "feat/x", "mergeStateStatus": "CLEAN", "isDraft": False,
            "statusCheckRollup": [{"name": "CI", "conclusion": "SUCCESS", "completedAt": ago(minutes=20)}],
        }]
        al = self.alerts()
        for code in ("MEM_PRESSURE", "STUCK_LANE", "PR_GREEN_IDLE", "TOOLING_DRIFT"):
            self.assertIn(code, al)

    def test_gc_protects_mounts_locks_and_rotates_backups(self) -> None:
        for i in range(1, 8):
            write(self.home / ".local/share/ronove/backups" / f"2026010{i}-000000-1/a.txt", "x")
        write(self.home / ".local/share/ronove/backups/manual-copy/a.txt", "x")
        old_tmp = write(self.tmp / "tmp/ronove-old.tmp", "hello", timedelta(hours=8))
        mounted = self.tmp / "tmp/ronove-mounted.tmp"
        write(mounted / "doc/x", "keep", timedelta(hours=8))
        write(self.proc / "self/mountinfo", f"1 1 0:1 / {mounted}/doc rw - fuse.portal portal rw\n")

        rc_dry, dry = self.ctl("gc", "--dry-run", "--json")
        self.assertEqual(rc_dry, 0)
        paths = [i["path"] for i in dry["items"]]
        self.assertIn(str(old_tmp), paths)
        self.assertNotIn(str(mounted), paths)
        self.assertTrue(any("mount inside" in k for k in dry["kept"]))

        rc_ex, _ = self.ctl("gc", "--execute", "--json")
        self.assertEqual(rc_ex, 0)
        self.assertFalse(old_tmp.exists())
        self.assertTrue((mounted / "doc/x").exists())
        self.assertTrue((self.home / ".local/share/ronove/backups/manual-copy/a.txt").exists())

    def test_heavy_run_lane_run_and_wt_run_scripts(self) -> None:
        lock = self.tmp / "locks/heavy.lock"
        fake_bin = self.tmp / "fake-bin"
        fake_bin.mkdir()
        env = {
            **os.environ, "HOME": str(self.home), "PATH": f"{fake_bin}:{BIN}:{os.environ['PATH']}",
            "HEAVY_BUILD_LOCK": str(lock), "HEAVY_RUN_MEMINFO": str(self.proc / "meminfo"),
        }
        env.pop("HEAVY_RUN_HELD", None)

        # heavy-run low memory -> exit 69, --force overrides.
        write(self.proc / "meminfo", "MemAvailable: 1024000 kB\n")
        low = subprocess.run([str(BIN / "heavy-run"), "true"], env=env, capture_output=True, text=True)
        self.assertEqual(low.returncode, 69)
        forced = subprocess.run([str(BIN / "heavy-run"), "--force", "echo", "ok"], env=env, capture_output=True, text=True)
        self.assertEqual((forced.returncode, forced.stdout.strip()), (0, "ok"))

        # heavy-run nested re-entrancy works.
        write(self.proc / "meminfo", "MemAvailable: 8000000 kB\n")
        nested = subprocess.run([str(BIN / "heavy-run"), str(BIN / "heavy-run"), "echo", "nested"], env=env, capture_output=True, text=True)
        self.assertEqual((nested.returncode, nested.stdout.strip()), (0, "nested"))

        # lane-run missing binary records rc=127 on claimed node; QUOTA_HIT returns 75 without spending attempt.
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], env=GIT_ENV, check=True)
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], env=GIT_ENV, check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], env=GIT_ENV, check=True)
        write(self.control / "QUEUE.json", {"schema_version": 1, "nodes": [task("n1")]})
        subprocess.run([str(BIN / "ronove"), "queue", "claim", "n1", "--lane", "l1", "--manual", "--offline", "--repo", str(self.repo)], env=env, check=True, stdout=subprocess.DEVNULL)

        miss = subprocess.run([str(BIN / "lane-run"), "--json", "--node", "n1", "--repo", str(self.repo), "exec", "no-such-binary-xyz"], env=env, capture_output=True, text=True)
        self.assertEqual(miss.returncode, 127)
        qdata = json.loads((self.control / "QUEUE.json").read_text())
        self.assertEqual(qdata["nodes"][0]["lane_rc"], 127)

        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            "#!/bin/sh\n"
            'echo \'{"type":"system","session_id":"s1"}\'\n'
            'echo \'{"type":"rate_limit_event","rate_limit_info":{"status":"rejected","resetsAt":4102444800}}\'\n'
            'echo \'{"type":"result","is_error":true,"api_error_status":429}\'\n'
            "exit 1\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o755)
        qh = subprocess.run([str(BIN / "lane-run"), "--json", "--node", "n1", "--repo", str(self.repo), "claude"], env=env, capture_output=True, text=True)
        self.assertEqual(qh.returncode, 75)
        qdata2 = json.loads((self.control / "QUEUE.json").read_text())
        self.assertEqual((qdata2["nodes"][0]["status"], qdata2["nodes"][0]["attempts"]), ("READY", 0))

        # wt-run create, exec, dirty-remove refusal, clean remove.
        wt_path = subprocess.check_output([str(BIN / "wt-run"), "create", "feat/wt-test", "HEAD"], cwd=self.repo, env=GIT_ENV, text=True).strip()
        self.assertTrue(Path(wt_path).is_dir())
        ex = subprocess.check_output([str(BIN / "wt-run"), "exec", wt_path, "--", "pwd"], cwd=self.repo, env=GIT_ENV, text=True).strip()
        self.assertEqual(Path(ex).resolve(), Path(wt_path).resolve())
        (Path(wt_path) / "dirty.txt").write_text("x", encoding="utf-8")
        dirty_rm = subprocess.run([str(BIN / "wt-run"), "remove", wt_path], cwd=self.repo, env=GIT_ENV, capture_output=True)
        self.assertNotEqual(dirty_rm.returncode, 0)
        (Path(wt_path) / "dirty.txt").unlink()
        subprocess.run([str(BIN / "wt-run"), "remove", wt_path], cwd=self.repo, env=GIT_ENV, check=True)
        self.assertFalse(Path(wt_path).exists())


if __name__ == "__main__":
    unittest.main()
