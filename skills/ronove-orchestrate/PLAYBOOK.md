# Ronove Control Tower Playbook (`PLAYBOOK.md`)

How one coordinating chat (the Control Tower) runs a queue of parallel agent lanes on a repository for hours or overnight without blowing memory, losing decisions, or drifting off product goals.

All rules are mechanically enforced by `ronove`, `lane-run`, and `heavy-run`. Run `ronove doctor --list` for the authoritative list of alert codes and actions.

## 1. Tower vs Workers

| Role | Owns | Never does |
| --- | --- | --- |
| **Control Tower** (main chat) | `QUEUE.json`, worktrees, CI monitoring, rebases, merges, relays, watchdogs | Writing large product diffs directly, dumping giant logs into context |
| **Implementation Worker** (`lane-run --node ID`) | Bounded code + tests in an isolated linked worktree (`wt-run create`) | Reviewing its own PR or mutating `main` directly |
| **Review Worker** (separate session) | Independent adversarial review against `origin/main` + real tests -> `ronove record-audit` | Rubber-stamping without checking call sites and test coverage |

## 2. Initialize a Repository

```bash
cd /path/to/repo
ronove init
ronove claim-lease --bootstrap --owner-id my-tower-session
ronove doctor
```

`ronove` discovers `.ronove/TOWER.json` (or `build/control-tower/TOWER.json` or `.tower.json`) from the main checkout or any linked worktree. Write commands refuse to guess a repository (`TOWER_CONFIG_MISSING`).

| Key in `TOWER.json` | Default | Used by |
| --- | --- | --- |
| `repo_name` | Directory name | Titles, durable mirror folder |
| `gh_repo` | GitHub `origin` remote | All `gh` calls |
| `profile` | `local` | Default operational profile (`local` or `remote`) |
| `lock_path` | `~/.cache/ronove/heavy-build.lock` | `doctor` and `heavy-run` (`HEAVY_BUILD_LOCK`) |
| `mirror_dir` | `~/.local/share/ronove/mirrors/<name>` | Durable backup outside `build/` and `.git/` |
| `max_local_lanes` | `2` | `queue next`, `queue claim` |
| `default_loc_cap` | `600` | `scope-check` when a node omits `loc_cap` |
| `context_window` | `512000` | Context % alerts (Codex reads its own model window) |
| `product_ignore_prefixes` | `.github/`, `.ronove/`, `build/`, `dist/` | Product LOC and `TOOLING_DRIFT` |

## 3. Lifecycle of One Lane

```bash
ronove queue next
ronove queue claim ID --lane wt-feature --ttl 60
WT="$(wt-run create feat/my-change origin/main)"
(cd "$WT" && lane-run --node ID claude --model opus --effort medium < PROMPT.md)
(cd "$WT" && ronove scope-check)
lane-run --log .ronove/lanes/review.log claude --model opus --effort high < REVIEW_PROMPT.md
ronove record-audit --branch feat/my-change --sha HEAD_SHA --verdict PASS --p0 0 --p1 0
ronove merge PR_NUM --require-audit --execute
ronove queue done ID --pr PR_NUM
wt-run remove "$WT"
```

1. **Disjoint paths**: `queue next` and `queue claim` prevent two `RUNNING` nodes (or an open PR) from touching overlapping path prefixes.
2. **Quota protection**: if a worker hits a typed client rate/usage limit, `lane-run` exits `75` (`QUOTA_HIT`) and calls `ronove queue fail ID --quota --not-before <RESET_ISO>`, returning the node to `READY` without burning an attempt.
3. **Scope check**: `ronove scope-check` enforces product LOC (`tests/`, `docs/`, `*.md`, and lockfiles excluded) and verifies the declared `consumer` file changed. Justified exceptions use a commit line `Scope-exception: REASON`.
4. **History preservation**: `queue done`, `queue fail`, `state`, `claim-lease`, and `relay` sync the tower state to `mirror_dir`. If a file shrinks after an accidental wipe, the prior copy is preserved alongside as `NAME.TIMESTAMP.kept`.

## 4. Heavy Builds & Memory Safety

Wrap every heavy compilation or full test suite in `heavy-run COMMAND`:
- Takes an exclusive kernel `flock` on `~/.cache/ronove/heavy-build.lock`.
- Checks `MemAvailable` after acquiring the lock (default minimum `2048 MiB`, override with `--min-mib` or `HEAVY_RUN_MIN_MIB`; exits `69` if low).
- Supports nested calls safely (`HEAVY_RUN_HELD`).
- If a child daemon holds the lock after the parent build exits, `ronove doctor` flags `LOCK_STALE` with the exact holder PID.

## 5. Unattended Runs & Watchdogs

Never rely on one-shot timers or shell `sleep` loops. Schedule a recurring watchdog (`*/8 * * * *`) whose prompt is:

```text
Run `ronove doctor`. Execute the action printed for each alert in order. If there are no alerts, reply in one line.
```

Alerts prevent every common overnight failure: `PR_GREEN_IDLE`, `IDLE_WITH_READY_WORK`, `STUCK_LANE`, `TOOLING_DRIFT`, `QUOTA_HIT`, `MEM_PRESSURE`, `DISK_PRESSURE`, `LOCK_STALE`, `RELAY_DRAIN`, and `RELAY_REQUIRED`.

## 6. Relays & Append-Only Decisions

- `DECISIONS.md` is strictly append-only. Its line count and SHA-256 prefix are sealed in `TOWER_LEASE.json`. Editing or deleting prior lines halts `claim-lease` and `relay` with `DECISIONS_PREFIX_MISMATCH`.
- `RELAY_DRAIN` (`>= 85%` context approaching the 2nd compaction): open no new lanes; relay once running lanes finish.
- `RELAY_REQUIRED` (`>= 90%` context approaching the 2nd compaction, or at compaction 2): run `ronove relay --execute` (use `--backend manual` for Claude Code/Codex copy-paste relays, or `--backend antigravity --archive-on-confirm` for automatic chat spawn with `RELAY_ACK.json` verification and rollback).

## 7. Release Freeze Gate

Before tagging a release:
1. Run an independent release audit and record `ronove record-audit --milestone vX.Y.Z --sha SHA --verdict PASS --p0 0 --p1 0`.
2. Freeze `main` while verifying/tagging: `ronove freeze-main --release vX.Y.Z --reason "Tagging release"`.
3. Resume merges after publishing: `ronove freeze-main --clear`.
