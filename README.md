# Ronove

Portable multi-agent workstation, conversation relay engine, and interactive AI configurator for **Claude Code**, **Codex**, and **Antigravity**. Zero third-party Python dependencies. **No credentials, sessions, or keys ever synced.**

Named after the 27th spirit of the Ars Goetia, who teaches rhetoric and grants loyal servants: Ronove shapes how your agents speak (`VOICE.md`) and enforces how they work (`ronove`, `lane-run`, `heavy-run`).

## Quick Start (60 Seconds)

Clone Ronove, install it, and let your agent configure it for you:

```bash
git clone https://github.com/calinrus-dev/ronove.git ~/src/ronove
cd ~/src/ronove
bash install.sh
```

On Windows PowerShell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

Then open **Claude Code**, **Codex**, or **Antigravity** (inside this repo or anywhere after installing) and say:

> *"Let's configure Ronove"* (or in your own language: *"Vamos a configurar esto"*).

The `ronove-setup` skill probes your machine (OS, RAM, installed clients), interviews you in 5 short adaptive rounds, and builds:
- Your personal **`VOICE.md`** (starts blank by design: tone, languages, formatting rules, anti-AI-slop discipline, PR disclosure).
- Your **`guidance.md`** (hardware safety limits, `low`/`medium`/`high`/`max` model-effort routing, autonomy boundaries).
- Optional **`CONTEXT.md`** (public links/projects only) and per-project Control Tower scaffolding (`.ronove/TOWER.json`, `WORKFLOW.md`, `DECISIONS.md`, `QUEUE.json`).

Re-run it anytime (*"update my voice"*, *"I upgraded to 32 GB RAM"*, *"add a new project"*) without losing prior choices.

## What Ronove Solves

### Interactive Setup Instead of Someone Else's Dotfiles

`VOICE.md` ships intentionally blank. Connect an agent and say *"let's configure Ronove"*: the agent probes your machine, interviews you in 5 short rounds, learns how you write and what subscriptions and RAM you actually have, generates tight instructions that do not bloat context windows, installs them across clients, and verifies with `ronove doctor`.

### Lossless Conversation Relays & Cross-Chat Handoffs

Long chats decay after repeated compactions. Ronove gives you two ways to move cleanly to a fresh session:

- Universal handoff (`ronove handoff --prompt`): works in any git repo and any client. Reads real branch, SHA, dirty files, open PRs, `QUEUE.json`, recent lanes, and full `DECISIONS.md`, redacts accidental secrets, and prints a pasteable prompt to launch a clean chat.
- Atomic Control Tower relay (`ronove relay --execute`): serializes leadership in `TOWER_LEASE.json` with kernel `flock` CAS, binds a single-use UUID `relay_token`, seals `DECISIONS.md` as append-only via SHA-256 prefix (`DECISIONS_PREFIX_MISMATCH`), verifies `RELAY_ACK.json` against `git merge-base`, and rolls back cleanly on failure (`--backend manual` for Claude Code/Codex, `--backend antigravity` for automatic chat spawn).

### Multi-Agent Orchestration With Mechanical Guards

- Tower vs workers: the coordinating chat owns the DAG queue, git worktrees (`wt-run`), CI, merges, and relays; workers started via `lane-run --node ID` write code. Who writes does not review (`ronove record-audit` + `ronove merge --require-audit`).
- Model and effort tiers: `low` (search/summaries), `medium` (bounded changes), `high` (hard code and independent reviews), `max` (contracts and 2-failure escalations).
- Quota protection (`lane-run`): parses typed Claude/Codex JSON streams, renews queue leases automatically, records missing binaries cleanly (`rc=127`), and exits `75` (`QUOTA_HIT`) on real usage limits, requeuing the node with `--not-before` without wasting an attempt.
- RAM and disk protection (`heavy-run`, `ronove doctor`, `ronove gc`): serializes heavy native builds under one kernel `flock` with a `MemAvailable` floor (`exit 69` if low), diagnoses 12 real host/session/queue alerts with one concrete action each, and runs dry-run-first cleanup that protects active PIDs, FUSE mounts, lock files, Cargo `target/`, and unmirrored git bundles.
- Optional generic SSH offload (`ronove remote`): packs uncommitted working-tree diffs into secret-checked `.tgz` bundles (`ronove remote pack`) for a headless Linux SSH build box (`ronove remote worker`).

