#!/usr/bin/env python3
"""Pack a git working tree diff and job list into a portable bundle for worker.py.

Usage: pack.py [options] NAME JOB [JOB ...]

NAME.tgz holds the binary diff of the working tree against --base plus the job specs.
JOB is a job or set defined in the recipe JSON, or an inline LABEL=COMMAND.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

RECIPES = Path(__file__).resolve().parent.parent / "recipes"
SECRET = r"(^|/)(\.env(\..*)?|id_(rsa|ed25519|ecdsa)|.*\.(pem|p12|pfx|jks|keystore|key))$"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name")
    ap.add_argument("jobs", nargs="+", metavar="job")
    ap.add_argument("--tree", default=".", help="working tree directory (default: current directory)")
    ap.add_argument("--oid", help="pack this commit or tree oid instead of files on disk")
    ap.add_argument("--recipe", help="recipe JSON path (default: recipes/<repo>.json)")
    ap.add_argument("--base", default="origin/main", help="published revision to diff against (default: origin/main)")
    ap.add_argument("--revert", action="append", default=[], metavar="PATH", help="restore PATH from --revert-to")
    ap.add_argument("--revert-to", default="HEAD", metavar="REV", help="revision without the fix (default: HEAD)")
    ap.add_argument("--must-fail", action="store_true", help="expect jobs to fail (use with --revert to prove a test)")
    ap.add_argument("--first", action="store_true", help="queue before waiting bundles")
    ap.add_argument("--out", default=os.path.expanduser("~/.cache/ronove"))
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    def git(*words: str, **options: object) -> bytes:
        return subprocess.run(["git", "-C", args.tree, *words], check=True, stdout=subprocess.PIPE, **options).stdout

    os.makedirs(args.out, exist_ok=True)
    repo = git("remote", "get-url", "origin").decode().strip().removesuffix(".git").split("/")[-1]
    recipe_path = Path(args.recipe) if args.recipe else RECIPES / f"{repo}.json"
    if not recipe_path.is_file():
        sys.exit(f"Recipe not found: {recipe_path}. Pass --recipe PATH (see recipes/example.json).")
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    base = git("rev-parse", f"{args.base}^{{commit}}").decode().strip()

    with tempfile.TemporaryDirectory(dir=args.out) as temp:
        env = dict(os.environ, GIT_INDEX_FILE=f"{temp}/index")
        git("read-tree", args.oid or base, env=env)
        if not args.oid:
            git("add", "-A", ":/", env=env)
        for path in args.revert:
            git("reset", "-q", args.revert_to, "--", path, env=env)
        tree = git("write-tree", env=env).decode().strip()
        patch = git("diff", "--binary", "--full-index", base, tree)
        files = [ln for ln in git("diff", "--name-status", "--no-renames", base, tree).decode().splitlines() if ln]
        blocked = [f for f in files if re.search(SECRET, f.split("\t")[1])]
        blocked += [p for p in recipe.get("deny", []) if re.search(p.encode(), patch, re.I)]
        if blocked:
            sys.exit(f"Not packed. Blocked files or patterns detected: {blocked}")

        names = [n for job in args.jobs for n in (recipe.get("sets", {}).get(job) or [job])]
        jobs = []
        for name in names:
            label, equals, command = name.partition("=")
            spec = {"cmd": command} if equals else recipe.get("jobs", {}).get(name)
            if spec is None:
                avail = ", ".join([*recipe.get("jobs", {}), *recipe.get("sets", {})])
                sys.exit(f"Recipe has no job {name!r}. Available: {avail or 'none'}")
            jobs.append({"mem": 4, "cpu": 1, "lock": None, "limit": 60, **spec, "name": label, "must_fail": args.must_fail})
        bundle = {
            "repo": recipe["repo"], "base": base, "tree": tree,
            "setup": recipe.get("setup", []), "env": recipe.get("env", {}),
            "drop": recipe.get("drop", []), "prepare": recipe.get("prepare", ""),
            "first": args.first, "jobs": jobs,
        }
        Path(f"{temp}/tree.patch").write_bytes(patch)
        Path(f"{temp}/bundle.json").write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        out_path = Path(args.out) / f"{args.name}.tgz"
        with tarfile.open(out_path, "w:gz") as tar:
            for item in ("tree.patch", "bundle.json"):
                tar.add(f"{temp}/{item}", item)

    new_files = [f.split("\t")[1] for f in files if f.startswith("A")]
    print(f"{out_path} ({out_path.stat().st_size} bytes): {len(files)} files over {base[:9]}, jobs {', '.join(j['name'] for j in jobs)}")
    print(f"New files leaving this host: {', '.join(new_files) or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
