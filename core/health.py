#!/usr/bin/env python3
"""Health diagnostics (`ronove doctor`) and safe cleanup (`ronove gc`).

Every figure comes from session logs, /proc, ps, git, or gh. What cannot be read is reported
as unknown, never estimated. ALERTS is the single authoritative list of alert codes and actions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import mmap
import os
from pathlib import Path
import re
import shutil
from typing import Any, Callable, Iterator, Optional

from . import config as rconfig
from . import queue as rqueue
from . import relay as rrelay

RELAY_CONTEXT_PCT = 90
DRAIN_CONTEXT_PCT = 85
MIN_AVAILABLE_MIB = 3072
MAX_PSI_AVG10 = 20.0
MIN_DISK_FREE_PCT = 15
MAX_TMP_USED_PCT = 50
PR_GREEN_IDLE_MIN = 15
LOG_STALE_MIN = 45
LANE_WINDOW = 5
TOOLING_SHARE = 0.40
LARGE_TARGET_MIB = 5 * 1024
CLAUDE_LOG_DAYS = 8
TEMP_MIN_AGE_H = 6
TEMP_PATTERNS = ("ronove-*.tmp", "remote-worker-*.tmp")
INSTALLER_BACKUP = re.compile(r"\d{8}-\d{6}-\d+")
TOOLING_WORDS = frozenset({"tooling", "tools", "ci", "audit"})
TOOLING_ROOTS = ("scripts/", "tools/", "ci/", "bench/", "benchmarks/", ".github/", ".ronove/", "build/")
QUOTA_MAX_PCT = 90

# code: (when it appears, action to take)
ALERTS: dict[str, tuple[str, str]] = {
    "TOWER_CONFIG_MISSING": (
        "no TOWER.json, --repo, or --gh-repo names the tower",
        "run `ronove init` in the repository or pass `--repo PATH`",
    ),
    "RELAY_REQUIRED": (
        f"{rrelay.RELAY_COMPACTION_THRESHOLD} compactions, or context >= {RELAY_CONTEXT_PCT}% approaching that compaction",
        "open no lane; run `ronove relay --execute` (or `ronove handoff --prompt` for a manual chat switch)",
    ),
    "RELAY_DRAIN": (
        f"context >= {DRAIN_CONTEXT_PCT}% approaching compaction {rrelay.RELAY_COMPACTION_THRESHOLD}",
        "open no lane; relay as soon as the running ones close",
    ),
    "QUOTA_HIT": (
        f"a client hit its usage limit (Codex >= {QUOTA_MAX_PCT}% used) and it has not reset",
        "start no lane on that client before reset; switch profile or wait",
    ),
    "STUCK_LANE": (
        f"a RUNNING node has a dead or failed worker, expired lease, or log idle > {LOG_STALE_MIN} min",
        "inspect its log; then run `ronove queue done ID`, `queue fail ID --reason TEXT --requeue`, or `queue renew ID --ttl MIN`",
    ),
    "PR_GREEN_IDLE": (
        f"an open PR has been green for > {PR_GREEN_IDLE_MIN} min",
        "run `ronove merge N --execute`; rebase first if main moved",
    ),
    "IDLE_WITH_READY_WORK": (
        "nodes are READY, none is RUNNING, and no PR is in CI",
        "run `ronove queue next`, claim the node, and start it with `lane-run --node ID`",
    ),
    "TOOLING_DRIFT": (
        f"over {TOOLING_SHARE:.0%} of the last {LANE_WINDOW} lanes were tooling, CI, or audits while product nodes are READY",
        "claim a product node next",
    ),
    "MEM_PRESSURE": (
        f"MemAvailable < {MIN_AVAILABLE_MIB} MiB, or memory PSI some avg10 >= {MAX_PSI_AVG10:.0f}",
        "start no heavy build; let the active one finish and free memory",
    ),
    "LOCK_STALE": (
        "the build that took the heavy-build lock exited",
        "stop the lingering holder process; with no holder, delete the .meta file",
    ),
    "DISK_PRESSURE": (
        f"free disk < {MIN_DISK_FREE_PCT}%, or /tmp > {MAX_TMP_USED_PCT}% used",
        "run `ronove gc`, review the plan, and repeat with `--execute`",
    ),
    "TARGET_LARGE": (
        f"a Cargo target/ directory is over {LARGE_TARGET_MIB // 1024} GiB (informational)",
        "run `cargo clean` there if unneeded; `ronove gc` never deletes target/",
    ),
}


@dataclass(frozen=True)
class Host:
    """System state roots. Tests point this at an isolated temporary tree."""

    home: Path = field(default_factory=Path.home)
    proc: Path = Path("/proc")
    tmp_dirs: tuple[Path, ...] = (Path("/tmp"), Path("/var/tmp"))
    disk_usage: Callable[[Path], Any] = shutil.disk_usage

    def pid_alive(self, pid: int) -> bool:
        return (self.proc / str(pid)).is_dir()

    def processes(self) -> list[Path]:
        return [entry for entry in self.proc.iterdir() if entry.name.isdigit()] if self.proc.is_dir() else []

    def open_files(self, process: Path) -> Iterator[tuple[str, str]]:
        try:
            links = list((process / "fd").iterdir())
        except OSError:
            return
        for link in links:
            try:
                yield link.name, os.readlink(link)
            except OSError:
                continue

    @property
    def cache(self) -> Path:
        return self.home / ".cache" / "ronove"

    @property
    def backups(self) -> Path:
        return self.home / ".local" / "share" / "ronove" / "backups"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def iso_utc(epoch: Any) -> str:
    return rrelay.format_utc(datetime.fromtimestamp(epoch, timezone.utc)) if epoch else ""


def _future(iso: Any, now: datetime) -> bool:
    when = rrelay.parse_iso_utc(str(iso or ""))
    return when is not None and when > now


# --- Session and quota ---------------------------------------------------------------------


def antigravity_session(home: Path, conversation_id: str) -> dict[str, Any]:
    if not conversation_id:
        return {}
    path = home / ".gemini" / "antigravity" / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    checkpoints = turns = 0
    tokens: Optional[int] = None
    started = ""
    try:
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                started = started or str(row.get("created_at") or "")
                if row.get("type") == "CHECKPOINT":
                    checkpoints += 1
                    tokens = None
                elif isinstance(row.get("input_tokens"), int):
                    turns += 1
                    tokens = row["input_tokens"] + (row.get("cache_read_tokens") or 0)
    except OSError:
        return {}
    return {
        "client": "antigravity", "id": conversation_id, "checkpoints": checkpoints,
        "context_tokens": tokens, "turns": turns, "started_at": started,
    }


def codex_session(home: Path, thread_id: str = "") -> dict[str, Any]:
    files = sorted((home / ".codex" / "sessions").glob(f"*/*/*/*{thread_id}.jsonl"), key=_mtime, reverse=True)
    for path in files[:5]:
        last, compactions = b"", 0
        try:
            with path.open("rb") as lines:
                for line in lines:
                    compactions += b'"type":"compacted"' in line
                    last = line if b'"token_count"' in line else last
        except OSError:
            continue
        if not last:
            continue
        try:
            row = json.loads(last)
            payload = row.get("payload") or {}
        except (ValueError, AttributeError):
            continue
        info, limits = payload.get("info") or {}, payload.get("rate_limits") or {}
        primary = limits.get("primary") or {}
        return {
            "client": "codex", "id": thread_id, "checkpoints": compactions,
            "as_of": row.get("timestamp", ""),
            "context_tokens": (info.get("last_token_usage") or {}).get("input_tokens"),
            "context_window": info.get("model_context_window"),
            "plan": limits.get("plan_type"),
            "used_percent": primary.get("used_percent"),
            "resets_at": iso_utc(primary.get("resets_at")),
        }
    return {}


def claude_limit(home: Path, now: datetime) -> dict[str, Any]:
    found: dict[str, Any] = {}
    oldest = (now - timedelta(days=CLAUDE_LOG_DAYS)).timestamp()
    for path in (home / ".claude" / "projects").glob("*/*.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime < oldest or not st.st_size:
            continue
        with path.open("rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as log:
            at = log.rfind(b'"error":"rate_limit"')
            if at < 0:
                continue
            end = log.find(b"\n", at)
            line = log[log.rfind(b"\n", 0, at) + 1 : end if end > 0 else len(log)]
        try:
            row = json.loads(line)
        except ValueError:
            continue
        info = row.get("quotaLimits") or (row.get("apiErrorParams") or {}).get("rate_limit_info") or {}
        resets_at = iso_utc(info.get("resetsAt"))
        if _future(resets_at, now) and resets_at > found.get("resets_at", ""):
            found = {
                "client": "claude", "limit": info.get("rateLimitType", ""),
                "resets_at": resets_at, "hit_at": row.get("timestamp", ""),
            }
    return found


def relay_state(checkpoints: Optional[int], context_pct: Optional[int]) -> str:
    if checkpoints is None and context_pct is None:
        return "unknown"
    left = rrelay.RELAY_COMPACTION_THRESHOLD - (checkpoints or 0)
    if left <= 0 or (left == 1 and (context_pct or 0) >= RELAY_CONTEXT_PCT):
        return "RELAY_REQUIRED"
    return "RELAY_DRAIN" if left == 1 and (context_pct or 0) >= DRAIN_CONTEXT_PCT else "OK"


def session_metrics(
    host: Host, env: dict[str, str], owner_id: str, window: int, now: datetime, compactions: Optional[int] = None,
) -> dict[str, Any]:
    session = antigravity_session(host.home, owner_id)
    if not session and env.get("CODEX_THREAD_ID"):
        session = codex_session(host.home, env["CODEX_THREAD_ID"])
    if compactions is not None:
        session = {**session, "checkpoints": compactions}
    tokens = session.get("context_tokens")
    window = session.get("context_window") or window
    pct = round(100 * tokens / window) if tokens else None
    started = rrelay.parse_iso_utc(str(session.get("started_at") or ""))
    checkpoints = session.get("checkpoints")
    return {
        **session, "checkpoints": checkpoints, "context_window": window,
        "context_pct": pct, "relay": relay_state(checkpoints, pct),
        "age_h": round((now - started).total_seconds() / 3600, 1) if started else None,
    }


def session_line(session: dict[str, Any]) -> str:
    if session["relay"] == "unknown":
        return "session=unknown"
    tokens, pct = session.get("context_tokens"), session["context_pct"]
    context = f"{pct}% ({tokens // 1000}k/{session['context_window'] // 1000}k)" if tokens else "unknown"
    return f"compactions={session['checkpoints']} context={context} age_h={session['age_h']} relay={session['relay']}"


# --- Host ----------------------------------------------------------------------------------


def memory(host: Host) -> dict[str, Any]:
    available = re.search(r"^MemAvailable:\s+(\d+) kB", _read(host.proc / "meminfo"), re.MULTILINE)
    psi = re.search(r"^some avg10=([\d.]+) avg60=([\d.]+)", _read(host.proc / "pressure" / "memory"), re.MULTILINE)
    return {
        "available_mib": int(available.group(1)) // 1024 if available else None,
        "psi_some_avg10": float(psi.group(1)) if psi else None,
        "psi_some_avg60": float(psi.group(2)) if psi else None,
    }


def heavy_lock(deps: Any, host: Host, lock: Path) -> dict[str, Any]:
    lock = lock.resolve()
    meta = dict(line.split("=", 1) for line in _read(lock.with_name(lock.name + ".meta")).splitlines() if "=" in line)
    res: dict[str, Any] = {
        "path": str(lock), "held": False, "stale": bool(meta), "pid": None, "age_s": None, "cmd": "",
        "detail": f"pid {meta.get('pid')} left its .meta file; the lock is free" if meta else "",
    }
    try:
        inode = str(lock.stat().st_ino)
    except OSError:
        return res
    rows = [line.split() for line in _read(host.proc / "locks").splitlines()]
    if not any(len(row) > 5 and row[1] == "FLOCK" and row[5].rsplit(":", 1)[-1] == inode for row in rows):
        return res
    holders = [
        int(process.name)
        for process in host.processes()
        if any(target == str(lock) and "lock:" in _read(process / "fdinfo" / fd) for fd, target in host.open_files(process))
    ]
    if not holders:
        return res
    owner = int(meta.get("pid") or 0)
    pid = owner if owner in holders else min(holders)
    rc, out, _ = deps.run(["ps", "-o", "etimes=,args=", "-p", str(pid)], 10)
    age, _, cmd = (out if rc == 0 else "").strip().partition(" ")
    stale = bool(owner) and owner not in holders
    res.update(
        held=True, stale=stale, pid=pid, age_s=int(age or 0),
        cmd=meta.get("cmd", "") if pid == owner else cmd.strip()[:160],
        detail=f"pid {owner} took it and ended; pid {pid} ({cmd.strip()[:80]}) still holds it" if stale else "",
    )
    return res


def disks(host: Host) -> list[dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for path in (Path("/"), *host.tmp_dirs):
        try:
            total, _, free = host.disk_usage(path)
        except OSError:
            continue
        out.setdefault(
            total,
            {
                "path": str(path), "free_mib": free >> 20,
                "free_pct": round(100 * free / max(total, 1)),
                "min_free_pct": 100 - MAX_TMP_USED_PCT if path == Path("/tmp") else MIN_DISK_FREE_PCT,
            },
        )
    return list(out.values())


def _size_mib(deps: Any, path: Path) -> Optional[int]:
    rc, out, _ = deps.run(["du", "-s", "--block-size=1M", str(path)], 60)
    size = out.split(None, 1)[0] if out.strip() else ""
    return int(size) if rc == 0 and size.isdigit() else None


def cargo_targets(deps: Any, host: Host, repo: Optional[Path]) -> list[dict[str, Any]]:
    found = []
    roots = [host.home / "src", host.home / "projects", *([repo.parent] if repo else [])]
    for root in dict.fromkeys(roots):
        if not root.is_dir():
            continue
        for tag in sorted(root.glob("*/target/CACHEDIR.TAG")):
            size = _size_mib(deps, tag.parent)
            if size is not None and size > LARGE_TARGET_MIB:
                found.append({"path": str(tag.parent), "mib": size})
    return found


# --- Work ----------------------------------------------------------------------------------


def _tooling(node: dict[str, Any], ignore: tuple[str, ...]) -> bool:
    paths = [str(p).rstrip("/") for p in node.get("paths") or []]
    if not paths:
        return bool(TOOLING_WORDS.intersection(re.split(r"[^a-z0-9]+", f"{node.get('node')} {node.get('epic')}".lower())))
    return not any(all(rconfig.is_product_path(p, ignore + TOOLING_ROOTS) for p in (path, path + "/")) for path in paths)


def work_alerts(
    host: Host, cfg: rconfig.TowerConfig, read_text: rconfig.ReadText, prs: dict[str, Any], now: datetime,
) -> list[tuple[str, str]]:
    data, _ = rqueue._load_queue_raw(read_text, cfg.control_dir / rqueue.QUEUE_FILENAME)
    nodes = [n for n in (data or {}).get("nodes", []) if isinstance(n, dict)]
    by_id = {n.get("id"): n for n in nodes}
    alerts: list[tuple[str, str]] = []

    running = [n for n in nodes if n.get("status") == "RUNNING"]
    for node in running:
        why = ""
        rc, pid, log = node.get("lane_rc"), node.get("pid"), node.get("log_path")
        idle_min = int((now.timestamp() - _mtime(Path(log))) / 60) if log else 0
        if not _future(node.get("lease_until"), now):
            why = f"lease expired at {node.get('lease_until')}"
        elif rc:
            why = f"worker ended with rc={rc}, log {log}"
        elif rc is None and pid and not host.pid_alive(pid):
            why = f"pid {pid} is gone, log {log or 'unknown'}"
        elif rc is None and log and idle_min > LOG_STALE_MIN:
            why = f"no output for {idle_min} min in {log}" if _mtime(Path(log)) else f"no log at {log}"
        if why:
            alerts.append(("STUCK_LANE", f"{node.get('id')}: {why}"))

    for pr in prs.get("prs", []):
        since = rrelay.parse_iso_utc(pr.get("green_since", ""))
        if since and (idle := int((now - since).total_seconds() / 60)) > PR_GREEN_IDLE_MIN:
            alerts.append(("PR_GREEN_IDLE", f"#{pr['number']} {pr['branch']} green for {idle} min, merge state {pr['merge_state']}"))

    ready = [
        n for n in nodes
        if n.get("kind") == "task" and n.get("status") == "READY"
        and rqueue._deps_satisfied(n, by_id) and not rqueue.waits_until(n, now)
    ]
    if ready and not running and not prs.get("active_ci_lead"):
        checked = "no PR in CI" if prs.get("available") else "open PRs not checked"
        alerts.append(("IDLE_WITH_READY_WORK", f"{len(ready)} READY, 0 RUNNING, {checked}; next {min(ready, key=rqueue._node_sort_key)['id']}"))

    lanes: dict[str, dict[str, Any]] = {}
    for line in reversed((read_text(cfg.control_dir / rconfig.LANES_FILENAME) or "").splitlines()):
        try:
            lane = json.loads(line)
            name = str(lane["node"])
        except (ValueError, KeyError, TypeError):
            continue
        if lane.get("status") == "QUOTA_HIT" and _future(lane.get("not_before"), now):
            alerts.append(("QUOTA_HIT", f"{name} was cut, resets at {lane['not_before']}"))
        if lane.get("status") != "QUOTA_HIT" and not name.startswith("review:") and len(lanes) < LANE_WINDOW:
            lanes.setdefault(name, by_id.get(name, lane))
    tooling = [name for name, lane in lanes.items() if _tooling(lane, cfg.product_ignore_prefixes)]
    product = [n["id"] for n in ready if not _tooling(n, cfg.product_ignore_prefixes)]
    if product and len(tooling) / LANE_WINDOW > TOOLING_SHARE:
        alerts.append(("TOOLING_DRIFT", f"{', '.join(tooling)}; product waiting: {product[0]}"))
    return alerts


# --- Report --------------------------------------------------------------------------------


def collect(
    deps: Any, host: Host, cfg: rconfig.TowerConfig, *, env: dict[str, str], owner_id: str, prs: dict[str, Any],
    compactions: Optional[int] = None, context_window: Optional[int] = None, deep: bool = False,
) -> dict[str, Any]:
    now = deps.now()
    lease = rrelay.read_lease(deps.read_text, cfg.control_dir / rrelay.LEASE_FILENAME) or {}
    owner = owner_id or str(lease.get("owner_id") or "") or rrelay.resolve_caller_id("", env)
    session = session_metrics(host, env, owner, context_window or cfg.context_window, now, compactions)
    claude, codex = claude_limit(host.home, now), codex_session(host.home)
    mem, lock, disk = memory(host), heavy_lock(deps, host, cfg.lock_path), disks(host)
    alerts: list[tuple[str, str]] = []

    if cfg.source == "missing" or cfg.error:
        alerts.append(("TOWER_CONFIG_MISSING", cfg.error or f"nothing found for {cfg.repo}"))
    if session["relay"].startswith("RELAY_"):
        alerts.append((session["relay"], f"{session['checkpoints']} compactions, context at {session['context_pct']}%"))
    if claude:
        alerts.append(("QUOTA_HIT", f"claude {claude['limit']} limit, resets at {claude['resets_at']}"))
    if (codex.get("used_percent") or 0) >= QUOTA_MAX_PCT and _future(codex.get("resets_at"), now):
        alerts.append(("QUOTA_HIT", f"codex {codex['plan']} plan at {codex['used_percent']}%, resets at {codex['resets_at']}"))
    alerts += work_alerts(host, cfg, deps.read_text, prs, now)
    if (mem["available_mib"] is not None and mem["available_mib"] < MIN_AVAILABLE_MIB) or (mem["psi_some_avg10"] or 0) >= MAX_PSI_AVG10:
        alerts.append(("MEM_PRESSURE", f"MemAvailable={mem['available_mib']} MiB, PSI some avg10={mem['psi_some_avg10']}"))
    if lock["stale"]:
        alerts.append(("LOCK_STALE", f"{lock['path']}: {lock['detail']}"))
    for d in disk:
        if d["free_pct"] < d["min_free_pct"]:
            alerts.append(("DISK_PRESSURE", f"{d['path']} {d['free_pct']}% free ({d['free_mib']} MiB)"))

    res: dict[str, Any] = {
        "utc": rrelay.format_utc(now), "config": cfg.source, "session": session,
        "quota": {"claude": claude or "no active limit found", "codex": codex or "unknown", "gemini": "unknown"},
        "memory": mem, "heavy_lock": lock, "disk": disk,
    }
    if deep:
        res["folders"] = {str(path): _size_mib(deps, path) for path in (host.cache, host.backups) if path.is_dir()}
        res["targets"] = cargo_targets(deps, host, cfg.repo)
        alerts += [("TARGET_LARGE", f"{t['path']} {t['mib'] // 1024} GiB") for t in res["targets"]]
    order = list(ALERTS)
    res["alerts"] = [
        {"code": code, "detail": detail, "action": ALERTS[code][1]}
        for code, detail in sorted(alerts, key=lambda a: order.index(a[0]))
    ]
    return res


def summary_line(health: dict[str, Any]) -> str:
    codes = dict.fromkeys(a["code"] for a in health["alerts"])
    return f"HEALTH: {', '.join(codes) or 'OK'} | {session_line(health['session'])}" + (" (ronove doctor)" if codes else "")


def print_report(health: dict[str, Any]) -> None:
    mem, lock, quota = health["memory"], health["heavy_lock"], health["quota"]
    codex = quota["codex"]
    codex_str = (
        f"{codex['used_percent']}% used of {codex['plan']}, as of {codex['as_of'][:10]}"
        if isinstance(codex, dict) and codex.get("used_percent") is not None
        else "unknown"
    )
    print(f"DOCTOR {health['utc']} config={health['config']}")
    print(f"SESSION: {session_line(health['session'])}")
    print(
        "QUOTA: claude="
        + (f"limit until {quota['claude']['resets_at']}" if isinstance(quota["claude"], dict) else quota["claude"])
        + f" codex={codex_str} gemini={quota['gemini']}"
    )
    print(f"MEMORY: available={mem['available_mib']} MiB psi_some_avg10={mem['psi_some_avg10']} avg60={mem['psi_some_avg60']}")
    print("HEAVY_LOCK: " + (f"held by pid {lock['pid']} for {lock['age_s']} s: {lock['cmd']}" if lock["held"] else "free"))
    print("DISK: " + " ".join(f"{d['path']}={d['free_pct']}% free" for d in health["disk"]))
    if health.get("folders"):
        print("FOLDERS: " + " ".join(f"{path}={mib} MiB" for path, mib in health["folders"].items()))
    for code in dict.fromkeys(a["code"] for a in health["alerts"]):
        for alert in health["alerts"]:
            if alert["code"] == code:
                print(f"{code}: {alert['detail']}")
        print(f"  -> {ALERTS[code][1]}")
    if not health["alerts"]:
        print("ALERTS: none")


# --- Cleanup -------------------------------------------------------------------------------


def _in_use(host: Host, paths: list[Path]) -> set[Path]:
    used: set[Path] = set()
    for process in host.processes():
        text = "\0".join([
            _read(process / "maps"), _read(process / "cmdline"), _read(process / "environ"),
            os.path.realpath(process / "cwd"), *(target for _, target in host.open_files(process)),
        ])
        used |= {path for path in paths if str(path) in text}
    return used


def _tree(path: Path) -> list[tuple[Path, float, int]]:
    out = []
    for item in [path, *path.rglob("*")] if path.is_dir() else [path]:
        try:
            info = item.lstat()
        except OSError:
            continue
        out.append((item, info.st_mtime, info.st_size))
    return out


def _orphan_temps(host: Host, now: float) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    found = [
        p for root in host.tmp_dirs for pattern in TEMP_PATTERNS for p in sorted(root.glob(pattern))
        if not p.is_symlink() and p.lstat().st_uid == os.getuid()
    ]
    used = _in_use(host, found)
    mounts = [line.split()[4] for line in _read(host.proc / "self" / "mountinfo").splitlines() if len(line.split()) > 4]
    items, kept, suggest = [], [], []
    for path in found:
        named_pid = re.search(r"-(\d+)(?:\.tmp)?$", path.name)
        inner = [m for m in mounts if m == str(path) or m.startswith(f"{path}/")]
        if path in used or (named_pid and host.pid_alive(int(named_pid.group(1)))):
            kept.append(f"{path}: in use")
        elif inner:
            kept.append(f"{path}: {len(inner)} mount inside")
            suggest += [f"fusermount3 -u {mount}  # then gc can delete {path}" for mount in inner]
        else:
            tree = _tree(path)
            if any(item.suffix == ".lock" for item, _, _ in tree):
                kept.append(f"{path}: lock files")
            elif not tree or now - max(mtime for _, mtime, _ in tree) < TEMP_MIN_AGE_H * 3600:
                kept.append(f"{path}: changed less than {TEMP_MIN_AGE_H} h ago")
            else:
                items.append({"path": str(path), "bytes": sum(size for _, _, size in tree), "why": "orphan temporary"})
    return items, kept, suggest


def _old_bundles(deps: Any, host: Host, cutoff: float) -> tuple[list[dict[str, Any]], list[str]]:
    items = [
        {"path": str(p), "bytes": p.stat().st_size, "why": "old job bundle"}
        for p in sorted(host.cache.glob("*.tgz")) if _mtime(p) < cutoff
    ]
    kept: list[str] = []
    for folder in sorted({*host.cache.glob("*/snapshots"), *host.cache.glob("*/*/snapshots")}):
        old = [p for p in sorted(folder.glob("*.bundle")) if _mtime(p) < cutoff]
        mirror = next(iter(sorted(folder.parent.glob("*.git"))), None)
        git = ["git", f"--git-dir={mirror}"]
        mirrored: dict[Path, list[str]] = {}
        for bundle in old if mirror else []:
            rc, out, _ = deps.run([*git, "bundle", "list-heads", str(bundle)], 30)
            heads = [line.split()[0] for line in out.splitlines()] if rc == 0 else []
            if heads and all(deps.run([*git, "cat-file", "-e", f"{sha}^{{commit}}"], 10)[0] == 0 for sha in heads):
                mirrored[bundle] = heads
        shas = sorted({sha for heads in mirrored.values() for sha in heads})
        if shas and deps.run([*git, "rev-list", "--objects", "--quiet", *shas], 300)[0] != 0:
            mirrored.clear()
        items += [{"path": str(p), "bytes": p.stat().st_size, "why": "old snapshot, its commits are in the mirror"} for p in mirrored]
        if len(old) > len(mirrored):
            kept.append(f"{folder}: {len(old) - len(mirrored)} old bundles hold commits not in a healthy mirror")
    return items, kept


def _finished_branches(deps: Any, repo: Path) -> list[str]:
    git = ["git", "-C", str(repo)]
    _, merged, _ = deps.run([*git, "for-each-ref", "--merged=origin/main", "--format=%(refname:short)", "refs/heads"], 20)
    _, tracked, _ = deps.run([*git, "for-each-ref", "--format=%(refname:short) %(upstream:track)", "refs/heads"], 20)
    done = {line.split()[0]: ("-D", "remote branch gone (squash-merged)") for line in tracked.splitlines() if line.endswith(" [gone]")}
    done.update({branch: ("-d", "merged into origin/main") for branch in merged.split()})
    done.pop("main", None)
    done.pop("master", None)
    rc, out, _ = deps.run([*git, "worktree", "list", "--porcelain"], 20)
    trees = [dict(line.partition(" ")[::2] for line in block.splitlines()) for block in out.strip().split("\n\n")] if rc == 0 and out.strip() else []
    commands = []
    for index, tree in enumerate(trees):
        branch = tree.get("branch", "").removeprefix("refs/heads/")
        if index == 0 or branch not in done:
            done.pop(branch, None)
            continue
        st_rc, st_out, _ = deps.run(["git", "-C", tree["worktree"], "status", "--porcelain"], 20)
        if st_rc != 0 or st_out.strip():
            done.pop(branch)
            continue
        commands.append(f"git -C {repo} worktree remove {tree['worktree']}  # {_size_mib(deps, Path(tree['worktree']))} MiB, {branch}: {done[branch][1]}")
    return commands + [f"git -C {repo} branch {flag} {branch}  # {why}" for branch, (flag, why) in sorted(done.items())]


def run_gc(deps: Any, host: Host, repo: Optional[Path], *, execute: bool, keep_backups: int, max_age_days: int) -> dict[str, Any]:
    now = deps.now().timestamp()
    backups = sorted(p for p in host.backups.glob("*") if INSTALLER_BACKUP.fullmatch(p.name)) if host.backups.is_dir() else []
    items = [
        {"path": str(p), "bytes": sum(size for _, _, size in _tree(p)), "why": f"installer backup beyond the last {keep_backups}"}
        for p in backups[: max(0, len(backups) - keep_backups)]
    ]
    temps, kept, suggest = _orphan_temps(host, now)
    bundles, unmirrored = _old_bundles(deps, host, now - max_age_days * 86400)
    items += temps + bundles
    suggest += [f"cargo clean --manifest-path {Path(t['path']).parent / 'Cargo.toml'}  # {t['mib'] // 1024} GiB" for t in cargo_targets(deps, host, repo)]
    res = {
        "cmd": "gc", "execute": execute, "items": items, "bytes": sum(i["bytes"] for i in items),
        "kept": kept + unmirrored, "suggest": suggest + (_finished_branches(deps, repo) if repo else []), "errors": [],
    }
    for item in items if execute else []:
        path = Path(item["path"])
        try:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        except OSError as exc:
            res["errors"].append(f"{path}: {exc}")
    res["ok"] = not res["errors"]
    return res


def print_gc(res: dict[str, Any]) -> None:
    for item in res["items"]:
        print(f"{'DELETED' if res['execute'] else 'DELETE'} {item['path']} ({item['why']})")
    for note in res["kept"]:
        print(f"KEEP {note}")
    for command in res["suggest"]:
        print(f"SUGGEST {command}")
    for error in res["errors"]:
        print(f"ERROR {error}")
    print(
        f"{'GC_DONE' if res['execute'] else 'GC_PLAN'} items={len(res['items'])} mib={res['bytes'] >> 20}"
        + ("" if res["execute"] or not res["items"] else " (repeat with --execute to delete)")
    )
