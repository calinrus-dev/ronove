---
name: ronove-remote
description: Optional generic SSH remote build/test runner. Packs uncommitted working-tree diffs and job lists into portable `.tgz` bundles (`ronove remote pack`) and runs them in parallel on any Linux SSH machine (`ronove remote worker`) within its CPU and RAM limits.
---

# Generic SSH Remote Worker (`ronove-remote`)

Local execution via `heavy-run` is the default. Use this optional module when a build or full test suite exceeds local memory/CPU, takes longer than a few minutes, or needs to run in parallel on a dedicated Linux machine reachable over SSH.

## How It Works

1. **Pack a bundle locally** (no commit or push required):
   ```bash
   ronove remote pack my-check unit lint --recipe path/to/recipe.json
   ```
   Writes `~/.cache/ronove/my-check.tgz` containing the exact binary diff over `origin/main` (checked by git tree hash) plus the job list. Secret files (`.env*`, SSH keys, `*.pem`, `*.key`, and recipe `deny` patterns) are refused before packing.

2. **Start the worker once on your remote Linux machine** (needs Python 3.10+, Git, Bash, and `timeout`):
   ```bash
   scp ~/.agents/skills/ronove-remote/scripts/worker.py user@buildbox:~/ronove-inbox/
   ssh user@buildbox 'mkdir -p ~/ronove-inbox && tmux new -d -s ronove-worker "python3 -u ~/ronove-inbox/worker.py ~/ronove-inbox"'
   ```

3. **Drop bundles into the inbox and read compact results**:
   ```bash
   scp ~/.cache/ronove/my-check.tgz user@buildbox:~/ronove-inbox/
   ssh user@buildbox 'tail -n 30 ~/ronove-inbox/worker/results.txt'
   ```

The worker caches one base clone per `(repo, setup)` pair, applies your bundle diff in a fresh tree, verifies the exact `git write-tree` hash, schedules jobs respecting `mem`, `cpu`, and `lock` constraints, logs per-job output under `worker/logs/<bundle>/`, and removes passing trees automatically.

## Proving a Test Catches a Bug (`--revert --must-fail`)

Send the same job with your fix reverted to verify the new test actually fails without it:

```bash
ronove remote pack verify-fail --revert src/buggy.py --must-fail unit --recipe recipe.json
```

Use `--revert-to HEAD~1` if the fix is already committed.

## Recipe Format

See [recipes/example.json](recipes/example.json). Keys:

| Key | Meaning |
| --- | --- |
| `repo` | Clone URL accessible from the remote host |
| `setup` | One-time commands run when initializing the cached base clone |
| `prepare` | Command run inside each bundle tree after applying the patch |
| `env` | Environment variables (`$VAR` expands on the remote host) |
| `drop` | Ignored build folders removed before applying the patch |
| `deny` | Regex patterns that block packing if matched in the diff |
| `jobs` | Map of job name to `{cmd, mem, cpu, limit, lock}` (`mem` in GB, `limit` in min) |
| `sets` | Named groups of jobs |

## Safety Limits

- Never send secrets, private keys, or credentials to a shared or untrusted remote host. Inspect the list of new files printed by `ronove remote pack`.
- Remote x86_64 Linux results do not replace real target hardware checks (local GPU, macOS, Windows, mobile).
