#!/usr/bin/env python3
"""Tests for ronove init, handoff, lease CAS, atomic relay, DECISIONS prefix lock, audit, and merge."""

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
from core import config as rconfig  # noqa: E402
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


def git_init(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], env=GIT_ENV, check=True)
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], env=GIT_ENV, check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], env=GIT_ENV, check=True)
    sha = subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], env=GIT_ENV, text=True).strip()
    subprocess.run(["git", "-C", str(path), "update-ref", "refs/remotes/origin/main", sha], env=GIT_ENV, check=True)
    return sha


class CliAndRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "demo"
        self.head_sha = git_init(self.repo)
        self.host = rhealth.Host(home=self.home, proc=self.tmp / "proc", tmp_dirs=(self.tmp / "tmp",))
        self.replies: dict[str, tuple[int, str, str]] = {}
        self.http_calls: list[tuple[str, dict]] = []
        self.now = NOW

    def run_cmd(self, cmd: list[str], timeout: int) -> tuple[int, str, str]:
        if cmd[0] == "git":
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=GIT_ENV)
            return p.returncode, p.stdout, p.stderr
        joined = " ".join(cmd)
        for prefix, reply in self.replies.items():
            if joined.startswith(prefix):
                return reply
        raise AssertionError(f"unexpected command: {cmd}")

    def invoke(self, *argv: str, env: dict[str, str] | None = None, http_post=None) -> tuple[int, object]:
        base = rcli.default_deps()
        deps = rcli.Deps(
            self.run_cmd, lambda: self.now, base.read_text, base.write_text, base.unlink,
            http_post=http_post, sleep=lambda _: None, env=env or {}, host=self.host,
        )
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(Path, "cwd", return_value=self.repo):
            rc = rcli.run_cli(list(argv), deps=deps)
        out = buf.getvalue()
        return rc, json.loads(out) if "--json" in argv else out

    def test_init_scaffolds_and_preserves_existing_files(self) -> None:
        rc, res = self.invoke("init", "--gh-repo", "acme/demo", "--json")
        self.assertEqual(rc, 0)
        self.assertTrue(res["ok"])
        self.assertIn("TOWER.json", res["created"])
        self.assertIn("DECISIONS.md", res["created"])
        self.assertTrue(res["git_exclude_updated"])
        self.assertIn(".ronove/", (self.repo / ".git/info/exclude").read_text())

        # Re-running init preserves existing files.
        (self.repo / ".ronove/DECISIONS.md").write_text("# Custom\n- keep me\n", encoding="utf-8")
        rc2, res2 = self.invoke("init", "--json")
        self.assertEqual((rc2, res2["created"]), (0, []))
        self.assertIn("keep me", (self.repo / ".ronove/DECISIONS.md").read_text())

    def test_handoff_works_without_tower_and_redacts_secrets(self) -> None:
        (self.repo / "notes.txt").write_text("dirty\n", encoding="utf-8")
        rc, res = self.invoke(
            "handoff", "--offline", "--prompt",
            "--goal", "ship token ghp_1234567890abcdef1234567890 and sk-abcdef1234567890abcdef1234",
            "--json",
        )
        self.assertEqual(rc, 0)
        self.assertNotIn("ghp_1234567890", res["prompt"])
        self.assertNotIn("sk-abcdef", res["prompt"])
        self.assertIn("[REDACTED]", res["prompt"])
        self.assertIn("notes.txt", res["prompt"])
        self.assertIn(self.head_sha[:8], res["prompt"])

    def test_decisions_prefix_lock_and_no_truncation_in_state(self) -> None:
        self.invoke("init", "--gh-repo", "acme/demo")
        dec = self.repo / ".ronove/DECISIONS.md"
        lines = ["# Decisions", ""] + [f"- 2026-06-01 | Decision {i}: keep invariant {i}" for i in range(1, 61)]
        dec.write_text("\n".join(lines) + "\n", encoding="utf-8")

        rc, res = self.invoke("claim-lease", "--bootstrap", "--owner-id", "tower-1", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(res["lease"]["decisions_prefix_lines"], 62)

        # STATE.md must preserve all 60 decisions without truncation.
        rc_st, _ = self.invoke("state", "--offline", "--json")
        self.assertEqual(rc_st, 0)
        state_md = (self.repo / ".ronove/STATE.md").read_text()
        self.assertIn("Decision 1:", state_md)
        self.assertIn("Decision 60:", state_md)

        # Appending a new decision succeeds.
        dec.write_text(dec.read_text() + "- 2026-06-02 | Decision 61: appended\n", encoding="utf-8")
        rc_ok, _ = self.invoke("claim-lease", "--owner-id", "tower-1", "--json")
        self.assertEqual(rc_ok, 0)

        # Editing an earlier line is blocked with DECISIONS_PREFIX_MISMATCH.
        dec.write_text(dec.read_text().replace("Decision 1:", "Tampered 1:"), encoding="utf-8")
        rc_bad, bad = self.invoke("claim-lease", "--owner-id", "tower-1", "--json")
        self.assertEqual((rc_bad, bad["error"]), (1, "DECISIONS_PREFIX_MISMATCH"))

    def test_mirror_keeps_prior_copy_when_history_shrinks(self) -> None:
        self.invoke("init", "--gh-repo", "acme/demo")
        dec = self.repo / ".ronove/DECISIONS.md"
        dec.write_text("# Decisions\n- line 1\n- line 2\n", encoding="utf-8")
        self.invoke("state", "--offline")
        # Simulate wipe + shorter recreation.
        dec.write_text("# Decisions\n- wiped\n", encoding="utf-8")
        rc, res = self.invoke("state", "--offline", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(len(res["mirror"]["kept"]), 1)
        mirror_dir = Path(res["mirror"]["dir"])
        self.assertIn("line 2", (mirror_dir / res["mirror"]["kept"][0]).read_text())

    def test_manual_relay_and_token_takeover(self) -> None:
        self.invoke("init", "--gh-repo", "acme/demo")
        self.invoke("claim-lease", "--bootstrap", "--owner-id", "gen1")

        rc, res = self.invoke("relay", "--backend", "manual", "--offline", "--execute", "--owner-id", "gen1", "--json")
        self.assertEqual((rc, res["verdict"], res["generation"]), (0, "RELAY_READY_MANUAL", 2))
        tok = res["relay_token"]
        self.assertIn(f"--relay-token {tok}", res["prompt"])

        # Wrong token rejected.
        rc_bad, bad = self.invoke("claim-lease", "--owner-id", "gen2", "--relay-token", "wrong", "--json")
        self.assertEqual((rc_bad, bad["error"]), (1, "INVALID_RELAY_TOKEN"))

        # Matching token completes takeover to Gen 2.
        rc_ok, ok = self.invoke("claim-lease", "--owner-id", "gen2", "--relay-token", tok, "--json")
        self.assertEqual((rc_ok, ok["action"], ok["lease"]["generation"]), (0, "TAKEOVER", 2))

    def test_antigravity_relay_aborts_without_valid_ack_and_confirms_with_ack(self) -> None:
        self.invoke("init", "--gh-repo", "acme/demo")
        self.invoke("claim-lease", "--bootstrap", "--owner-id", "conv-1")
        env = {"ANTIGRAVITY_LS_ADDRESS": "http://127.0.0.1:9", "ANTIGRAVITY_CSRF_TOKEN": "tok", "ANTIGRAVITY_CONVERSATION_ID": "conv-1"}

        # Case 1: child claims lease, but NEVER writes RELAY_ACK.json -> rollback must ABORT, never confirm!
        def fake_http_no_ack(url: str, body: dict, headers: dict, timeout: int) -> dict:
            self.http_calls.append((url, body))
            if url.endswith("/GetConversation"):
                return {"conversation": {"annotations": {"title": "Demo - Gen 1"}, "metadata": {"projectId": "p1"}}}
            if url.endswith("/CreateConversation"):
                # Simulate child claiming lease without writing RELAY_ACK.json.
                lease_path = self.repo / ".ronove/TOWER_LEASE.json"
                cur = json.loads(lease_path.read_text())
                cur.update(owner_id="conv-2", generation=2, status="ACTIVE", relay_token="")
                lease_path.write_text(json.dumps(cur), encoding="utf-8")
                return {"conversationId": "conv-2"}
            return {}

        rc, res = self.invoke(
            "relay", "--backend", "antigravity", "--offline", "--execute", "--timeout-s", "0",
            env=env, http_post=fake_http_no_ack,
        )
        self.assertEqual(rc, 1)
        self.assertIn("RELAY_ABORTED", res)
        lease = json.loads((self.repo / ".ronove/TOWER_LEASE.json").read_text())
        self.assertEqual((lease["owner_id"], lease["status"], lease["consecutive_aborts"]), ("conv-1", "ACTIVE", 1))

        # Case 2: child claims lease AND writes valid RELAY_ACK.json with exact relay_token -> RELAY_CONFIRMED!
        def fake_http_valid_ack(url: str, body: dict, headers: dict, timeout: int) -> dict:
            if url.endswith("/GetConversation"):
                return {"conversation": {"annotations": {"title": "Demo - Gen 1"}, "metadata": {"projectId": "p1"}}}
            if url.endswith("/CreateConversation"):
                lease_path = self.repo / ".ronove/TOWER_LEASE.json"
                cur = json.loads(lease_path.read_text())
                tok = cur["relay_token"]
                cur.update(owner_id="conv-3", generation=2, status="ACTIVE", relay_token="")
                lease_path.write_text(json.dumps(cur), encoding="utf-8")
                (self.repo / ".ronove/RELAY_ACK.json").write_text(
                    json.dumps({"owner_id": "conv-3", "generation": 2, "relay_token": tok, "main_sha": self.head_sha[:8], "audit_rc": 0}),
                    encoding="utf-8",
                )
                return {"conversationId": "conv-3"}
            return {}

        rc2, res2 = self.invoke(
            "relay", "--backend", "antigravity", "--offline", "--execute", "--force", "--timeout-s", "0", "--json",
            env=env, http_post=fake_http_valid_ack,
        )
        self.assertEqual((rc2, res2["verdict"], res2["new_id"]), (0, "RELAY_CONFIRMED", "conv-3"))

    def test_merge_gates_audit_milestone_and_freeze_main(self) -> None:
        self.invoke("init", "--gh-repo", "acme/demo")
        self.invoke("claim-lease", "--bootstrap", "--owner-id", "t1")
        pr_json = json.dumps({
            "number": 7, "state": "OPEN", "title": "feat: x", "headRefName": "feat/x",
            "headRefOid": "abcdef1234567890", "isDraft": False, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "CI", "conclusion": "SUCCESS"}],
        })
        self.replies["gh pr view 7"] = (0, pr_json, "")

        # Fails without audit when --require-audit is set.
        rc, res = self.invoke("merge", "7", "--owner-id", "t1", "--require-audit", "--json")
        self.assertEqual(rc, 1)
        self.assertEqual(res["failures"][0]["gate"], "AUDIT_MISSING_OR_FAIL")

        # Record exact-SHA audit -> dry-run passes.
        self.invoke("record-audit", "--branch", "feat/x", "--sha", "abcdef123456", "--verdict", "PASS", "--p0", "0", "--p1", "0")
        rc2, res2 = self.invoke("merge", "7", "--owner-id", "t1", "--require-audit", "--json")
        self.assertEqual((rc2, res2["verdict"]), (0, "MERGE_READY_DRY_RUN"))

        # Freeze main blocks merge; clear unblocks it.
        self.invoke("freeze-main", "--release", "v1.0.0", "--reason", "tagging")
        rc3, res3 = self.invoke("merge", "7", "--owner-id", "t1", "--require-audit", "--json")
        self.assertEqual((rc3, res3["failures"][0]["gate"]), (1, "MAIN_FROZEN"))
        self.invoke("freeze-main", "--clear")
        rc4, _ = self.invoke("merge", "7", "--owner-id", "t1", "--require-audit", "--json")
        self.assertEqual(rc4, 0)


if __name__ == "__main__":
    unittest.main()
