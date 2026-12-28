#!/usr/bin/env python3
"""End-to-end offline test for the optional generic SSH remote bundle packer and worker."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "skills/ronove-remote/scripts/pack.py"
WORKER = ROOT / "skills/ronove-remote/scripts/worker.py"
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


class RemoteSshTests(unittest.TestCase):
    def test_pack_worker_revert_must_fail_and_secret_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            origin = base / "origin.git"
            work = base / "work"
            inbox = base / "inbox"
            inbox.mkdir()

            subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], env=GIT_ENV, check=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(work)], env=GIT_ENV, check=True)
            (work / "val.txt").write_text("bad\n", encoding="utf-8")
            (work / "check.sh").write_text('#!/bin/sh\ngrep -Fx good val.txt\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "."], env=GIT_ENV, check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], env=GIT_ENV, check=True)
            subprocess.run(["git", "-C", str(work), "push", "-q", "-u", "origin", "main"], env=GIT_ENV, check=True)

            recipe = base / "recipe.json"
            recipe.write_text(json.dumps({
                "repo": str(origin),
                "setup": [],
                "jobs": {"unit": {"cmd": "sh check.sh", "mem": 1, "cpu": 1, "limit": 5}},
            }), encoding="utf-8")

            # Uncommitted fix passes on worker.
            (work / "val.txt").write_text("good\n", encoding="utf-8")
            subprocess.run([sys.executable, str(PACK), "fix", "unit", "--tree", str(work), "--recipe", str(recipe), "--out", str(inbox)], env=GIT_ENV, check=True, stdout=subprocess.DEVNULL)
            # Reverted fix with --must-fail proves the check fails without the fix.
            subprocess.run([sys.executable, str(PACK), "prove", "unit", "--tree", str(work), "--recipe", str(recipe), "--revert", "val.txt", "--must-fail", "--out", str(inbox)], env=GIT_ENV, check=True, stdout=subprocess.DEVNULL)

            subprocess.run([sys.executable, str(WORKER), str(inbox), "--once", "--settle-s", "0"], env=GIT_ENV, check=True, stdout=subprocess.DEVNULL)
            results = (inbox / "worker/results.txt").read_text(encoding="utf-8")
            self.assertIn("DONE fix: 1/1 ok", results)
            self.assertIn("DONE prove: 1/1 ok", results)

            # Secret files are blocked from packing.
            (work / ".env").write_text("SECRET=1\n", encoding="utf-8")
            blocked = subprocess.run([sys.executable, str(PACK), "bad", "unit", "--tree", str(work), "--recipe", str(recipe), "--out", str(inbox)], env=GIT_ENV, capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn(".env", blocked.stderr)


if __name__ == "__main__":
    unittest.main()
