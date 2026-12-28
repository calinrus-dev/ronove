---
name: ronove-review
description: Prepare clean commits and pull requests, run adversarial code reviews, inspect GitHub PR threads and CI status in one call, and check text/diff hygiene with `ronove check-text` and `ronove pr-context`.
---

# Contributions, Reviews & Hygiene (`ronove-review`)

Use authenticated `gh`. Outside a checkout, pass `-R OWNER/REPO` or the canonical URL. Keep output bounded with `--limit` and `--json`. Never extract or print tokens.

## Before Editing Code

- Read `VOICE.md` next to your global instructions before drafting commits, PRs, reviews, or docs.
- For third-party repositories, check `CONTRIBUTING.md`, PR templates, AI disclosure policies, open issues, and overlapping PRs first.
- Keep diffs surgical: inspect full surrounding callers, resource lifecycles, and `cfg`/feature flags before changing a line. Fix root causes at registration/setup instead of piling branches onto hot paths.
- Avoid speculative defensive guards for impossible states, drive-by refactors, comments restating the code, and ceremony tests that only mirror implementation details.
- Verify the real touched code path locally (do not assume mocked CI compiled a feature-gated branch). For performance or shader changes, benchmark against `main` with interleaved `ABBA` runs and report hardware, numbers, and untested limits honestly.

## Reviewing PRs

- Inspect PR metadata, head SHA, CI rollup, and unresolved threads in one call:
  ```bash
  ronove pr-context https://github.com/OWNER/REPO/pull/NUMBER
  ```
- Read the full surrounding files locally and run the narrowest real test.
- For every new guard, branch, or error path in a PR, verify by tracing or temporarily reverting that hunk that a test actually fails without it. Cite exact `file:line`, concrete resource costs, commands run, and paths not tested.
- Reuse the cross-model audit, rebase, and pre-push briefs in [references/handoff-prompts.md](references/handoff-prompts.md).

## Delivery Gate

Before committing or posting on GitHub:
1. Check whitespace and patch hygiene: `git diff --cached --check`.
2. Check staged diff comments: `git diff --cached | ronove check-text --mode diff`.
3. Validate titles, commit messages, PR descriptions, and reviews: `ronove check-text --mode title|commit|pr|review`.
4. Scan staged changes for secrets if Gitleaks is installed: `gitleaks protect --staged --no-banner`.
5. Respect ownership boundaries in `guidance.md`: preparing, committing, pushing, opening PRs, and merging are separate actions.
