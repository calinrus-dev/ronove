# Single-Call PR Context & Unresolved Threads

Summarize PR state, head commit SHA, CI status for that exact commit, and unresolved review threads in one GraphQL call:

```bash
ronove pr-context https://github.com/OWNER/REPO/pull/NUMBER
```

If `nextCursor` is non-null, paginate unresolved threads with:

```bash
ronove pr-context https://github.com/OWNER/REPO/pull/NUMBER --after CURSOR
```

Always check `headRefOid`, `ci`, and `pending` before reading full diffs or downloading CI logs.
