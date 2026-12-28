#!/usr/bin/env python3
"""Initialize a Ronove Control Tower directory in any git repository without clobbering state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

from . import config as rconfig
from . import relay as rrelay

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "tower"


def init_tower(
    *,
    repo: Path,
    gh_repo: str,
    control_dir_rel: Path,
    profile: str,
    max_local_lanes: int,
    default_loc_cap: int,
    context_window: int,
    read_text: rconfig.ReadText,
    write_text: rconfig.WriteText,
    run: rconfig.Run,
    now_iso: str,
    force: bool = False,
) -> dict[str, Any]:
    """Scaffold TOWER.json, WORKFLOW.md, DECISIONS.md, QUEUE.json, and SQUAD_BOARD.md."""
    checkout = rconfig.main_checkout(run, repo)
    root = checkout or repo.resolve()
    name = root.name
    if not gh_repo:
        rc, out, _ = run(["git", "-C", str(root), "remote", "get-url", "origin"], 10)
        match = rconfig.GITHUB_REMOTE.search(out.strip()) if rc == 0 else None
        gh_repo = match.group(1) if match else ""

    cdir = root / control_dir_rel
    created: list[str] = []
    skipped: list[str] = []

    tower_cfg: dict[str, Any] = {
        "repo_name": name,
        "profile": profile,
        "lock_path": "~/.cache/ronove/heavy-build.lock",
        "mirror_dir": f"~/.local/share/ronove/mirrors/{name}",
        "max_local_lanes": max_local_lanes,
        "default_loc_cap": default_loc_cap,
        "context_window": context_window,
        "product_ignore_prefixes": [".github/", ".ronove/", "build/", "dist/"],
    }
    if gh_repo:
        tower_cfg["gh_repo"] = gh_repo
    if control_dir_rel != rconfig.DEFAULT_CONTROL_DIR:
        tower_cfg["control_dir"] = str(control_dir_rel)

    def _place(filename: str, content: str) -> None:
        target = cdir / filename
        if not force and read_text(target) is not None:
            skipped.append(filename)
            return
        write_text(target, content)
        created.append(filename)

    _place("TOWER.json", json.dumps(tower_cfg, indent=2) + "\n")

    for template_name in ("WORKFLOW.md", "DECISIONS.md", "SQUAD_BOARD.md"):
        tpl = read_text(TEMPLATES_DIR / template_name)
        if tpl is None:
            continue
        _place(template_name, tpl.replace("<REPO_NAME>", name).replace("<UTC_DATE>", now_iso[:10]))

    queue_tpl = read_text(TEMPLATES_DIR / "QUEUE.json")
    if queue_tpl is not None:
        qdata = json.loads(queue_tpl)
        qdata["updated_at"] = now_iso
        if isinstance(qdata.get("example_node"), dict):
            qdata["example_node"]["updated_at"] = now_iso
        _place("QUEUE.json", json.dumps(qdata, indent=2) + "\n")

    # Add .ronove/ to .git/info/exclude so tower runtime state never pollutes git status.
    exclude_updated = False
    if checkout is not None and control_dir_rel == rconfig.DEFAULT_CONTROL_DIR:
        rc_gd, gd_out, _ = run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"], 10)
        if rc_gd == 0 and gd_out.strip():
            exclude = Path(gd_out.strip()) / "info" / "exclude"
            existing = read_text(exclude) or ""
            if ".ronove/" not in existing.splitlines():
                prefix = existing if (not existing or existing.endswith("\n")) else existing + "\n"
                write_text(exclude, prefix + ".ronove/\n")
                exclude_updated = True

    return {
        "ok": True,
        "cmd": "init",
        "repo": str(root),
        "control_dir": str(cdir),
        "gh_repo": gh_repo,
        "created": created,
        "skipped": skipped,
        "git_exclude_updated": exclude_updated,
        "next_steps": [
            f"ronove claim-lease --bootstrap --repo {root}",
            f"ronove doctor --repo {root}",
        ],
    }
