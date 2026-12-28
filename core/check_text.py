#!/usr/bin/env python3
"""Check titles, commits, PR bodies, reviews, or diff comments for LLM prose tells."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

FORBIDDEN_TRAILERS = re.compile(
    r"^\s*(?:co-authored-by:|claude-session:|"
    r"signed-off-by:\s*.*(?:claude|anthropic|gemini|openai|chatgpt|codex))|"
    r"generated (?:with|by) \[?(?:claude(?: code)?|gemini|chatgpt|codex|openai|anthropic)\]?|"
    r"https?://claude\.(?:ai/code|com/claude-code)\b",
    re.I,
)
FANCY_UNICODE = re.compile(
    r"[\u2014\u2013\u2018\u2019\u201c\u201d\u2022\u2026\u2190-\u21ff\u2248\u2264\u2265"
    r"\u2705\u2728\u274c\U0001F300-\U0001FAFF]"
)
BOLD_BULLET = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\*\*[^*]+\*\*[.:]?")
INVENTED_HEADING = re.compile(
    r"^\s*#{1,4}\s+(?:key changes|summary of changes|benefits|conclusion)\s*$",
    re.I,
)
VAGUE_AI = re.compile(
    r"^\s*(?:(?:ai(?:\s+disclosure)?|assisted-by)\s*:\s*)?"
    r"(?:gemini|claude|gpt|chatgpt|openai|anthropic|llm|ai)\s*\.?\s*$",
    re.I,
)
AI_BOILERPLATE = re.compile(
    r"\b(?:"
    r"written by an ai(?: agent)?|"
    r"reviewed every line manually|"
    r"used for benchmarks and reviewed"
    r")\b",
    re.I,
)
CANNED_PHRASES = re.compile(
    r"\b(?:"
    r"happy to iterate|hopefully this helps|hope this helps|"
    r"feel free to let me know|let me know if you'd like|i'd be happy to|"
    r"thanks? (?:you )?for the (?:great|thorough|awesome|detailed|thoughtful) review|"
    r"great (?:catch|refactor|work)!|"
    r"in summary,|overall, this|this ensures that|not only .{1,40} but also|"
    r"it(?:'s| is) worth noting|worth noting that|let's break down|delve into|"
    r"battle-tested|production-grade|enterprise-grade|world-class|"
    r"zero-compromise|probe-certified|evidence-certified"
    r")\b",
    re.I,
)
TITLE_BUZZWORDS = re.compile(r"\b(?:comprehensive|seamless|streamline|robust)\b", re.I)
DIFF_COMMENT_PREFIX = re.compile(r"^\+\s*(?://|#|/\*|\*|<!--|--)")


def check_text(text: str, *, mode: str = "pr") -> list[str]:
    issues: list[str] = []
    in_fence = False
    bold_bullets: list[int] = []

    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        line = raw
        if mode == "diff":
            if not raw.startswith("+") or raw.startswith("+++"):
                continue
            if not DIFF_COMMENT_PREFIX.match(raw):
                continue
            line = raw[1:]

        if FORBIDDEN_TRAILERS.search(line):
            issues.append(f"L{lineno}: forbidden AI trailer, footer, or session URL")

        m_uni = FANCY_UNICODE.search(line)
        if m_uni:
            ch = m_uni.group(0)
            issues.append(f"L{lineno}: non-ASCII punctuation or emoji U+{ord(ch):04X}")

        if mode in ("pr", "review", "commit") and BOLD_BULLET.match(line):
            bold_bullets.append(lineno)

        if mode in ("pr", "review") and INVENTED_HEADING.match(line):
            issues.append(f"L{lineno}: generic LLM heading {stripped!r}")

        m_canned = CANNED_PHRASES.search(line)
        if m_canned:
            issues.append(f"L{lineno}: LLM filler or buzzword {m_canned.group(0)!r}")

        if mode in ("pr", "commit") and VAGUE_AI.match(line):
            issues.append(f"L{lineno}: vague AI disclosure (name the exact model)")

        if mode == "pr" and AI_BOILERPLATE.search(line):
            issues.append(f"L{lineno}: boilerplate AI disclosure (keep one line with exact model)")

        if (mode == "title" or (mode == "commit" and lineno == 1)) and stripped:
            if stripped.endswith("."):
                issues.append(f"L{lineno}: trailing period in title/subject")
            m_buzz = TITLE_BUZZWORDS.search(stripped)
            if m_buzz:
                issues.append(f"L{lineno}: vague title buzzword {m_buzz.group(0)!r}")

    if len(bold_bullets) >= 2:
        lines = ", ".join(f"L{n}" for n in bold_bullets)
        issues.append(f"{lines}: bold-lead-in bullet stack (use plain prose or unbolded bullets)")

    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", help="File to inspect (reads stdin if omitted)")
    parser.add_argument(
        "--mode",
        choices=("pr", "commit", "review", "diff", "title"),
        default="pr",
    )
    args = parser.parse_args(argv)

    text = Path(args.path).read_text(encoding="utf-8") if args.path else sys.stdin.read()
    issues = check_text(text, mode=args.mode)
    for issue in issues:
        print(issue, file=sys.stderr)
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
