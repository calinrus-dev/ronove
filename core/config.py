#!/usr/bin/env python3
"""Per-repository Control Tower settings (TOWER.json), product paths, and durable mirror.

TOWER.json lives in `.ronove/`, `build/control-tower/`, or as `.tower.json` in the repo root.
Without a config, `--repo`, or `--gh-repo`, there is no default repository: commands that write
stop with `TOWER_CONFIG_MISSING` instead of mutating the wrong checkout.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Optional

ReadText = Callable[[Path], Optional[str]]
WriteText = Callable[[Path, str], None]
Run = Callable[[list[str], int], tuple[int, str, str]]

DEFAULT_CONTROL_DIR = Path(".ronove")
LEGACY_CONTROL_DIR = Path("build") / "control-tower"
CONFIG_PATHS = (
    DEFAULT_CONTROL_DIR / "TOWER.json",
    LEGACY_CONTROL_DIR / "TOWER.json",
    Path(".tower.json"),
)
LANES_FILENAME = "LANES.jsonl"
MIRROR_FILES = (
    "DECISIONS.md",
    "QUEUE.json",
    "STATE.md",
    "WORKFLOW.md",
    LANES_FILENAME,
    "TOWER_LEASE.json",
    "TOWER.json",
)
PROFILES = ("local", "remote")
CONFIG_TYPES = {
    "repo_name": str,
    "gh_repo": str,
    "profile": str,
    "control_dir": str,
    "lock_path": str,
    "mirror_dir": str,
    "max_local_lanes": int,
    "default_loc_cap": int,
    "context_window": int,
    "product_ignore_prefixes": list,
}
DEFAULT_CONTEXT_WINDOW = 512_000

NON_PRODUCT_DIRS = frozenset({"test", "tests", "__tests__", "docs"})
NON_PRODUCT_NAMES = re.compile(
    r"test_.*|.*_test\.\w+|.*\.(?:test|spec)\.\w+|.*\.(?:md|rst|lock)|package-lock\.json|pnpm-lock\.yaml"
)
GH_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
GITHUB_REMOTE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class TowerConfig:
    repo: Path
    repo_name: str
    gh_repo: str
    lock_path: Path
    mirror_dir: Path
    control_dir_rel: Path = DEFAULT_CONTROL_DIR
    profile: str = "local"
    max_local_lanes: int = 2
    default_loc_cap: int = 600
    product_ignore_prefixes: tuple[str, ...] = (".github/", ".ronove/", "build/", "dist/")
    context_window: int = DEFAULT_CONTEXT_WINDOW
    config_path: Optional[Path] = None
    explicit: bool = False  # --repo or --gh-repo named the tower
    error: str = ""

    @property
    def source(self) -> str:
        return str(self.config_path or ("flags" if self.explicit else "missing"))

    @property
    def control_dir(self) -> Path:
        return self.control_dir_rel if self.control_dir_rel.is_absolute() else self.repo / self.control_dir_rel

    @property
    def title(self) -> str:
        return self.repo_name[:1].upper() + self.repo_name[1:]


def main_checkout(run: Run, path: Path) -> Optional[Path]:
    """Main checkout of the repository containing `path`. Lanes work in linked worktrees of it."""
    rc, out, _ = run(
        [
            "git", "-C", str(path), "rev-parse",
            "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir",
        ],
        10,
    )
    if rc != 0:
        return None
    parts = out.splitlines()
    if len(parts) < 3:
        return None
    top, git_dir, common_dir = parts[0], parts[1], parts[2]
    # Only a linked worktree has a git dir apart from the common one; a submodule does not.
    return Path(top) if git_dir == common_dir else Path(common_dir).parent


def _expand(raw: str, repo: Path, home: Path) -> Path:
    path = home / raw[2:] if raw.startswith("~/") else Path(raw)
    return Path(os.path.normpath(path if path.is_absolute() else repo / path))


def _config_error(data: Any, repo: Path, home: Path) -> str:
    if not isinstance(data, dict):
        return "root must be a JSON object"
    for key, value in data.items():
        if key not in CONFIG_TYPES:
            return f"unknown key {key!r}"
        if type(value) is not CONFIG_TYPES[key] or not value:
            return f"{key} must be a non-empty {CONFIG_TYPES[key].__name__}"
        if CONFIG_TYPES[key] is int and value < 1:
            return f"{key} must be >= 1"
    if "gh_repo" in data and not GH_REPO.fullmatch(data["gh_repo"]):
        return f"gh_repo must be OWNER/NAME, got {data['gh_repo']!r}"
    if "repo_name" in data and not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", data["repo_name"]):
        return f"repo_name must be a plain name, got {data['repo_name']!r}"
    if data.get("profile", "local") not in PROFILES:
        return f"profile must be one of {', '.join(PROFILES)}"
    if not all(isinstance(p, str) and p for p in data.get("product_ignore_prefixes", [])):
        return "product_ignore_prefixes must hold non-empty strings"
    if "mirror_dir" in data:
        expanded = _expand(data["mirror_dir"], repo, home)
        if expanded.is_relative_to(repo / "build") or expanded.is_relative_to(repo / ".git"):
            return "mirror_dir must be outside build/ and .git/"
    return ""


def _infer_control_dir(root: Path, config_path: Optional[Path], data: dict[str, Any]) -> Path:
    if data.get("control_dir"):
        return Path(data["control_dir"])
    if config_path is not None:
        try:
            rel = config_path.relative_to(root)
            if len(rel.parts) > 1:
                return rel.parent
        except ValueError:
            pass
    if (root / DEFAULT_CONTROL_DIR).is_dir():
        return DEFAULT_CONTROL_DIR
    if (root / LEGACY_CONTROL_DIR).is_dir():
        return LEGACY_CONTROL_DIR
    return DEFAULT_CONTROL_DIR


def resolve(
    *,
    repo: Optional[Path],
    gh_repo: str,
    config: Optional[Path],
    read_text: ReadText,
    run: Run,
    env: dict[str, str],
    cwd: Optional[Path] = None,
    home: Optional[Path] = None,
) -> TowerConfig:
    """Resolve the tower from `--repo`, `--config`, or the current repository, in that order."""
    home = home or Path.home()
    config = config and Path(os.path.abspath(config))
    if repo is None and config is not None:
        repo = next(
            (config.parents[len(rel.parts) - 1] for rel in CONFIG_PATHS if config.match(str(rel))),
            None,
        )
    here = Path(os.path.abspath(repo)) if repo else (cwd or Path.cwd())
    checkout = main_checkout(run, here)
    root = checkout or here
    named = bool(repo or (gh_repo and checkout))
    path = config or next((root / rel for rel in CONFIG_PATHS if read_text(root / rel) is not None), None)

    data: Any = {}
    error = ""
    if path is not None:
        try:
            data = json.loads(read_text(path) or "")
            error = _config_error(data, root, home)
        except json.JSONDecodeError as exc:
            error = f"missing or invalid JSON ({exc})"
        if error:
            data, error = {}, f"{path}: {error}"

    gh_repo = gh_repo or data.get("gh_repo", "")
    if not gh_repo and not error:
        rc, out, _ = run(["git", "-C", str(root), "remote", "get-url", "origin"], 10)
        remote = GITHUB_REMOTE.search(out.strip()) if rc == 0 else None
        gh_repo = remote.group(1) if remote else ""

    name = data.get("repo_name", root.name)
    control_dir_rel = _infer_control_dir(root, path, data)
    cfg = TowerConfig(
        repo=root,
        repo_name=name,
        gh_repo=gh_repo,
        lock_path=Path(env.get("HEAVY_BUILD_LOCK") or home / ".cache" / "ronove" / "heavy-build.lock"),
        mirror_dir=home / ".local" / "share" / "ronove" / "mirrors" / name,
        control_dir_rel=control_dir_rel,
        config_path=path,
        explicit=named,
        error=error,
    )
    changes = {k: v for k, v in data.items() if k not in ("repo_name", "gh_repo", "control_dir")}
    for key in ("lock_path", "mirror_dir"):
        if key in changes:
            changes[key] = _expand(changes[key], root, home)
    if "product_ignore_prefixes" in changes:
        changes["product_ignore_prefixes"] = tuple(changes["product_ignore_prefixes"])
    return replace(cfg, **changes)


def is_product_path(path: str, ignore_prefixes: tuple[str, ...]) -> bool:
    """Whether a changed file counts toward the product LOC of a lane."""
    *folders, name = path.split("/")
    return not (
        path.startswith(ignore_prefixes)
        or NON_PRODUCT_DIRS.intersection(folders)
        or NON_PRODUCT_NAMES.fullmatch(name)
    )


def _loses_history(name: str, old: str, new: str) -> bool:
    if name in ("DECISIONS.md", LANES_FILENAME):
        lines = old.rstrip().splitlines()
        return new.splitlines()[: len(lines)] != lines
    if name == "QUEUE.json":
        try:
            before, after = ({node["id"] for node in json.loads(text)["nodes"]} for text in (old, new))
        except (ValueError, KeyError, TypeError):
            return True
        return not before <= after
    return False


def sync_mirror(cfg: TowerConfig, read_text: ReadText, write_text: WriteText, stamp: str) -> dict[str, Any]:
    """Copy tower state to a durable directory outside build/.

    A file recreated after a wipe never silently overwrites a longer history: when decisions,
    lanes, or queue nodes would disappear, the previous copy is kept beside the new one.
    """
    res: dict[str, Any] = {"ok": True, "dir": str(cfg.mirror_dir), "copied": [], "kept": []}
    try:
        for name in MIRROR_FILES:
            source = cfg.config_path if name == "TOWER.json" else cfg.control_dir / name
            text = read_text(source) if source else None
            old = read_text(cfg.mirror_dir / name)
            if text is None or text == old:
                continue
            if old and _loses_history(name, old, text):
                aside = f"{name}.{stamp.replace(':', '')}.kept"
                write_text(cfg.mirror_dir / aside, old)
                res["kept"].append(aside)
            write_text(cfg.mirror_dir / name, text)
            res["copied"].append(name)
    except OSError as exc:
        res["ok"] = False
        res["error"] = str(exc)
    return res


def append_lane(
    control_dir: Path,
    read_text: ReadText,
    write_text: WriteText,
    stamp: str,
    **fields: Any,
) -> dict[str, Any]:
    """Append one compact JSON record to LANES.jsonl."""
    path = control_dir / LANES_FILENAME
    entry = {"ts": stamp, **{k: v for k, v in fields.items() if v is not None}}
    existing = read_text(path) or ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    write_text(path, existing + json.dumps(entry, separators=(",", ":"), ensure_ascii=True) + "\n")
    return entry
