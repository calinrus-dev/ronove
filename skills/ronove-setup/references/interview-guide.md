# Ronove Setup Interview Guide

Reference material for `ronove-setup`. Keep each turn crisp: ask only what was not already detected or answered.

## 1. Environment Probe Command (Linux / macOS)

```bash
uname -srm
nproc 2>/dev/null || sysctl -n hw.ncpu
awk '/MemTotal|MemAvailable/ {printf "%s %d MiB\n", $1, $2/1024}' /proc/meminfo 2>/dev/null || true
for cmd in git gh python3 claude codex rtk gitleaks ssh; do
  command -v "$cmd" >/dev/null 2>&1 && echo "found:$cmd" || echo "missing:$cmd"
done
for dir in ~/.claude ~/.codex ~/.gemini; do
  [ -d "$dir" ] && echo "client_dir:$dir"
done
```

## 2. Adaptive Questions by Round

### Round 1 (Voice & Tone)
Ask in the user's language:
- "How should agents talk to you in chat? (language, direct vs detailed, pushback style when you are wrong)"
- "What style do you want for commits, PRs, code comments, and docs? (language, strict plain ASCII / anti-AI-slop, AI disclosure on PRs: none / exact model one-liner / repo policy)"
- "Optional: paste 1 short PR, commit, or paragraph you wrote so I match your real tone."

Good `VOICE.md` entries are observable rules, not vague adjectives:
- Bad: "Be professional, clear, and concise."
- Good: "Lead with the mechanism or failure. Plain ASCII only. No bold-lead-in bullet stacks or wrap-up sentences. Report exact commands, hardware, and untested paths."

### Round 2 (Hardware & Clients)
Confirm detected hardware and clients:
- "I detected `<RAM>` GiB RAM on `<OS>` and `<CLIENTS>`. Should heavy builds run one at a time via `heavy-run` (recommended on <= 24 GiB RAM) with a `<MIN_MIB>` MiB floor?"
- "Do you also have a remote Linux SSH server for offloading long builds or test suites?"

### Round 3 (Model & Effort Matrix)
Adapt to the user's actual clients:

| User setup | Suggested default routing |
| --- | --- |
| Claude Code + Codex + Antigravity | Orchestrator/Tower in Antigravity or main chat; Claude `high`/`max` for hard code, contracts, reviews; Codex `medium`/`high` for bounded tasks; `low` for search/summaries |
| Claude Code only | Main chat orchestrates; Haiku/Sonnet `low` to search & summarize, Sonnet/Opus `medium` for bounded work, Opus `high` for hard bugs & independent reviews, `max` only for contracts or after 2 failed attempts |
| Codex only | Main chat at `medium`/`high`; `low` subagents to locate/summarize, `high` for implementation & review, `xhigh` for architecture or stuck bugs |
| Single-client / budget-conscious | Stay solo for small fixes; delegate only disjoint tasks; downshift to `low`/`medium` when weekly quota runs ahead of elapsed week |

Always ask:
- "After how many compactions should the agent stop starting new work and generate a fresh-chat handoff/relay? (Recommended: 2 compactions or >= 90% context on the way to the 2nd)"
- "After 2 failed attempts at the same bug, should the agent stop and escalate to a fresh session one tier up with only evidence and no theories? (Recommended: yes)"

### Round 4 (Autonomy)
- "Which repositories (e.g., `my-user/*`) have standing approval to commit, push, open PRs, merge on green CI, and delete merged branches without asking?"
- "Confirm what ALWAYS requires your explicit OK (default: third-party repos, releases/tags, public messages/posts, spending money, irreversible deletes)."

### Round 5 (Project Structuring)
If the user points to an active repository:
1. Run `ronove init --repo <PATH>`.
2. Ask for their top 1-2 current goals and any non-negotiable invariants -> record those in `DECISIONS.md` (append-only).
3. Help split the goal into 3-5 small `QUEUE.json` nodes:
   - Each node fits under `default_loc_cap` (default 600 product lines).
   - Sibling nodes touch disjoint `paths` so two lanes never collide.
   - Each node names a real `consumer` inside `paths` and a concrete `exit_oracle` that fails on base before coding.

## 3. Reconfiguration Mode

When `config/profile.json` already exists, present a 4-line summary of the active profile and offer targeted updates:
1. Update voice / writing rules (`VOICE.md`)
2. Update hardware / build limits (`heavy-run`, `max_local_lanes`)
3. Update model & effort routing (`guidance.md`, `config/profile.json`)
4. Update autonomy boundaries
5. Initialize or reorganize a project queue (`ronove init`, `QUEUE.json`)
