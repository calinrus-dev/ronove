#!/usr/bin/env python3
"""Tests for core/check_text.py and core/pr_context.py."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import check_text as rcheck  # noqa: E402
from core import pr_context as rpr  # noqa: E402


class TextAndPrTests(unittest.TestCase):
    def test_catches_llm_tells_and_forbidden_trailers(self) -> None:
        bad = (
            "## Key Changes\n"
            "- **Fix:** Updated logic \u2014 this ensures that it works.\n"
            "- **Tests:** Added robust tests.\n"
            "Co-Authored-By: Claude <noreply@anthropic.com>\n"
        )
        issues = rcheck.check_text(bad, mode="pr")
        joined = "\n".join(issues)
        self.assertIn("generic LLM heading", joined)
        self.assertIn("non-ASCII", joined)
        self.assertIn("bold-lead-in", joined)
        self.assertIn("forbidden AI trailer", joined)

    def test_clean_pr_and_diff_ignore_code_fences(self) -> None:
        clean = (
            "Clamp allocation size before resizing the buffer.\n\n"
            "```text\n"
            "Co-Authored-By: ignored inside fence\n"
            "```\n\n"
            "AI: Claude Opus 5.6\n"
        )
        self.assertEqual(rcheck.check_text(clean, mode="pr"), [])
        diff = "+const x = 1; // clean comment\n+const s = '\u2014';\n"
        self.assertEqual(rcheck.check_text(diff, mode="diff"), [])

    def test_pr_context_summary_filters_resolved_and_checks_head_oid(self) -> None:
        pr = {
            "url": "https://github.com/acme/demo/pull/3",
            "state": "OPEN",
            "isDraft": False,
            "reviewDecision": None,
            "baseRefName": "main",
            "headRefName": "feat/x",
            "headRefOid": "aaa111",
            "changedFiles": 2,
            "commits": {"nodes": [{"commit": {"oid": "aaa111", "statusCheckRollup": {"state": "SUCCESS"}}}]},
            "reviewThreads": {
                "pageInfo": {"hasNextPage": True, "endCursor": "c2"},
                "nodes": [
                    {"isResolved": True, "isOutdated": False, "path": "a.py", "line": 1, "first": {"nodes": []}, "last": {"nodes": []}},
                    {
                        "isResolved": False, "isOutdated": False, "path": "b.py", "line": 12,
                        "first": {"nodes": [{"url": "u1", "bodyText": "check bounds"}]},
                        "last": {"nodes": [{"url": "u1", "bodyText": "check bounds"}]},
                    },
                ],
            },
        }
        out = rpr.summary(pr)
        self.assertEqual((out["ci"], len(out["pending"]), out["nextCursor"]), ("SUCCESS", 1, "c2"))
        self.assertEqual(out["pending"][0]["comments"], {"u1": "check bounds"})


if __name__ == "__main__":
    unittest.main()
