
## Claude Code

- Set explicit `model` and `effort` on every subagent call (`low` to locate/summarize, `medium` for bounded edits/audits, `high` for hard bugs and independent reviews, `max` only for contracts or escalations after two failed attempts).
- Avoid zombie sessions: after 2 compactions or when finishing a milestone past half context, run `ronove handoff --prompt` (or `ronove relay --execute`) and continue in a fresh session.
- If `RTK.md` is installed next to this file and `rtk` is on PATH, read `@RTK.md`.
