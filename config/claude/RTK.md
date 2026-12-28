# RTK (Optional)

If Rust Token Killer (`rtk`) is installed on PATH, prefix commands with verbose stdout (`git`, `gh`, `rg`, `ls`, `find`, `cargo`, `npm`, `pytest`, `jq`) rather than rewriting calls inside a PreToolUse hook.

Treat condensed output as authoritative; re-run with `rtk proxy <cmd>` only when output is empty, unreadable, or disagrees with the exit code.
