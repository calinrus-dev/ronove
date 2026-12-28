# Claude Code Web / Cloud Session Rules

- Read `~/.claude/VOICE.md` before writing titles, commits, PR descriptions, reviews, or docs.
- Keep diffs surgical: no speculative guards, drive-by refactors, redundant comments, or tests mirroring implementation details.
- Never push directly to `main`. Before committing, run `git diff --cached --check` and `python3 ~/.claude/scripts/check_text.py --mode diff`.
- Never add `Co-Authored-By:` trailers, `Generated with ...` footers, or session URLs.
- Before ending a long session, print a concise handoff summarizing branch, SHA, verified checks, unpushed commits, and next steps.
