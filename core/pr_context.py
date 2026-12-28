#!/usr/bin/env python3
"""Summarize a github.com PR in one GraphQL query without downloading diffs or CI logs."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any

QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $cursor:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      url state isDraft reviewDecision baseRefName headRefName headRefOid changedFiles
      commits(last:1) { nodes { commit { oid statusCheckRollup { state } } } }
      reviewThreads(first:20, after:$cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved isOutdated path line
          first:comments(first:1) { nodes { url bodyText } }
          last:comments(last:1) { nodes { url bodyText } }
        }
      }
    }
  }
}
"""


def summary(pr: dict[str, Any]) -> dict[str, Any]:
    data = {k: v for k, v in pr.items() if k not in ("commits", "reviewThreads")}
    nodes = pr["commits"]["nodes"]
    commit = nodes[0]["commit"] if nodes else {}
    data["ci"] = (
        (commit.get("statusCheckRollup") or {}).get("state")
        if commit.get("oid") == pr["headRefOid"]
        else None
    )
    threads = pr["reviewThreads"]
    data["pending"] = []
    for node in threads["nodes"]:
        if node["isResolved"]:
            continue
        comments = {}
        for edge in ("first", "last"):
            for msg in node[edge]["nodes"]:
                comments[msg["url"]] = " ".join(msg["bodyText"].split())[:240]
        data["pending"].append(
            dict(
                path=node["path"],
                line=node["line"],
                outdated=node["isOutdated"],
                comments=comments,
            )
        )
    page = threads["pageInfo"]
    data["nextCursor"] = page["endCursor"] if page["hasNextPage"] else None
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="https://github.com/OWNER/REPO/pull/NUMBER")
    parser.add_argument("--after", help="Cursor for the next page of threads")
    args = parser.parse_args(argv)
    match = re.fullmatch(
        r"https://github[.]com/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/pull/([1-9][0-9]*)/?",
        args.url,
    )
    if not match:
        parser.error("Use the canonical github.com PR URL.")
    owner, repo, number = match.groups()
    cmd = [
        "gh", "api", "--hostname", "github.com", "graphql",
        "-f", "query=" + QUERY,
        "-f", "owner=" + owner,
        "-f", "repo=" + repo,
        "-F", "number=" + number,
    ]
    if args.after:
        cmd.extend(["-f", "cursor=" + args.after])
    try:
        response = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
        result = json.loads(response.stdout)
        if result.get("errors"):
            raise ValueError("GraphQL")
        pr = result["data"]["repository"]["pullRequest"]
        if pr["url"].lower() != args.url.rstrip("/").lower():
            raise ValueError("URL")
        print(json.dumps(summary(pr), ensure_ascii=False))
        return 0
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
        print("Could not verify the PR. Check the URL, the connection, and gh access.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
