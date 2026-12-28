# Cross-Model Audit, Rebase & Pre-Push Prompts

Reusable briefs for handing off reviews, rebases, or pre-push checks between Claude Code, Codex, and Antigravity without losing engineering rigor or voice consistency.

## 1. Adversarial Maintainer Audit / PR Review

```text
Audit <OWNER/REPO#NUMBER> (local repo: <PATH>, ref: <BRANCH_OR_SHA>) as a strict subsystem maintainer. Do not push, comment, or publish anything on GitHub.

1. Read `VOICE.md` next to your global instructions first, plus the repo's `CONTRIBUTING.md`, PR template, and AI policy.
2. Check the live PR head SHA, comments, CI jobs, and base branch (`ronove pr-context <PR_URL>`). Inspect full surrounding files, callers, resource lifecycles, and feature gates, not just diff hunks.
3. Verify whether CI actually compiles and executes the touched feature path. Run the narrowest real test, linter, and hardware path locally. For every new guard, branch, or error path added by the PR, trace or temporarily revert that hunk to confirm a test fails without it. For hot paths or shaders, measure against `main` with interleaved `ABBA` runs.
4. Flag every non-essential hunk: speculative guards, drive-by refactors, redundant comments, mechanical tests mirroring implementation details, and stale claims.
5. Leave the checkout clean on its original branch with zero temporary files inside the repo.
6. Return:
   - Verdict and concrete findings with `file:line`
   - Exact commands run, hardware, measurements, and untested paths
   - A ready-to-paste draft validated with `ronove check-text --mode review`
```

## 2. Clean Rebase & Conflict Resolution (Local Only)

```text
Rebase and verify these branches locally in order, without pushing or posting on GitHub:
- <OWNER/REPO#N1> (`<BRANCH1>` in `<PATH1>`, base `<UPSTREAM_BASE1>`)

Rules:
1. Read `VOICE.md` first. Do not touch unrelated branches or worktrees.
2. Fetch upstream and inspect overlapping upstream commits before rebasing so semantic invariants are preserved, not overwritten.
3. Keep commits surgical. Run narrow real tests and linters sequentially via `heavy-run` when native compilation is heavy.
4. Validate commit messages, staged diff comments, and draft notes with `ronove check-text --mode commit|diff|pr|title`.
5. Leave every checkout clean with zero untracked leftovers. Report new SHAs, conflict resolutions, verified test counts, and untested paths.
```

## 3. Pre-Push Craft & Hygiene Pass

```text
Review the diff on `<BRANCH>` against `<BASE>` in `<PATH>` before publishing. Do not push or open the PR yet.

1. Read `VOICE.md` and the repo's PR template / `CONTRIBUTING.md`.
2. Prune speculative guards, redundant comments, drive-by edits, and tests mirroring implementation details.
3. Tighten the commit subject and PR title: imperative, specific, subsystem-scoped, using standard domain terminology.
4. Reconcile every count, benchmark number, file path, and untested limit in the PR body against the final diff.
5. Run `git diff --cached --check`, `ronove check-text` (`title`, `commit`, `pr`, `diff`), and `gitleaks protect --staged --no-banner` if installed.
6. Report what was trimmed, exact verification output, and final title + body ready to push.
```
