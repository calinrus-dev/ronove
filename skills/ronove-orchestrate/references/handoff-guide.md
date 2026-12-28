# Conversation Summary, Handoff & Atomic Relay Guide

Long agent chats degrade after repeated compactions: earlier constraints get summarized away, file paths blur, and decisions silently drift. Ronove provides two tiers of lossless continuity.

## 1. Universal Handoff (Works in Any Chat or Repo)

Use this whenever a regular chat gets past half context, switches topics, hits a quota limit, or hands work from one client to another (for example, Claude Code -> Codex or Antigravity -> Claude Code):

```bash
ronove handoff --prompt --goal "Finish auth token refresh tests and open PR"
```

What it collects directly from disk, git, and GitHub (zero reliance on chat memory):
- Exact repository path, active branch, `HEAD` SHA, `origin/main` SHA, dirty/untracked file list, and last 5 commits.
- Open PRs and merge state (skipped cleanly with `--offline`).
- `QUEUE.json` status counts, active `RUNNING` lanes, and top `READY` tasks (when a tower exists).
- Full `DECISIONS.md` without truncation, recent `LANES.jsonl`, and `WORKFLOW.md`.
- Secret redaction (`ghp_`, `github_pat_`, `sk-`, `Bearer`, private keys, CSRF tokens) before output.

Copy the printed block into a fresh chat, add 2-3 bullet points for anything only discussed in chat (decisions not yet in `DECISIONS.md`, verified vs unverified claims, what needs owner sign-off), and close the old chat.

## 2. Atomic Control Tower Relay (`ronove relay`)

For autonomous multi-hour Control Towers with an active `TOWER_LEASE.json`:

### Manual Backend (Claude Code, Codex, or Any Client)
```bash
ronove relay --backend manual --execute --repo /path/to/repo
```
1. Refreshes `STATE.md`, checks git is not mid-merge/rebase, verifies `DECISIONS.md` prefix integrity, and transitions `TOWER_LEASE.json` to `HANDING_OFF` with a single-use UUID `relay_token`.
2. Prints a bootstrap prompt containing Rule #0 (`ronove claim-lease --relay-token <UUID>`) and `RELAY_ACK.json` instructions.
3. Paste into the fresh chat. Once the new chat claims the lease, the old session can no longer claim nodes or merge PRs.

### Automatic Backend (Antigravity `ConversationService`)
```bash
ronove relay --backend antigravity --execute --archive-on-confirm --repo /path/to/repo
```
1. Spawns Generation N+1 automatically via `CreateConversation`.
2. Polls for `TOWER_LEASE.json` takeover AND a verified `RELAY_ACK.json` (matching `owner_id`, `generation`, exact `relay_token`, `audit_rc == 0`, and `main_sha` descending from the recorded `origin/main`).
3. If confirmation succeeds: pins the new chat and optionally archives the old one (`RELAY_CONFIRMED`).
4. If confirmation fails or times out: atomically rolls the lease back to Generation N, increments `consecutive_aborts` (circuit breaker trips at 2 consecutive aborts; 30-minute cooldown prevents relay loops), and continues safely (`RELAY_ABORTED`).
