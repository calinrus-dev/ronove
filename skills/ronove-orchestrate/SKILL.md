---
name: ronove-orchestrate
description: Orchestrate multi-agent work on a repository using Ronove Control Towers, DAG queues, serialized heavy builds (`heavy-run`), quota-aware workers (`lane-run`), health diagnostics (`ronove doctor`), safe cleanup (`ronove gc`), and lossless session relays (`ronove handoff` / `ronove relay`).
---

# Ronove Orchestration (`ronove-orchestrate`)

Use this skill when running multi-step work across worktrees or subagents, preventing memory/disk overload on a local workstation, diagnosing stalled lanes, or handing off/relaying a long conversation into a fresh chat without losing state.

## Core Commands

| Command | Purpose |
| --- | --- |
| `ronove init` | Scaffold `.ronove/{TOWER.json,WORKFLOW.md,DECISIONS.md,QUEUE.json,SQUAD_BOARD.md}` in a git repo |
| `ronove doctor` | Read real session, quota, memory/PSI, disk, flock, PR, and queue health (`--list` shows all 12 alerts) |
| `ronove gc` | Safe cleanup plan (dry-run by default; `--execute` applies; never deletes sources, `target/`, or active mounts) |
| `ronove handoff --prompt` | Summarize ground-truth git/PR/queue/decision state into a pasteable next-chat prompt (works in any repo) |
| `ronove relay --execute` | Atomic generation relay with CAS lease, single-use token, `RELAY_ACK.json`, and rollback (`--backend manual|antigravity`) |
| `ronove heavy <cmd>` (`heavy-run`) | Serialize heavy native builds/test suites under one kernel flock + `MemAvailable` guard |
| `ronove lane --node ID <profile>` (`lane-run`) | Run a `claude`/`codex`/`exec` worker, log stream to disk, renew lease, return exit `75` on `QUOTA_HIT` without spending an attempt |
| `ronove scope-check` | Verify added product LOC against `loc_cap` and confirm the declared `consumer` changed |
| `ronove queue ...` | Manage `QUEUE.json` DAG (`validate`, `next`, `claim`, `renew`, `done`, `fail`, `supersede`, `approve`, `render`) |
| `ronove merge PR --execute` | Strict merge gate (lease, 100% green CI, `MERGEABLE`, optional exact-SHA audit & milestone check; never `--admin`) |

## Model & Effort Discipline

- **The tower orchestrates; workers code.** Keep the coordinating chat light on context (queue, git, CI, merges, relays) and dispatch bounded code/review work via `lane-run`.
- **Match effort to risk:**
  - `low`: locate files, summarize diffs, mechanical migrations.
  - `medium`: bounded implementation with a clear spec and test.
  - `high`: hard bugs, concurrency/ABI/persistence changes, independent adversarial reviews.
  - `max`: architecture contracts (no code) and bugs that survived a `high` attempt with evidence.
- **Who writes does not review.** Record independent review verdicts with `ronove record-audit --branch ... --sha ... --verdict PASS --p0 0 --p1 0`.

## Further Reading

- Full local Control Tower operating manual: [PLAYBOOK.md](PLAYBOOK.md)
- Conversation summary, manual handoff, and atomic relay guide: [references/handoff-guide.md](references/handoff-guide.md)
