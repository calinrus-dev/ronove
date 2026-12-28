# Generation Templates for `ronove-setup`

Use these skeletons when generating the user's personalized files. Keep them tight: every extra line in `guidance.md` costs tokens in every conversation.

## 1. Generated `VOICE.md` Shape

```markdown
# Engineering Voice & Writing Rules

Read this before drafting commits, PRs, issues, code reviews, or docs. Follow the target repository's own template and policy first.

## Chat Tone (Private)
- Language: <CHAT_LANGUAGE>
- Style: <DIRECTNESS_AND_LENGTH_RULES>
- Disagreement: <PUSHBACK_RULE>

## Public Technical Writing (Commits, PRs, Reviews, Docs)
- Language: <PUBLIC_LANGUAGE>
- Register: <TECHNICAL_TERMINOLOGY_RULES>
- Formatting: <ASCII_AND_PROSE_RULES>
- Forbidden patterns: <ANTI_SLOP_AND_TRAILER_RULES>
- AI disclosure on PRs: <DISCLOSURE_RULE>

## Code & Review Craft
- Diffs: surgical only; no speculative guards, drive-by cleanups, or comments restating the code.
- Verification: run the narrowest real path, report exact commands, hardware, numbers, and untested limits.
- Reviews: verify that every new guard or error path fails a test when removed.
```

## 2. Generated `guidance.md` Shape (Target <= 65 Lines)

```markdown
# Working With <USER_NAME>

- <CHAT_LANGUAGE_AND_TONE_LINE>
- <MANUAL_COMMANDS_FORMAT_LINE>
- **Standing approval.** <OWN_REPOS_OR_AUTONOMY_RULE>
- **Always ask.** <THIRD_PARTY_RELEASES_MONEY_DELETE_RULE>

## Execution

- Start with narrow `rg` searches and targeted file reads. Never dump raw logs or full builds into chat.
- Write surgical diffs. Read global `VOICE.md` before writing public prose, PRs, commits, or reviews.
- Leave no leftovers: clean temporary files, keep at most 2 worktrees per repo, delete merged branches promptly.
- Run the repo's checks and real touched path before declaring done. While slow CI runs, move to independent local work.
- Serialize heavy native builds through `heavy-run COMMAND` (min free RAM: `<MIN_MIB>` MiB; max `<MAX_HEAVY>` at once).
- For queued multi-agent work, use `ronove doctor` (one action per alert) and `ronove gc` (dry-run first).
- Before committing, check `git diff --cached --check`, `ronove check-text --mode diff`, and `gitleaks` if installed.

## Pace & Orchestration

- Work solo for small fixes and sequential edits. Delegate only disjoint tasks with separate paths and checks (max `<MAX_LANES>` locally).
- Set model and effort on every subagent:
  - `low`: <LOW_TIER_MODEL> (search, locate, summarize, mechanical edits)
  - `medium`: <MEDIUM_TIER_MODEL> (bounded implementation, routine audits)
  - `high`: <HIGH_TIER_MODEL> (hard bugs, ABI/concurrency/security, independent reviews)
  - `max`: <MAX_TIER_MODEL> (architecture contracts, escalations after 2 failed attempts)
- Who writes does not review. Launch workers via `lane-run --node ID` so logs, leases, and `QUOTA_HIT` backoffs are tracked mechanically.
- **Context & Relays.** Avoid zombie chats past `<COMPACTION_LIMIT>` compactions or 90% context. Run `ronove handoff --prompt` (or `ronove relay --execute`) to transfer verified git/PR/queue/decision state to a fresh chat.
- **Quota.** Track pace against weekly/session limits. Downshift when ahead of pace; at >= 90%, finish the current step, write a handoff, and report reset time.
- **Stuck.** After 2 failed attempts on the same issue, stop. Record what was tried and observed evidence, then escalate to a fresh session one tier up without your own theory.

## Communication

- Read `VOICE.md` (and `CONTEXT.md` if present) before writing externally.
- Never add `Co-Authored-By:` trailers, `Generated with ...` footers, or session URLs.
- <PR_AI_DISCLOSURE_LINE>
```
