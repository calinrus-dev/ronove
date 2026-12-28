# Workflow of This Tower (`WORKFLOW.md`)

`ronove state` and `ronove handoff` copy this file into `STATE.md` so the next session reads it on arrival. Keep it concise; general orchestration rules live in `skills/ronove-orchestrate/PLAYBOOK.md`.

## Rules

1. The tower orchestrates: queue, git, CI, merges, and relays. Workers launched with `lane-run --node ID` write the code.
2. Only queued work runs. Each node declares disjoint `paths`, a `loc_cap`, a `consumer` inside `paths`, and an `exit_oracle` that fails on the base branch.
3. Run at most `max_local_lanes` concurrent lanes on disjoint paths. Heavy builds and full native test suites always go through `heavy-run`.
4. Changes touching an ABI, persisted format, or more than 3 modules start with a written contract before coding.
5. Who writes does not review. High-risk changes (ABI, concurrency, persistence, security, CI gates) get an adversarial review in a separate session, recorded with `ronove record-audit`.
6. Run `ronove scope-check` before opening a PR. Merge green PRs promptly and track known limits as issues before merge.
7. Run a recurring watchdog (`*/8 * * * *`) calling `ronove doctor` and execute the action printed for each alert.
8. `RELAY_DRAIN`: open no new lane. `RELAY_REQUIRED`: run `ronove relay --execute` (or `ronove handoff --prompt`).

## Project Priorities

- Track active milestones, ordering constraints, and repo-specific test commands here.

## Local Notes

- Worktrees, local devices, and files that must never be committed.
