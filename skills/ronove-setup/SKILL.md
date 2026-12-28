---
name: ronove-setup
description: Interactive conversational configurator for Ronove. Trigger whenever the user says "let's configure this", "set up ronove", "vamos a configurar esto", "personalize my agents", "configure my voice", "set up VOICE.md", or wants to structure their AI workstation, model tiers, autonomy rules, and project workflow.
---

# Ronove Interactive Setup (`ronove-setup`)

Turn a blank Ronove checkout into a workstation tailored to one real person: their voice, tone, languages, hardware limits, AI subscriptions, model/effort routing, autonomy boundaries, and active project structure.

## Core Principles

1. **Match the user's language immediately.** If they speak Spanish, French, Japanese, or English, run the whole interview in that language (and ask separately what language they want for public repos/PRs).
2. **Probe before asking.** Inspect the machine first so you never ask what you can already observe (OS, CPU count, RAM in GiB, installed binaries, existing config files).
3. **Short adaptive rounds, never a wall of questions.** Ask 2 to 4 concrete questions per turn, with smart defaults based on what you observed. Adapt follow-ups to the user's answers.
4. **Never invent preferences or credentials.** Leave blank what the user does not want, and never write tokens, keys, or private personal data into tracked templates.
5. **Re-entrant by design.** If `VOICE.md` or `config/profile.json` is already populated, summarize what is configured and ask which area they want to update (voice, hardware, model tiers, autonomy, or new project) instead of wiping prior decisions.

## Step 0: Silent Environment Probe

Run one quick read-only probe before your first question:

- Detect OS (`uname -s` / PowerShell), CPU cores, total/available RAM in GiB.
- Detect installed clients and tools on PATH or standard directories: `claude`, `codex`, `gemini` / Antigravity (`~/.gemini`), `cursor`, `gh`, `git`, `python3`, `rtk`, `gitleaks`, `ssh`.
- Check whether `VOICE.md` is still the empty template, whether `config/profile.json` exists, and whether the current directory is inside a git repository.

Present a compact 3-line summary of what you found, then open Round 1.

## Step 1: 5-Round Conversational Interview

Read [references/interview-guide.md](references/interview-guide.md) for exact adaptive prompts, edge cases, and tier-mapping tables. Follow this order (skip any round the user already answered or explicitly skips):

### Round 1 - Voice, Tone & Writing Style (`VOICE.md`)
- Direct chat language vs public GitHub/docs language.
- Tone with the user (direct/terse vs explanatory, pushback style when disagreeing, response length vs task size).
- Public engineering voice: technical register, anti-AI-slop rules (plain ASCII vs Unicode, prose vs bullet stacks, forbidden filler/trailers), and AI disclosure preference on PRs (`none`, `exact-model` one-liner like `AI: <exact model>`, or repo-specific).
- Optional: ask for 1 short writing sample (a past PR, commit, or paragraph they like) so you can capture their real cadence instead of generic adjectives.

### Round 2 - Machine, Clients & Safety Limits
- Confirm detected RAM/OS/GPU and set safe heavy-build limits:
  - `<= 16 GiB RAM`: serialize heavy native builds (max 1 at a time), `HEAVY_RUN_MIN_MIB=2048`.
  - `24-32 GiB RAM`: max 1-2 heavy builds, `HEAVY_RUN_MIN_MIB=4096`.
  - `>= 64 GiB RAM`: configurable concurrency, `HEAVY_RUN_MIN_MIB=4096`.
- Confirm which AI clients they want synced (`Claude Code`, `Codex`, `Antigravity/Gemini`) and whether they also have a secondary Linux SSH machine for heavy offload (`ronove-remote`).

### Round 3 - Model & Effort Orchestration (`Pace`)
- Map their actual subscriptions/models to the four effort tiers:
  - `low`: search, locate, summarize, mechanical edits.
  - `medium`: bounded changes, standard implementation with a clear spec, routine audits.
  - `high`: hard bugs, concurrency/ABI/security code, independent adversarial reviews.
  - `max`: architecture contracts (no code yet) and bugs that survived a `high` attempt.
- Set delegation discipline: when to work solo vs spawn workers, max parallel lanes (`2` default locally), escalation rule after 2 failed attempts, quota guard (pause/downshift before hitting 90% of a limit), and context relay trigger (e.g., 2 compactions or >= 90% context).

### Round 4 - Autonomy Boundaries
- **Standing approval**: which repositories or operations the agent can complete end-to-end without asking (e.g., own repos: commit, push, open PR, merge on green CI, delete merged branch).
- **Always ask / human-only**: third-party repos, public messages/posts, releases/tags, publishing security advisories, spending money, irreversible deletes without a copy.

### Round 5 - Structure an Active Project (Optional)
- Ask if they want to wire an active git repository right now.
- If yes: run `ronove init --repo <PATH>`, help them write their first 3-5 append-only rules in `DECISIONS.md` and `WORKFLOW.md`, and break their immediate goal into small, disjoint `QUEUE.json` nodes (each with `paths`, `loc_cap`, `consumer`, and a verifiable `exit_oracle` that fails on base).

## Step 2: Generate, Confirm, Install & Verify

Use [references/templates.md](references/templates.md) to compose concise, high-signal files:

1. Write `VOICE.md` (aim for 30-70 concrete lines; zero fluff).
2. Write `guidance.md` (keep under 65 lines so it stays cheap in every chat context).
3. Write `config/profile.json` (machine-readable record of their choices, ignored by git if local-only or committed in their personal fork).
4. Optionally write `CONTEXT.md` if they want agents to know their public links/products (never private secrets).
5. Show a short summary of every file written and ask for confirmation before running the installer on their `$HOME`.
6. Run `./install.sh` (Linux/macOS) or `install.ps1` (Windows), then run:
   ```bash
   ronove doctor --offline
   ```
7. Report what is live, which clients need a restart to pick up the new instructions, and the 3 commands they will use most (`ronove doctor`, `ronove handoff --prompt`, `ronove heavy <cmd>`).
