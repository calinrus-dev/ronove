#!/usr/bin/env python3
"""Unified Ronove CLI: init, doctor, gc, handoff, relay, queue, scope-check, merge, and wrappers."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Optional

from . import check_text as rcheck_text
from . import config as rconfig
from . import health as rhealth
from . import init_project as rinit
from . import pr_context as rpr_context
from . import queue as rqueue
from . import relay as rrelay

MAIN_FREEZE_FILENAME = "MAIN_FREEZE.json"
SQUAD_BOARD_FILENAME = "SQUAD_BOARD.md"
ACTIVE_CHECK_STATES = frozenset({"IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED", "WAITING"})
READ_COMMANDS = frozenset({"status", "doctor", "gc", "handoff", "init", "check-text", "pr-context"})


@dataclass
class Deps:
    run: Callable[[list[str], int], tuple[int, str, str]]
    now: Callable[[], datetime]
    read_text: Callable[[Path], Optional[str]]
    write_text: Callable[[Path, str], None]
    unlink: Optional[Callable[[Path], bool]] = None
    http_post: Optional[rrelay.HttpPostFn] = None
    sleep: Callable[[float], None] = time.sleep
    env: Optional[dict[str, str]] = None
    host: rhealth.Host = field(default_factory=rhealth.Host)


def _default_run(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(cmd[:3])}"


def _default_read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _default_write(path: Path, content: str) -> None:
    rrelay.write_atomic_fs(path, content, encoding="utf-8")


def _default_unlink(path: Path) -> bool:
    if path.exists():
        path.unlink()
        return True
    return False


def default_deps() -> Deps:
    return Deps(_default_run, lambda: datetime.now(timezone.utc), _default_read, _default_write, _default_unlink)


# --- GitHub helpers ------------------------------------------------------------------------


def _offline_prs() -> dict[str, Any]:
    return {"available": False, "total": 0, "active_ci_lead": [], "prs": []}


def _offline_main_ci() -> dict[str, Any]:
    return {"available": False, "status": "offline", "conclusion": "offline"}


def _green_since(pr: dict[str, Any], rollup: list[Any]) -> str:
    done = [
        c.get("completedAt") or c.get("startedAt") or ""
        for c in rollup
        if isinstance(c, dict)
        and str(c.get("conclusion") or c.get("state") or "").upper() in ("SUCCESS", "SKIPPED", "NEUTRAL")
    ]
    return max(done) if done and len(done) == len(rollup) and not pr.get("isDraft") else ""


def fetch_open_prs(deps: Deps, gh_repo: str) -> dict[str, Any]:
    rc, out, err = deps.run(
        [
            "gh", "pr", "list", "-R", gh_repo, "--state", "open", "--limit", "100", "--json",
            "number,title,headRefName,headRefOid,createdAt,isDraft,mergeable,mergeStateStatus,statusCheckRollup",
        ],
        20,
    )
    if rc != 0:
        return {"available": False, "error": err.strip() or "gh pr list failed", "total": 0, "active_ci_lead": [], "prs": []}
    try:
        prs = json.loads(out or "[]")
    except json.JSONDecodeError as exc:
        return {"available": False, "error": str(exc), "total": 0, "active_ci_lead": [], "prs": []}
    active_ci_lead: list[int] = []
    items: list[dict[str, Any]] = []
    for pr in sorted(prs, key=lambda x: int(x.get("number", 0))):
        num = int(pr.get("number", 0))
        rollup = pr.get("statusCheckRollup") or []
        ci_active = any(
            str(c.get("status", "")).upper() in ACTIVE_CHECK_STATES
            or str(c.get("state", "")).upper() in ACTIVE_CHECK_STATES
            for c in rollup if isinstance(c, dict)
        )
        if ci_active:
            active_ci_lead.append(num)
        items.append({
            "number": num, "branch": str(pr.get("headRefName", "")), "title": str(pr.get("title", "")),
            "head_oid": str(pr.get("headRefOid", "")), "ci_active": ci_active,
            "mergeable": str(pr.get("mergeable", "")), "merge_state": str(pr.get("mergeStateStatus", "")),
            "checks_total": len(rollup), "green_since": _green_since(pr, rollup),
        })
    return {"available": True, "total": len(items), "active_ci_lead": active_ci_lead, "prs": items}


def fetch_main_ci(deps: Deps, gh_repo: str) -> dict[str, Any]:
    rc, out, err = deps.run(
        ["gh", "run", "list", "-R", gh_repo, "--branch", "main", "--limit", "1", "--json", "status,conclusion,headSha,name"],
        20,
    )
    if rc != 0:
        return {"available": False, "status": "unknown", "conclusion": "unknown", "error": err.strip()}
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError:
        return {"available": False, "status": "unknown", "conclusion": "unknown"}
    if not rows:
        return {"available": True, "status": "none", "conclusion": "none"}
    row = rows[0]
    return {
        "available": True, "status": str(row.get("status") or ""),
        "conclusion": str(row.get("conclusion") or ""), "sha": str(row.get("headSha") or "")[:8],
        "workflow": str(row.get("name") or ""),
    }


# --- Audit, freeze-main, merge -------------------------------------------------------------


def _sha_matches(head_oid: str, token: str) -> bool:
    return len(token) >= 7 and head_oid.lower().startswith(token.lower())


def check_audit(board_text: str, head_oid: str) -> tuple[bool, str]:
    exact = re.compile(r"\bAUDIT\s+branch=(\S+)\s+sha=([0-9a-fA-F]{7,40})\s+verdict=(PASS|FAIL)\s+P0=(\d+)\s+P1=(\d+)\b")
    found = None
    for line in board_text.splitlines():
        m = exact.search(line)
        if m and _sha_matches(head_oid, m.group(2)):
            ok = m.group(3) == "PASS" and int(m.group(4)) == 0 and int(m.group(5)) == 0
            found = (ok, f"AUDIT {m.group(1)}@{m.group(2)} verdict={m.group(3)} P0={m.group(4)} P1={m.group(5)}")
    return found if found is not None else (False, f"no PASS (P0=0 P1=0) audit entry matching {head_oid[:12]}")


def check_milestone_audit(board_text: str, milestone: str) -> tuple[bool, str]:
    ms_re = re.compile(r"\bAUDIT-MILESTONE\s+milestone=(\S+)\s+sha=([0-9a-fA-F]{7,40})\s+verdict=(PASS|FAIL)\s+P0=(\d+)\s+P1=(\d+)\b")
    found = None
    for line in board_text.splitlines():
        m = ms_re.search(line)
        if m and m.group(1) == milestone:
            ok = m.group(3) == "PASS" and int(m.group(4)) == 0 and int(m.group(5)) == 0
            found = (ok, f"AUDIT-MILESTONE {m.group(1)}@{m.group(2)[:12]} verdict={m.group(3)} P0={m.group(4)} P1={m.group(5)}")
    return found if found is not None else (False, f"no PASS (P0=0 P1=0) AUDIT-MILESTONE for {milestone}")


def read_main_freeze(deps: Deps, control_dir: Path) -> dict[str, Any]:
    path = control_dir / MAIN_FREEZE_FILENAME
    raw = deps.read_text(path)
    if raw is None:
        return {"active": False, "release": "", "reason": "", "path": str(path)}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {"active": True, "release": str(data.get("release", "")), "reason": str(data.get("reason", "")), "path": str(path)}
    except json.JSONDecodeError:
        pass
    return {"active": True, "release": "", "reason": rrelay.to_ascii(raw.strip()[:160]), "path": str(path)}


def evaluate_merge(
    deps: Deps,
    pr_number: int,
    gh_repo: str,
    control_dir: Path,
    *,
    require_audit: bool,
    require_milestone: str,
    require_check: str,
) -> dict[str, Any]:
    rc, out, err = deps.run(
        [
            "gh", "pr", "view", str(pr_number), "-R", gh_repo, "--json",
            "number,state,title,headRefName,headRefOid,isDraft,mergeable,mergeStateStatus,statusCheckRollup",
        ],
        20,
    )
    if rc != 0:
        return {"ok": False, "pr": pr_number, "failures": [{"gate": "GH_PR_VIEW_FAILED", "detail": err.strip() or "gh pr view failed"}]}
    try:
        pr = json.loads(out)
    except json.JSONDecodeError as exc:
        return {"ok": False, "pr": pr_number, "failures": [{"gate": "GH_PR_JSON_INVALID", "detail": str(exc)}]}

    failures: list[dict[str, str]] = []
    state = str(pr.get("state", "")).upper()
    mergeable = str(pr.get("mergeable", "")).upper()
    merge_state = str(pr.get("mergeStateStatus", "")).upper()
    head_oid = str(pr.get("headRefOid", ""))
    branch = str(pr.get("headRefName", ""))
    rollup = pr.get("statusCheckRollup") or []

    if state != "OPEN":
        failures.append({"gate": "PR_NOT_OPEN", "detail": f"state={state}"})
    if pr.get("isDraft"):
        failures.append({"gate": "PR_IS_DRAFT", "detail": "PR is still a draft"})
    if mergeable != "MERGEABLE":
        failures.append({"gate": "NOT_MERGEABLE", "detail": f"mergeable={mergeable}"})
    if merge_state not in ("CLEAN", "HAS_HOOKS"):
        failures.append({"gate": "MERGE_STATE_NOT_CLEAN", "detail": f"mergeStateStatus={merge_state}"})

    bad_checks = [
        f"{c.get('name') or c.get('context')}={c.get('conclusion') or c.get('state') or c.get('status')}"
        for c in rollup
        if isinstance(c, dict)
        and str(c.get("conclusion") or c.get("state") or "").upper() not in ("SUCCESS", "SKIPPED", "NEUTRAL")
    ]
    if not rollup:
        failures.append({"gate": "NO_CHECKS", "detail": "statusCheckRollup is empty"})
    elif bad_checks:
        failures.append({"gate": "CHECKS_NOT_GREEN", "detail": ", ".join(bad_checks[:8])})

    if require_check:
        names = {str(c.get("name") or c.get("context") or "") for c in rollup if isinstance(c, dict)}
        if require_check not in names:
            failures.append({"gate": "REQUIRED_CHECK_MISSING", "detail": f"missing check {require_check!r}"})

    freeze = read_main_freeze(deps, control_dir)
    if freeze["active"]:
        failures.append({"gate": "MAIN_FROZEN", "detail": f"release={freeze['release']} reason={freeze['reason']}"})

    board_text = deps.read_text(control_dir / SQUAD_BOARD_FILENAME) or ""
    if require_audit:
        ok_a, det_a = check_audit(board_text, head_oid)
        if not ok_a:
            failures.append({"gate": "AUDIT_MISSING_OR_FAIL", "detail": det_a})
    if require_milestone:
        ok_m, det_m = check_milestone_audit(board_text, require_milestone)
        if not ok_m:
            failures.append({"gate": "MILESTONE_AUDIT_MISSING", "detail": det_m})

    return {
        "ok": not failures, "pr": pr_number, "branch": branch, "head_oid": head_oid,
        "checks_total": len(rollup), "failures": failures,
    }


# --- Universal handoff and state -----------------------------------------------------------


def build_state_markdown(
    deps: Deps, cfg: rconfig.TowerConfig, offline: bool, session: Optional[dict[str, Any]] = None, goal: str = "",
) -> tuple[str, str]:
    """Build deterministic, verified, secret-redacted STATE.md / HANDOFF.md from disk and git."""
    now = deps.now()
    repo, gh_repo, ct = cfg.repo, cfg.gh_repo, cfg.control_dir
    rc_br, out_br, _ = deps.run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], 10)
    branch = out_br.strip() if rc_br == 0 and out_br.strip() else "unknown"
    rc_hd, out_hd, _ = deps.run(["git", "-C", str(repo), "rev-parse", "--short=8", "HEAD"], 10)
    head_sha = out_hd.strip() if rc_hd == 0 and out_hd.strip() else "unknown"
    rc_mn, out_mn, _ = deps.run(["git", "-C", str(repo), "rev-parse", "--short=8", "origin/main"], 10)
    main_sha = out_mn.strip() if rc_mn == 0 and out_mn.strip() else head_sha
    rc_st, out_st, _ = deps.run(["git", "-C", str(repo), "status", "--porcelain"], 10)
    dirty_lines = [ln for ln in (out_st.splitlines() if rc_st == 0 else []) if ln.strip()]
    rc_lg, out_lg, _ = deps.run(["git", "-C", str(repo), "log", "-n", "5", "--oneline"], 10)
    recent_commits = [ln for ln in (out_lg.splitlines() if rc_lg == 0 else []) if ln.strip()]

    prs = _offline_prs() if (offline or not gh_repo) else fetch_open_prs(deps, gh_repo)
    ci = _offline_main_ci() if (offline or not gh_repo) else fetch_main_ci(deps, gh_repo)

    lines = [
        f"# {cfg.title} - Live State & Handoff (`STATE.md`)",
        "",
        f"- Generated (UTC): `{rrelay.format_utc(now)}`",
        f"- Repo: `{gh_repo or cfg.repo_name}` | Path: `{repo}`",
        f"- Branch: `{branch}` (`HEAD={head_sha}`, `origin/main={main_sha}`, dirty_files=`{len(dirty_lines)}`)",
        f"- Main CI: `{ci.get('status', 'n/a')} / {ci.get('conclusion', 'n/a')}` | Open PRs: `{prs.get('total', 0)}`",
    ]
    if goal:
        lines.append(f"- Goal: {goal.strip()}")
    if session:
        lines.append(f"- Session: `{rhealth.session_line(session)}`")
    for pr in prs.get("prs", []):
        lines.append(f"  - PR #{pr['number']} `{pr['branch']}` merge={pr['mergeable']}/{pr['merge_state']}")

    if dirty_lines:
        lines.extend(["", "## Working Tree Changes", ""])
        lines.extend(f"- `{ln}`" for ln in dirty_lines[:20])
        if len(dirty_lines) > 20:
            lines.append(f"- ... ({len(dirty_lines) - 20} more)")

    if recent_commits:
        lines.extend(["", "## Recent Commits", ""])
        lines.extend(f"- `{c}`" for c in recent_commits)

    qdata, _ = rqueue._load_queue_raw(deps.read_text, ct / rqueue.QUEUE_FILENAME)
    if qdata:
        nodes = [n for n in qdata.get("nodes", []) if isinstance(n, dict)]
        counts: dict[str, int] = {}
        for n in nodes:
            st = str(n.get("status", "UNKNOWN"))
            counts[st] = counts.get(st, 0) + 1
        lines.extend(["", "## 1. Work Queue (`QUEUE.json`)", ""])
        lines.append("- Counts: " + ", ".join(f"`{k}={v}`" for k, v in sorted(counts.items())))
        for n in nodes:
            if n.get("status") == "RUNNING":
                lines.append(f"- RUNNING `{n['id']}` lane=`{n.get('owner_lane')}` lease=`{n.get('lease_until')}` pid=`{n.get('pid')}`")
        ready = [n for n in nodes if n.get("kind") == "task" and n.get("status") == "READY"]
        for n in sorted(ready, key=rqueue._node_sort_key)[:6]:
            lines.append(f"- READY `{n['id']}` (prio={n.get('priority')}, effort={n.get('effort')}): {n.get('title', '')}")

    # DECISIONS.md is copied in full and never truncated.
    decisions = (deps.read_text(ct / rrelay.DECISIONS_FILENAME) or "").strip()
    if decisions:
        lines.extend(["", "## 2. Owner Decisions (`DECISIONS.md`, append-only)", ""])
        lines.extend(decisions.splitlines())

    lanes_raw = [ln for ln in (deps.read_text(ct / rconfig.LANES_FILENAME) or "").splitlines() if ln.strip()]
    if lanes_raw:
        lines.extend(["", "## 3. Recent Lanes (`LANES.jsonl`)", ""])
        lines.extend(f"- `{ln}`" for ln in lanes_raw[-8:])

    wf = (deps.read_text(ct / "WORKFLOW.md") or "").strip()
    if wf:
        lines.extend(["", "## 4. Workflow Rules (`WORKFLOW.md`)", ""])
        lines.extend(wf.splitlines())

    return rrelay.to_ascii(rrelay.redact_secrets("\n".join(lines).rstrip() + "\n")), main_sha


def build_pasteable_handoff_prompt(state_md: str, cfg: rconfig.TowerConfig, state_path: Optional[Path]) -> str:
    """Wrap verified state in a self-contained prompt ready to paste into any new chat."""
    header = [
        "Continue this task in a fresh session without prior chat history.",
        f"Verify git status and open PRs in `{cfg.repo}` before editing.",
    ]
    if state_path:
        header.append(f"Full snapshot saved at: `{state_path}`.")
    header.append("")
    return "\n".join(header) + state_md


# --- Parser and dispatch -------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ronove", description="Ronove multi-agent orchestration, relay, and health CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_tower(p: argparse.ArgumentParser) -> None:
        p.add_argument("--repo", type=Path, default=None, help="repository path (default: current checkout)")
        p.add_argument("--gh-repo", default="", metavar="OWNER/NAME")
        p.add_argument("--config", type=Path, default=None, help="explicit TOWER.json path")

    def add_session(p: argparse.ArgumentParser) -> None:
        p.add_argument("--owner-id", default="")
        p.add_argument("--compactions", type=int, default=None)
        p.add_argument("--context-window", type=int, default=None, metavar="TOKENS")

    p_init = sub.add_parser("init", help="Initialize a Control Tower (.ronove/) in a git repository")
    p_init.add_argument("--repo", type=Path, default=None)
    p_init.add_argument("--gh-repo", default="")
    p_init.add_argument("--dir", dest="control_dir", type=Path, default=rconfig.DEFAULT_CONTROL_DIR)
    p_init.add_argument("--profile", choices=rconfig.PROFILES, default="local")
    p_init.add_argument("--max-local-lanes", type=int, default=2)
    p_init.add_argument("--default-loc-cap", type=int, default=600)
    p_init.add_argument("--context-window", type=int, default=rconfig.DEFAULT_CONTEXT_WINDOW)
    p_init.add_argument("--force", action="store_true", help="overwrite existing template files")
    p_init.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check session, quota, host, lock, and queue health")
    add_tower(p_doc)
    add_session(p_doc)
    p_doc.add_argument("--offline", action="store_true")
    p_doc.add_argument("--list", action="store_true", help="list all alert codes and actions")
    p_doc.add_argument("--json", action="store_true")

    p_gc = sub.add_parser("gc", help="Plan (or execute) safe cleanup of backups, temps, and mirrored bundles")
    add_tower(p_gc)
    gmode = p_gc.add_mutually_exclusive_group()
    gmode.add_argument("--dry-run", action="store_true")
    gmode.add_argument("--execute", action="store_true")
    p_gc.add_argument("--keep-backups", type=int, default=5)
    p_gc.add_argument("--max-age-days", type=int, default=7)
    p_gc.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Compact ground-truth summary (lease, health, CI, PRs)")
    add_tower(p_st)
    add_session(p_st)
    p_st.add_argument("--lease-path", type=Path, default=None)
    p_st.add_argument("--offline", action="store_true")
    p_st.add_argument("--json", action="store_true")

    p_ho = sub.add_parser("handoff", help="Generate verified, redacted handoff state and next-chat prompt")
    add_tower(p_ho)
    add_session(p_ho)
    p_ho.add_argument("--out", type=Path, default=None)
    p_ho.add_argument("--goal", default="", help="current goal to highlight in the handoff")
    p_ho.add_argument("--prompt", action="store_true", help="print pasteable next-chat prompt to stdout")
    p_ho.add_argument("--offline", action="store_true")
    p_ho.add_argument("--json", action="store_true")

    p_state = sub.add_parser("state", help="Write STATE.md and sync the durable mirror")
    add_tower(p_state)
    add_session(p_state)
    p_state.add_argument("--offline", action="store_true")
    p_state.add_argument("--json", action="store_true")

    p_cl = sub.add_parser("claim-lease", help="Claim, refresh, or release Control Tower leadership lease")
    add_tower(p_cl)
    p_cl.add_argument("--owner-id", default="")
    p_cl.add_argument("--lease-path", type=Path, default=None)
    p_cl.add_argument("--generation", type=int, default=None)
    p_cl.add_argument("--relay-token", default="")
    p_cl.add_argument("--bootstrap", action="store_true")
    p_cl.add_argument("--set-bootstrap-ready", action="store_true")
    p_cl.add_argument("--force", action="store_true")
    p_cl.add_argument("--json", action="store_true")

    p_rl = sub.add_parser("relay", help="Hand over a Control Tower atomically to Generation N+1")
    add_tower(p_rl)
    add_session(p_rl)
    p_rl.add_argument("--lease-path", type=Path, default=None)
    p_rl.add_argument("--handoff-out", type=Path, default=None)
    p_rl.add_argument("--backend", choices=rrelay.VALID_RELAY_BACKENDS, default="manual")
    p_rl.add_argument("--model", default=rrelay.DEFAULT_RELAY_MODEL)
    p_rl.add_argument("--timeout-s", type=int, default=rrelay.DEFAULT_RELAY_TIMEOUT_S)
    p_rl.add_argument("--poll-s", type=float, default=rrelay.DEFAULT_RELAY_POLL_S)
    p_rl.add_argument("--execute", action="store_true")
    p_rl.add_argument("--force", action="store_true")
    p_rl.add_argument("--offline", action="store_true")
    p_rl.add_argument("--archive-on-confirm", action="store_true")
    p_rl.add_argument("--title", default="")
    p_rl.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("scope-check", help="Check product LOC cap and consumer coverage of current diff")
    add_tower(p_sc)
    p_sc.add_argument("--base", default="origin/main")
    p_sc.add_argument("--loc-cap", type=int, default=None)
    p_sc.add_argument("--consumer", default="", metavar="PATH")
    p_sc.add_argument("--json", action="store_true")

    p_ra = sub.add_parser("record-audit", help="Record an exact-SHA review or milestone verdict in SQUAD_BOARD.md")
    add_tower(p_ra)
    tgt = p_ra.add_mutually_exclusive_group(required=True)
    tgt.add_argument("--branch", default="")
    tgt.add_argument("--milestone", default="")
    p_ra.add_argument("--sha", required=True)
    p_ra.add_argument("--verdict", choices=("PASS", "FAIL"), required=True)
    p_ra.add_argument("--p0", type=int, default=0)
    p_ra.add_argument("--p1", type=int, default=0)
    p_ra.add_argument("--notes", default="")
    p_ra.add_argument("--json", action="store_true")

    p_mg = sub.add_parser("merge", help="Check PR gates and optionally squash-merge with --match-head-commit")
    add_tower(p_mg)
    p_mg.add_argument("pr", type=int)
    p_mg.add_argument("--owner-id", default="")
    p_mg.add_argument("--lease-path", type=Path, default=None)
    p_mg.add_argument("--manual", action="store_true", help="skip lease check for manual use")
    p_mg.add_argument("--require-audit", action="store_true")
    p_mg.add_argument("--require-milestone", default="")
    p_mg.add_argument("--require-check", default="")
    p_mg.add_argument("--execute", action="store_true")
    p_mg.add_argument("--json", action="store_true")

    p_fm = sub.add_parser("freeze-main", help="Manage MAIN_FREEZE.json guard blocking merges during releases")
    add_tower(p_fm)
    p_fm.add_argument("--release", default="")
    p_fm.add_argument("--reason", default="Pending manual release verification and tag")
    p_fm.add_argument("--clear", action="store_true")
    p_fm.add_argument("--status", action="store_true")
    p_fm.add_argument("--json", action="store_true")

    rqueue.register_parser(sub)
    return ap


def _config_failure(args: argparse.Namespace, cfg: rconfig.TowerConfig) -> str:
    sub_cmd = getattr(args, "queue_cmd", "")
    if args.cmd in READ_COMMANDS or sub_cmd == "validate" or getattr(args, "status", False):
        return ""
    if cfg.error:
        return cfg.error
    if cfg.source == "missing" and getattr(args, "queue", None) is None:
        return f"no tower found from {cfg.repo}; run `ronove init` or pass `--repo PATH`"
    if args.cmd == "merge" and not cfg.gh_repo:
        return f"{cfg.repo} has no GitHub remote; set gh_repo in TOWER.json or pass --gh-repo"
    return ""


def run_cli(argv: Optional[list[str]] = None, deps: Optional[Deps] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Fast passthrough subcommands before argparse so their flags never collide.
    if raw_argv and raw_argv[0] == "check-text":
        return rcheck_text.main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "pr-context":
        return rpr_context.main(raw_argv[1:])

    args = build_parser().parse_args(raw_argv)
    d = deps or default_deps()
    env = d.env if d.env is not None else dict(os.environ)

    if args.cmd == "init":
        res = rinit.init_tower(
            repo=args.repo or Path.cwd(), gh_repo=args.gh_repo, control_dir_rel=args.control_dir,
            profile=args.profile, max_local_lanes=args.max_local_lanes,
            default_loc_cap=args.default_loc_cap, context_window=args.context_window,
            read_text=d.read_text, write_text=d.write_text, run=d.run,
            now_iso=rrelay.format_utc(d.now()), force=args.force,
        )
        if args.json:
            print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)))
        else:
            print(f"RONOVE_INIT repo={res['repo']} dir={res['control_dir']} created={len(res['created'])} skipped={len(res['skipped'])}")
            for step in res["next_steps"]:
                print(f"  next: {step}")
        return 0

    named_repo = args.repo
    qfile = getattr(args, "queue", None)
    if named_repo is None and qfile is not None:
        for rel in (rconfig.DEFAULT_CONTROL_DIR, rconfig.LEGACY_CONTROL_DIR):
            if qfile.parent.match(str(rel)):
                named_repo = qfile.absolute().parents[len(rel.parts)]
                break

    cfg = rconfig.resolve(
        repo=named_repo, gh_repo=getattr(args, "gh_repo", ""), config=getattr(args, "config", None),
        read_text=d.read_text, run=d.run, env=env, home=d.host.home,
    )
    failure = _config_failure(args, cfg)
    if failure:
        res = {"ok": False, "cmd": args.cmd, "error": "TOWER_CONFIG_MISSING", "detail": failure}
        print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True) if getattr(args, "json", False) else f"TOWER_CONFIG_MISSING: {failure}"))
        return 1

    if args.cmd == "queue":
        return rqueue.run_queue_cli(args, d, env, cfg=cfg)

    if args.cmd == "scope-check":
        res = rqueue.scope_check(d.run, d.read_text, cfg, args.repo or Path.cwd(), args.base, args.loc_cap, args.consumer)
        if args.json:
            print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)))
        else:
            print(
                f"{'SCOPE_OK' if res['ok'] else 'SCOPE_BLOCKED'} product_added={res.get('product_added', 'unknown')}/{res.get('loc_cap', 'unknown')}"
                f" node={res.get('node') or 'none'}"
                + (f" exception={rrelay.to_ascii(res['scope_exception'])}" if res.get("scope_exception") else "")
            )
            for f in res["failures"]:
                print(rrelay.to_ascii(f"  FAIL {f['gate']}: {f['detail']}"))
        return 0 if res["ok"] else 1

    if args.cmd == "gc":
        res = rhealth.run_gc(
            d, d.host, None if cfg.source == "missing" else cfg.repo,
            execute=args.execute, keep_backups=args.keep_backups, max_age_days=args.max_age_days,
        )
        print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True))) if args.json else rhealth.print_gc(res)
        return 0 if res["ok"] else 1

    if args.cmd == "doctor" and args.list:
        if args.json:
            print(json.dumps({code: {"when": when, "do": action} for code, (when, action) in rhealth.ALERTS.items()}, indent=2))
        else:
            for code, (when, action) in rhealth.ALERTS.items():
                print(f"{code}: if {when} -> {action}")
        return 0

    offline = getattr(args, "offline", False) or not cfg.gh_repo

    def sync_mirror() -> dict[str, Any]:
        return rconfig.sync_mirror(cfg, d.read_text, d.write_text, rrelay.format_utc(d.now()))

    def current_session() -> dict[str, Any]:
        caller = rrelay.resolve_caller_id(getattr(args, "owner_id", ""), env)
        window = getattr(args, "context_window", None) or cfg.context_window
        return rhealth.session_metrics(d.host, env, caller, window, d.now(), getattr(args, "compactions", None))

    if args.cmd == "doctor":
        prs = _offline_prs() if offline else fetch_open_prs(d, cfg.gh_repo)
        res = rhealth.collect(
            d, d.host, cfg, env=env, owner_id=args.owner_id, prs=prs,
            compactions=args.compactions, context_window=args.context_window, deep=True,
        )
        print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True))) if args.json else rhealth.print_report(res)
        return 0

    if args.cmd == "status":
        lpath = rrelay.lease_path_for(cfg.control_dir, args.lease_path)
        caller = rrelay.resolve_caller_id(args.owner_id, env)
        lease = rrelay.check_lease(d.read_text, lpath, caller)
        prs = _offline_prs() if offline else fetch_open_prs(d, cfg.gh_repo)
        ci = _offline_main_ci() if offline else fetch_main_ci(d, cfg.gh_repo)
        health = rhealth.collect(
            d, d.host, cfg, env=env, owner_id=args.owner_id, prs=prs,
            compactions=args.compactions, context_window=args.context_window, deep=False,
        )
        payload = {
            "utc": rrelay.format_utc(d.now()), "config": cfg.source, "config_error": cfg.error,
            "lease": lease, "health": health, "main_ci": ci, "open_prs": prs,
            "relay_recommended": health["session"]["relay"] == "RELAY_REQUIRED",
        }
        if args.json:
            print(rrelay.to_ascii(json.dumps(payload, indent=2, sort_keys=True)))
        else:
            print(f"LEASE: gen={lease.get('generation', 0)} owner={(lease.get('owner_id') or 'none')[:8]} status={lease.get('status')} match={lease.get('match', False)}")
            print(rhealth.summary_line(health))
            print(f"CI_MAIN: {ci.get('status')}/{ci.get('conclusion')} | OPEN_PRS: {prs.get('total', 0)}")
        return 0

    if args.cmd == "state":
        state_md, _ = build_state_markdown(d, cfg, offline, current_session())
        state_path = cfg.control_dir / "STATE.md"
        d.write_text(state_path, state_md)
        mirror = sync_mirror()
        res = {"ok": mirror["ok"], "cmd": "state", "state": str(state_path), "mirror": mirror}
        print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)) if args.json else f"STATE_WRITTEN {state_path} mirror={mirror.get('error') or mirror['dir']}")
        return 0 if mirror["ok"] else 1

    if args.cmd == "handoff":
        state_md, main_sha = build_state_markdown(d, cfg, offline, current_session(), goal=args.goal)
        out_path = args.out
        if out_path is None and cfg.source != "missing":
            out_path = cfg.control_dir / "HANDOFF.md"
        mirror: dict[str, Any] = {}
        if out_path is not None:
            d.write_text(out_path, state_md)
            if cfg.source != "missing":
                mirror = sync_mirror()
        prompt_text = build_pasteable_handoff_prompt(state_md, cfg, out_path)
        res = {"ok": True, "cmd": "handoff", "main_sha": main_sha, "out": str(out_path) if out_path else "", "mirror": mirror, "prompt": prompt_text}
        if args.json:
            print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)))
        elif args.prompt or out_path is None:
            print(prompt_text)
        else:
            print(f"HANDOFF_WRITTEN {out_path} main_sha={main_sha}")
        return 0

    if args.cmd == "claim-lease":
        lpath = rrelay.lease_path_for(cfg.control_dir, args.lease_path)
        caller = rrelay.resolve_caller_id(args.owner_id, env)
        if args.set_bootstrap_ready:
            ok, res = rrelay.set_lease_bootstrap_ready(
                d.read_text, d.write_text, d.now, lpath, caller_id=caller, force=args.force, http_post=d.http_post, env=env,
            )
        else:
            ok, res = rrelay.claim_lease(
                d.read_text, d.write_text, d.now, lpath, caller, args.generation, args.force,
                relay_token=args.relay_token, bootstrap=args.bootstrap, http_post=d.http_post, env=env,
            )
        if ok:
            res["mirror"] = sync_mirror()
        if args.json:
            print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)))
        elif ok:
            ls = res["lease"]
            print(f"LEASE_CLAIMED action={res['action']} gen={ls['generation']} owner={ls['owner_id'] or 'none'} status={ls['status']}")
        else:
            print(f"LEASE_REJECTED {res.get('error')}: {res.get('detail')}")
        return 0 if ok else 1

    if args.cmd == "relay":
        lpath = rrelay.lease_path_for(cfg.control_dir, args.lease_path)
        caller = rrelay.resolve_caller_id(args.owner_id, env)
        ho_out = args.handoff_out or (cfg.control_dir / "STATE.md")
        session = current_session()
        state_md, main_sha = build_state_markdown(d, cfg, offline, session)
        rc, res = rrelay.run_relay(
            deps=d, lease_path=lpath, handoff_out=ho_out, caller_id=caller, env=env, cfg=cfg,
            backend=args.backend, model=args.model, timeout_s=args.timeout_s, poll_s=args.poll_s,
            execute=args.execute, force=args.force, build_handoff_fn=lambda: state_md,
            expected_main_sha="" if main_sha == "unknown" else main_sha,
            archive_old_on_confirm=args.archive_on_confirm, title_override=args.title, session=session,
        )
        if args.execute:
            res["mirror"] = sync_mirror()
        if args.json:
            print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)))
        elif res.get("verdict") == "RELAY_READY_MANUAL":
            print(f"RELAY_READY_MANUAL gen={res['generation']} token={res['relay_token']} handoff={res['handoff_out']}")
            print("--- PASTE INTO NEXT CHAT ---")
            print(res["prompt"])
        elif res.get("verdict") == "RELAY_CONFIRMED":
            print(f"RELAY_CONFIRMED gen={res['generation']} new={res['new_id']}")
        elif res.get("verdict") == "RELAY_ABORTED":
            print(f"RELAY_ABORTED gen={res['generation']} reason={res['reason']}")
        elif res.get("verdict") == "RELAY_PLAN":
            p = res["plan"]
            print(f"RELAY_PLAN cur_gen={p['cur_gen']} next_gen={p['next_gen']} backend={p['backend']} {rhealth.session_line(session)}")
        else:
            print(f"RELAY_PREFLIGHT_BLOCKED: {res.get('failures', [])}")
        return rc

    if args.cmd == "record-audit":
        board = cfg.control_dir / SQUAD_BOARD_FILENAME
        ts = rrelay.format_utc(d.now())
        notes = rrelay.to_ascii(rrelay.redact_secrets(args.notes.replace("\n", " ").strip()))
        if args.milestone:
            line = f"- {ts} AUDIT-MILESTONE milestone={args.milestone} sha={args.sha} verdict={args.verdict} P0={args.p0} P1={args.p1}"
        else:
            line = f"- {ts} AUDIT branch={args.branch} sha={args.sha} verdict={args.verdict} P0={args.p0} P1={args.p1}"
        if notes:
            line += f" notes={notes}"
        existing = d.read_text(board) or "# Squad Audit Board (`SQUAD_BOARD.md`)\n"
        if existing and not existing.endswith("\n"):
            existing += "\n"
        d.write_text(board, existing + line + "\n")
        res = {"ok": True, "cmd": "record-audit", "board": str(board), "entry": line}
        print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)) if args.json else f"AUDIT_RECORDED {line}")
        return 0

    if args.cmd == "freeze-main":
        path = cfg.control_dir / MAIN_FREEZE_FILENAME
        if args.status:
            res = {"ok": True, "cmd": "freeze-main", **read_main_freeze(d, cfg.control_dir)}
        elif args.clear:
            cleared = (d.unlink or _default_unlink)(path)
            res = {"ok": True, "cmd": "freeze-main", "active": False, "cleared": cleared}
        else:
            payload = {"frozen_at": rrelay.format_utc(d.now()), "release": args.release.strip(), "reason": rrelay.to_ascii(rrelay.redact_secrets(args.reason.strip()))}
            d.write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
            res = {"ok": True, "cmd": "freeze-main", "active": True, **payload}
        print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True)) if args.json else f"MAIN_FREEZE active={res['active']} release={res.get('release', '')}")
        return 0

    if args.cmd == "merge":
        if not args.manual:
            lpath = rrelay.lease_path_for(cfg.control_dir, args.lease_path)
            caller = rrelay.resolve_caller_id(args.owner_id, env)
            lease = rrelay.check_lease(d.read_text, lpath, caller)
            if not lease["ok"]:
                res = {"ok": False, "cmd": "merge", "pr": args.pr, "failures": [{"gate": lease["error"], "detail": lease["detail"]}]}
                print(rrelay.to_ascii(json.dumps(res, indent=2, sort_keys=True) if args.json else f"MERGE_BLOCKED #{args.pr}: {lease['detail']}"))
                return 1
        gate = evaluate_merge(
            d, args.pr, cfg.gh_repo, cfg.control_dir,
            require_audit=args.require_audit, require_milestone=args.require_milestone, require_check=args.require_check,
        )
        if not gate["ok"]:
            print(rrelay.to_ascii(json.dumps(gate, indent=2, sort_keys=True) if args.json else f"MERGE_BLOCKED #{args.pr}: " + "; ".join(f"{f['gate']}={f['detail']}" for f in gate["failures"])))
            return 1
        if not args.execute:
            gate["verdict"] = "MERGE_READY_DRY_RUN"
            print(rrelay.to_ascii(json.dumps(gate, indent=2, sort_keys=True) if args.json else f"MERGE_READY #{args.pr} head={gate['head_oid'][:10]} (pass --execute to merge)"))
            return 0
        rc_m, out_m, err_m = d.run(
            ["gh", "pr", "merge", str(args.pr), "-R", cfg.gh_repo, "--squash", "--delete-branch", "--match-head-commit", gate["head_oid"]],
            60,
        )
        gate["merged"] = rc_m == 0
        gate["ok"] = rc_m == 0
        gate["verdict"] = "MERGED" if rc_m == 0 else "MERGE_FAILED"
        if rc_m != 0:
            gate["detail"] = rrelay.redact_secrets((err_m or out_m).strip()[:240])
        print(rrelay.to_ascii(json.dumps(gate, indent=2, sort_keys=True) if args.json else f"{gate['verdict']} #{args.pr}"))
        return 0 if rc_m == 0 else 1

    return 1


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