## CLI Reference

| Command | What it does |
| --- | --- |
| `ronove init` | Scaffold `.ronove/{TOWER.json,WORKFLOW.md,DECISIONS.md,QUEUE.json,SQUAD_BOARD.md}` in a repo |
| `ronove doctor [--list] [--offline]` | Inspect session compactions/context, Claude/Codex quota, RAM/PSI, disk, locks, PRs, and queue |
| `ronove gc [--dry-run \| --execute]` | Plan or execute safe cleanup of old backups, orphan temps, and mirrored bundles |
| `ronove handoff [--prompt] [--goal TEXT]` | Build a verified, secret-redacted handoff snapshot and pasteable next-chat prompt |
| `ronove relay [--execute] [--backend manual\|antigravity]` | Atomic generation handover with CAS lease, `RELAY_ACK.json`, and `DECISIONS.md` prefix lock |
| `ronove state` | Refresh `STATE.md` and sync the history-preserving durable mirror outside `build/` |
| `ronove queue {validate,next,claim,renew,done,fail,supersede,approve,render}` | Manage the disjoint-path DAG work queue |
| `ronove scope-check` | Enforce product LOC cap and confirm the declared consumer changed |
| `ronove record-audit` / `ronove merge PR` | Record exact-SHA reviews and gate squash merges (never `--admin`) |
| `ronove freeze-main` | Block merges while tagging and verifying a release |
| `ronove heavy <cmd>` / `heavy-run` | Run one heavy build or test suite at a time with `flock` + `MemAvailable` guard |
| `ronove lane --node ID <profile>` / `lane-run` | Wrap `claude`, `codex`, or `exec` workers with disk logs, lease renewal, and `QUOTA_HIT` handling |
| `ronove wt {create,list,remove,exec}` / `wt-run` | Universal git linked-worktree helper |
| `ronove check-text` / `ronove pr-context` | Check prose/diff hygiene and summarize GitHub PR threads in one GraphQL call |
| `ronove remote {pack,worker}` | Optional generic SSH remote bundle packer and inbox worker |

## Architecture

```text
ronove/
├── VOICE.md                       # Blank template filled in by `ronove-setup`
├── CONTEXT.md                     # Optional public profile/projects skeleton
├── guidance.md                    # Portable global rules synced to all clients
├── AGENTS.md / CLAUDE.md          # Repo entry points so any agent triggers setup on turn 1
├── bin/                           # ronove, heavy-run, lane-run, wt-run
├── core/                          # Pure stdlib Python engine (cli, config, health, queue, relay, ...)
├── skills/
│   ├── ronove-setup/              # 5-round interactive conversational configurator
│   ├── ronove-orchestrate/        # Control Tower playbook, model tiers, relays & handoffs
│   ├── ronove-review/             # Adversarial code review, PR hygiene & cross-model briefs
│   └── ronove-remote/             # Optional generic Linux SSH bundle worker
├── templates/tower/               # TOWER.json, WORKFLOW.md, DECISIONS.md, QUEUE.json, SQUAD_BOARD.md
├── config/                        # Profile schema, defaults.env, Claude cloud/settings helpers
├── install.sh / install.ps1       # Repeatable installers with backup rotation (keep last 5)
└── tests/                         # 100% offline unittest suite + public-hygiene leak guard
```

## Verification & Honest Limits

Run the full offline test suite locally:

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```

- Linux-native host metrics: `/proc/meminfo`, `/proc/pressure/memory`, and `/proc/locks` diagnostics in `ronove doctor` and `heavy-run` target Linux. On macOS, `install.sh` and git/queue/relay commands work natively while `/proc` host metrics gracefully report `unknown` and skip `MemAvailable`.
- Windows support: `install.ps1` syncs instructions, `VOICE.md`, skills, and installs a `ronove.cmd` shim; POSIX `flock` (`heavy-run`, `fcntl.flock` leases) targets Linux, macOS, and WSL2.
- Session and quota telemetry: reads Antigravity transcripts, Codex JSONL `token_count` logs, and Claude Code rate-limit JSONL logs. Gemini/Antigravity API quotas are not exposed on disk and are reported honestly as `unknown`.

## License

[MIT](LICENSE).
