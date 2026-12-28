#!/usr/bin/env python3
"""Public-hygiene guard: guarantees zero personal leaks, clean blank VOICE.md, valid JSON & skills."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PERSONAL = re.compile(
    r"\b(?:"
    r"malphas|stolas|phoenix|vassago|cachyos|calin-archivo|seguimiento-entregas|"
    r"ardour|reaper|el conde|morgenstern|etherune|barrientos|kanjizen|"
    r"colab-g4|malphas-g4"
    r")\b",
    re.I,
)


class PublicHygieneTests(unittest.TestCase):
    def test_zero_personal_references_across_repository(self) -> None:
        hits: list[str] = []
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel.startswith(".git/") or "__pycache__" in rel or rel == "tests/test_hygiene_and_public.py":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), 1):
                m = FORBIDDEN_PERSONAL.search(line)
                if m:
                    hits.append(f"{rel}:{idx}: {m.group(0)!r}")
        self.assertEqual(hits, [], f"Personal/repo-specific references leaked:\n" + "\n".join(hits))

    def test_voice_md_starts_intentionally_blank(self) -> None:
        raw = (ROOT / "VOICE.md").read_text(encoding="utf-8")
        # Strip HTML comments and headings; remaining body must be empty so setup owns it.
        stripped = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
        body_lines = [ln.strip() for ln in stripped.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        self.assertEqual(body_lines, [], f"VOICE.md should start blank, found: {body_lines}")

    def test_all_json_files_parse(self) -> None:
        for path in sorted(ROOT.rglob("*.json")):
            if ".git" in path.parts:
                continue
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)

    def test_skills_have_valid_frontmatter(self) -> None:
        expected = {"ronove-setup", "ronove-orchestrate", "ronove-review", "ronove-remote"}
        found = set()
        for skill_md in sorted((ROOT / "skills").glob("*/SKILL.md")):
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), skill_md)
            fm = text.split("---\n", 2)[1]
            m_name = re.search(r"^name:\s*(\S+)\s*$", fm, re.M)
            m_desc = re.search(r"^description:\s*(.+)$", fm, re.M)
            self.assertIsNotNone(m_name, skill_md)
            self.assertIsNotNone(m_desc, skill_md)
            found.add(m_name.group(1))
        self.assertEqual(found, expected)

    def test_bin_entrypoints_are_executable_and_ascii(self) -> None:
        for name in ("ronove", "heavy-run", "lane-run", "wt-run"):
            path = ROOT / "bin" / name
            self.assertTrue(path.is_file(), path)
            self.assertTrue(os.access(path, os.X_OK), f"{path} must be executable")
            text = path.read_text(encoding="utf-8")
            non_ascii = [i + 1 for i, ln in enumerate(text.splitlines()) if any(ord(c) > 127 for c in ln)]
            self.assertEqual(non_ascii, [], f"Non-ASCII in {path}: {non_ascii}")


if __name__ == "__main__":
    unittest.main()
