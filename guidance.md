# Ronove Global Agent Guidance

<!--
  Portable defaults installed to ~/.codex/AGENTS.md, ~/.claude/CLAUDE.md, and ~/.gemini/GEMINI.md.
  Run the `ronove-setup` skill ("let's configure this") to tailor this file and VOICE.md to your
  machine, subscriptions, voice, and autonomy boundaries.
-->

- Follow `VOICE.md` next to this file for tone, language, commit/PR writing, and review standards. If `VOICE.md` is still blank and the user asks to configure their setup, follow `skills/ronove-setup/SKILL.md`.
- Reply concisely with the result, observed evidence, and any real untested limits. When you disagree, give the technical reason and a concrete alternative.
- Match response structure to the task: a short paragraph for quick questions; a compact scannable table or grouped summary after multi-step work, audits, or status checks.
- Whenever the user must run a command or manual step, provide copyable fenced code blocks alongside numbered steps.
- Autonomy boundaries: configure standing-approval repositories during `ronove-setup`. By default, always ask before modifying third-party repositories, sending external messages, tagging releases, publishing security advisories, spending money, or permanently deleting data without a copy.

## Execution

- Start with narrow `rg` searches and targeted file reads. Never dump raw build logs or full files when a slice suffices.
- Write surgical diffs. Do not add speculative guards or fallbacks for states callers or invariants already prevent, nor comments that restate the code, nor tests that mirror implementation details.
- Verify the real touched code path locally before declaring done. While slow CI runs, move to the next independent local task instead of polling in sleep loops.
- Leave no leftovers: clean temporary files, keep at most two active worktrees per repository, and delete merged branches promptly.
- Run at most one heavy native build or full test suite at a time on memory-constrained machines by wrapping it with `heavy-run COMMAND` (kernel flock + free-RAM guard).
- For queued multi-agent workflows, run `ronove doctor` (one action per alert) and `ronove gc` (dry-run by default).
- Before committing, check `git diff --cached --check`, `ronove check-text --mode diff`, and `gitleaks protect --staged` if installed.

## Orchestration, Model Tiers & Relays

- Solo vs delegate: handle questions, small fixes, and sequential edits directly. Delegate only independent tasks touching disjoint paths with their own checks.
- Model and effort tiers: set both model and effort explicitly on every worker or subagent:
  - `low`: search, locate files, summarize, mechanical edits.
  - `medium`: bounded implementation with a clear spec and routine audits.
  - `high`: hard bugs, concurrency/ABI/security code, and independent adversarial reviews.
  - `max`: architecture contracts (no code) and bugs that survived a `high` attempt with evidence.
- Control Tower separation: the coordinating chat manages the queue, worktrees, CI, merges, and relays; workers started via `lane-run --node ID` write code. Who writes does not review.
- Conversation relays and handoffs: avoid dragging one chat across repeated compactions (default threshold: 2 compactions or >= 90% context approaching the 2nd). When the user asks for a handoff or `ronove doctor` reports `RELAY_REQUIRED`, run `ronove handoff --prompt` (or `ronove relay --execute` for an atomic lease takeover) so the fresh chat starts from verified git, PR, queue, and append-only `DECISIONS.md` state.
- Quota and stuck rule: downshift to cheaper tiers when usage runs ahead of pace; at >= 90% of a limit, finish the current step, generate a handoff, and report the reset time. After two failed attempts at the same bug, stop, record what was tried and observed, and escalate to a fresh session one tier up without carrying over unproven theories.

## Communication

- Read `VOICE.md` (and `CONTEXT.md` if populated) before writing externally. Match the language of the repository or thread.
- Never add `Co-Authored-By:` trailers, `Generated with ...` footers, or session URLs to commits, PRs, issues, or reviews.
- Validate titles, commits, PR descriptions, and reviews with `ronove check-text --mode title|commit|pr|review`.
