#!/usr/bin/env python3
"""Deterministic DAG work queue (`QUEUE.json`) and lane scope verification.

Pure stdlib:
- Exclusive flock CAS writes via `relay.lease_flock` + `relay.write_atomic_fs`.
- DAG cycle detection, broken-dep checks, disjoint path-prefix isolation.
- Leadership lease enforcement on `claim` (unless `--manual`), lease expiry reaping,
  `renew`, `fail --quota --not-before` (returns to READY without spending an attempt),
  `LANES.jsonl` logging, durable mirror sync, and `scope-check`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any, Callable, Optional

from . import config as rconfig
from . import relay as rrelay

SCHEMA_VERSION = 1
QUEUE_FILENAME = "QUEUE.json"
RENDER_FILENAME = "QUEUE_DAG.md"
QUOTA_BACKOFF_MIN = 30
LANE_FIELDS = ("pid", "session_id", "log_path", "started_at", "lane_rc")

VALID_KINDS = ("task", "gate")
VALID_EFFORTS = ("low", "medium", "high", "max")
VALID_HARDWARES = ("local", "cpu", "gpu", "remote")
VALID_STATUSES = ("PROPOSED", "READY", "RUNNING", "DONE", "BLOCKED", "FAILED", "SUPERSEDED")
SATISFIED_STATUSES = frozenset({"DONE", "SUPERSEDED"})


def _is_real_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def normalize_path(raw: str) -> str:
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def paths_overlap(a: str, b: str) -> bool:
    na, nb = normalize_path(a), normalize_path(b)
    if not na or not nb:
        return False
    return na == nb or na.startswith(nb + "/") or nb.startswith(na + "/")


def find_path_overlap(left: list[str], right: list[str]) -> Optional[tuple[str, str]]:
    for a in left:
        for b in right:
            if paths_overlap(a, b):
                return a, b
    return None


def _normalized_node_paths(node: dict[str, Any]) -> list[str]:
    return [normalize_path(str(p)) for p in (node.get("paths") or []) if str(p).strip()]


def _load_queue_raw(read_text: rconfig.ReadText, path: Path) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    raw = read_text(path)
    if raw is None:
        return None, f"missing queue file: {path}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON in {path}: {exc}"
    if not isinstance(data, dict):
        return None, f"{path}: root must be a JSON object"
    return data, None


def validate_queue_data(data: Any) -> dict[str, Any]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return {"ok": False, "errors": ["root must be a JSON object"], "node_count": 0}
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}, got {data.get('schema_version')!r}")
    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        return {"ok": False, "errors": [*errors, "nodes must be a JSON array"], "node_count": 0}

    nodes_by_id: dict[str, dict[str, Any]] = {}
    for idx, node in enumerate(nodes):
        label = f"nodes[{idx}]"
        if not isinstance(node, dict):
            errors.append(f"{label} must be an object")
            continue
        nid = str(node.get("id") or "").strip()
        if not nid:
            errors.append(f"{label}.id must be a non-empty string")
            continue
        label = f"node '{nid}'"
        if nid in nodes_by_id:
            errors.append(f"duplicate node id '{nid}'")
        nodes_by_id[nid] = node
        if node.get("kind") not in VALID_KINDS:
            errors.append(f"{label}.kind must be one of {VALID_KINDS}")
        if node.get("status") not in VALID_STATUSES:
            errors.append(f"{label}.status must be one of {VALID_STATUSES}")
        if node.get("effort") not in VALID_EFFORTS:
            errors.append(f"{label}.effort must be one of {VALID_EFFORTS}")
        if node.get("hardware") not in VALID_HARDWARES:
            errors.append(f"{label}.hardware must be one of {VALID_HARDWARES}")
        if not _is_real_int(node.get("priority")):
            errors.append(f"{label}.priority must be an integer")
        if not isinstance(node.get("depends_on"), list) or not all(isinstance(d, str) for d in node.get("depends_on", [])):
            errors.append(f"{label}.depends_on must be a list of strings")
        paths = node.get("paths")
        if not isinstance(paths, list) or not all(isinstance(p, str) and normalize_path(p) for p in paths):
            errors.append(f"{label}.paths must be a list of non-empty path strings")
        elif node.get("kind") == "task" and not paths:
            errors.append(f"{label}.paths must be non-empty for tasks")
        for fld in ("attempts", "max_attempts"):
            if fld in node and (not _is_real_int(node[fld]) or node[fld] < 0):
                errors.append(f"{label}.{fld} must be an integer >= 0")
        for ts_field in ("updated_at", "started_at", "not_before", "lease_until"):
            val = node.get(ts_field)
            if val is not None and (not isinstance(val, str) or rrelay.parse_iso_utc(val) is None):
                errors.append(f"{label}.{ts_field} must be valid ISO-8601 UTC timestamp, got {val!r}")
        for int_field in ("pid", "lane_rc", "loc_cap"):
            if node.get(int_field) is not None and not _is_real_int(node[int_field]):
                errors.append(f"{label}.{int_field} must be an integer or null")
        for str_field in ("session_id", "log_path"):
            if node.get(str_field) is not None and not isinstance(node[str_field], str):
                errors.append(f"{label}.{str_field} must be a string or null")

    for nid, node in sorted(nodes_by_id.items()):
        for dep in node.get("depends_on") or []:
            if dep not in nodes_by_id:
                errors.append(f"node '{nid}' depends on unknown node '{dep}'")

    # Cycle detection (3-color DFS).
    color: dict[str, int] = {}

    def dfs(u: str, trail: list[str]) -> None:
        color[u] = 1
        for dep in nodes_by_id[u].get("depends_on") or []:
            if dep not in nodes_by_id:
                continue
            c = color.get(dep, 0)
            if c == 1:
                errors.append("dependency cycle: " + " -> ".join(trail[trail.index(dep) :] + [dep]))
            elif c == 0:
                dfs(dep, trail + [dep])
        color[u] = 2

    for nid in sorted(nodes_by_id):
        if color.get(nid, 0) == 0:
            dfs(nid, [nid])

    # Running nodes must never share path prefixes.
    running = [n for n in nodes_by_id.values() if n.get("status") == "RUNNING"]
    for i, a in enumerate(running):
        for b in running[i + 1 :]:
            ov = find_path_overlap(_normalized_node_paths(a), _normalized_node_paths(b))
            if ov:
                errors.append(f"RUNNING nodes '{a['id']}' and '{b['id']}' have overlapping paths ({ov[0]} vs {ov[1]})")

    return {"ok": not errors, "errors": errors, "node_count": len(nodes_by_id)}


def _release(node: dict[str, Any], status: str, now_iso: str) -> None:
    node["status"] = status
    node["owner_lane"] = None
    node["lease_until"] = None
    node["updated_at"] = now_iso
    for key in LANE_FIELDS:
        node.pop(key, None)


def waits_until(node: dict[str, Any], now_dt: datetime) -> str:
    """Return `not_before` if still in the future; empty string when eligible now."""
    not_before = str(node.get("not_before") or "")
    start = rrelay.parse_iso_utc(not_before)
    return not_before if start is not None and start > now_dt else ""


def _deps_satisfied(node: dict[str, Any], nodes_by_id: dict[str, dict[str, Any]]) -> bool:
    for dep in node.get("depends_on") or []:
        target = nodes_by_id.get(dep)
        if not target or target.get("status") not in SATISFIED_STATUSES:
            return False
    return True


def _node_sort_key(node: dict[str, Any]) -> tuple[int, str, str]:
    return (int(node.get("priority", 999)), str(node.get("updated_at") or ""), str(node.get("id") or ""))


def _find_node(data: dict[str, Any], node_id: str) -> Optional[dict[str, Any]]:
    for node in data.get("nodes", []):
        if isinstance(node, dict) and node.get("id") == node_id:
            return node
    return None


def reap_expired_leases(data: dict[str, Any], now_dt: datetime) -> list[dict[str, Any]]:
    now_utc = now_dt.astimezone(timezone.utc)
    now_iso = rrelay.format_utc(now_utc)
    reaped: list[dict[str, Any]] = []
    for node in data.get("nodes", []):
        if not isinstance(node, dict) or node.get("status") != "RUNNING":
            continue
        exp = rrelay.parse_iso_utc(str(node.get("lease_until") or ""))
        if exp is None or exp > now_utc:
            continue
        attempts = int(node.get("attempts", 0) or 0)
        max_attempts_raw = node.get("max_attempts")
        max_attempts = int(max_attempts_raw) if _is_real_int(max_attempts_raw) else 1
        prev_lane = node.get("owner_lane")
        new_status = "READY" if attempts < max_attempts else "FAILED"
        _release(node, new_status, now_iso)
        if new_status == "FAILED":
            node["failure_reason"] = f"lease expired after attempts={attempts}/{max_attempts}"
        reaped.append({"id": str(node.get("id", "")), "previous_lane": prev_lane, "new_status": new_status})
    if reaped:
        data["updated_at"] = now_iso
    return reaped


def _update_queue_locked(
    qpath: Path,
    read_text: rconfig.ReadText,
    write_text: rconfig.WriteText,
    mutate_fn: Callable[[dict[str, Any]], tuple[int, bool, dict[str, Any]]],
) -> tuple[int, dict[str, Any]]:
    with rrelay.lease_flock(qpath):
        data, load_err = _load_queue_raw(read_text, qpath)
        if load_err or data is None:
            return 1, {"ok": False, "error": "QUEUE_LOAD_FAILED", "detail": load_err}
        val = validate_queue_data(data)
        if not val["ok"]:
            return 1, {"ok": False, "error": "QUEUE_INVALID", "errors": val["errors"]}
        rc, dirty, res = mutate_fn(data)
        if dirty:
            post = validate_queue_data(data)
            if not post["ok"]:
                return 1, {"ok": False, "error": "QUEUE_POST_MUTATION_INVALID", "errors": post["errors"]}
            write_text(qpath, json.dumps(data, indent=2) + "\n")
        return rc, res


def _changed_lines(run: rconfig.Run, tree: Path, base: str) -> dict[str, int]:
    """Lines added per file since merge-base, including uncommitted and untracked work."""
    def git(*words: str) -> str:
        rc, out, err = run(["git", "-C", str(tree), *words], 30)
        if rc != 0:
            raise RuntimeError((err or out).strip()[:200] or f"git {words[0]} failed")
        return out

    added: dict[str, int] = {}
    fields = iter(git("diff", "--numstat", "-M", "-z", git("merge-base", base, "HEAD").strip()).split("\0"))
    for entry in fields:
        if not entry.strip():
            continue
        plus, _, path = entry.split("\t", 2)
        if not path:
            added[next(fields)] = 0
            path = next(fields)
        added[path] = int(plus) if plus.isdigit() else 0
    top = Path(git("rev-parse", "--show-toplevel").strip())
    for path in git("ls-files", "--others", "--exclude-standard", "--full-name", "-z", str(top)).split("\0"):
        if path:
            content = (top / path).read_bytes()
            added[path] = 0 if b"\0" in content[:8000] else len(content.splitlines())
    return added


def scope_check(
    run: rconfig.Run,
    read_text: rconfig.ReadText,
    cfg: rconfig.TowerConfig,
    tree: Path,
    base: str,
    loc_cap: Optional[int] = None,
    consumer: str = "",
) -> dict[str, Any]:
    """Check the diff of a lane against its product LOC cap and declared consumer."""
    res: dict[str, Any] = {"cmd": "scope-check", "ok": False, "tree": str(tree), "base": base, "failures": []}
    try:
        added = _changed_lines(run, tree, base)
        rc, log, err = run(["git", "-C", str(tree), "log", "--format=%B", f"{base}..HEAD"], 30)
        if rc != 0:
            raise RuntimeError(err.strip()[:200])
    except (RuntimeError, OSError) as exc:
        res["failures"].append({"gate": "DIFF_UNAVAILABLE", "detail": str(exc)})
        return res

    data, _ = _load_queue_raw(read_text, cfg.control_dir / QUEUE_FILENAME)
    running = [n for n in (data or {}).get("nodes", []) if isinstance(n, dict) and n.get("status") == "RUNNING"]
    nodes = [n for n in running if find_path_overlap(_normalized_node_paths(n), sorted(added))]
    node = nodes[0] if len(nodes) == 1 else {}
    product = {p: n for p, n in sorted(added.items()) if rconfig.is_product_path(p, cfg.product_ignore_prefixes)}
    total = sum(product.values())
    cap = loc_cap or node.get("loc_cap") or cfg.default_loc_cap
    reason = re.search(r"^Scope-exception:[ \t]*(\S.*)$", log, re.MULTILINE)
    res.update(
        node=node.get("id", ""),
        product_added=total,
        loc_cap=cap,
        product_files=product,
        scope_exception=reason.group(1).strip() if reason else "",
    )
    if len(nodes) > 1:
        res["failures"].append({"gate": "LANES_MIXED", "detail": "diff touches paths of " + ", ".join(n["id"] for n in nodes)})
    if total > cap and not reason:
        res["failures"].append({"gate": "LOC_CAP_EXCEEDED", "detail": f"{total} product lines added > {cap}; split or commit 'Scope-exception: REASON'"})
    if not consumer and not node.get("allow_external_consumer"):
        consumer = str(node.get("consumer") or "")
    target = consumer.split(":", 1)[0].strip().rstrip("/")
    if target and not any(paths_overlap(target, path) for path in added):
        res["failures"].append({"gate": "CONSUMER_NOT_TOUCHED", "detail": f"no change in {target}, so nothing exercises the new code yet"})
    res["ok"] = not res["failures"]
    return res


def render_queue_markdown(data: dict[str, Any]) -> str:
    nodes = [n for n in data.get("nodes", []) if isinstance(n, dict)]
    counts: dict[str, int] = {}
    for n in nodes:
        st = str(n.get("status", "UNKNOWN"))
        counts[st] = counts.get(st, 0) + 1
    lines = [
        "# Queue DAG (`QUEUE_DAG.md`)",
        "",
        f"- Updated (UTC): `{data.get('updated_at', '')}`",
        "- Counts: " + ", ".join(f"`{k}={v}`" for k, v in sorted(counts.items())),
        "",
        "| ID | Status | Prio | Effort | Hardware | Depends On | Owner / PR |",
        "| --- | --- | ---: | --- | --- | --- | --- |",
    ]
    for n in sorted(nodes, key=_node_sort_key):
        deps = ", ".join(n.get("depends_on") or []) or "-"
        owner = str(n.get("owner_lane") or (f"PR #{n['pr']}" if n.get("pr") else "-"))
        lines.append(
            f"| `{n.get('id')}` | `{n.get('status')}` | {n.get('priority')} | `{n.get('effort')}` | `{n.get('hardware')}` | {deps} | {owner} |"
        )
    return "\n".join(lines) + "\n"


def _emit(as_json: bool, payload: dict[str, Any], text: str) -> None:
    print(rrelay.to_ascii(json.dumps(payload, indent=2, sort_keys=True) if as_json else text))


def register_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_q = sub.add_parser("queue", help="Manage the DAG work queue (QUEUE.json)")
    qsub = p_q.add_subparsers(dest="queue_cmd", required=True)

    def add_qcommon(p: argparse.ArgumentParser) -> None:
        p.add_argument("--queue", type=Path, default=None)
        p.add_argument("--repo", type=Path, default=None)
        p.add_argument("--config", type=Path, default=None)
        p.add_argument("--json", action="store_true")

    def add_lane_identity(p: argparse.ArgumentParser) -> None:
        p.add_argument("--pid", type=int, default=None)
        p.add_argument("--session-id", default=None)
        p.add_argument("--log-path", default=None)

    add_qcommon(qsub.add_parser("validate", help="Validate QUEUE.json schema, deps, paths, and cycles"))

    p_next = qsub.add_parser("next", help="Select next eligible non-overlapping READY tasks")
    add_qcommon(p_next)
    p_next.add_argument("--limit", type=int, default=2)
    p_next.add_argument("--hardware", choices=VALID_HARDWARES, default=None)
    p_next.add_argument("--max-workers", type=int, default=4)
    p_next.add_argument("--local-quota", type=int, default=None)

    p_claim = qsub.add_parser("claim", help="Claim a READY task node and acquire its lease")
    add_qcommon(p_claim)
    p_claim.add_argument("node_id")
    p_claim.add_argument("--lane", required=True)
    p_claim.add_argument("--ttl", type=float, default=60)
    p_claim.add_argument("--owner-id", default="")
    p_claim.add_argument("--lease-path", type=Path, default=None)
    p_claim.add_argument("--manual", action="store_true")
    p_claim.add_argument("--max-workers", type=int, default=4)
    p_claim.add_argument("--local-quota", type=int, default=None)
    p_claim.add_argument("--gh-repo", default="")
    p_claim.add_argument("--offline", action="store_true")
    add_lane_identity(p_claim)

    p_renew = qsub.add_parser("renew", help="Extend the lease of a RUNNING node from now")
    add_qcommon(p_renew)
    p_renew.add_argument("node_id")
    p_renew.add_argument("--ttl", type=float, required=True)
    p_renew.add_argument("--lane-rc", type=int, default=None)
    add_lane_identity(p_renew)

    p_done = qsub.add_parser("done", help="Mark a task or gate node DONE")
    add_qcommon(p_done)
    p_done.add_argument("node_id")
    p_done.add_argument("--pr", default=None)

    p_fail = qsub.add_parser("fail", help="Mark a node FAILED (or READY with --requeue / --quota)")
    add_qcommon(p_fail)
    p_fail.add_argument("node_id")
    p_fail.add_argument("--reason", default="")
    mode = p_fail.add_mutually_exclusive_group()
    mode.add_argument("--requeue", action="store_true")
    mode.add_argument("--quota", action="store_true", help="usage limit: back to READY without spending an attempt")
    p_fail.add_argument("--not-before", default="", metavar="ISO")

    p_sup = qsub.add_parser("supersede", help="Mark a node SUPERSEDED by a PR or SHA")
    add_qcommon(p_sup)
    p_sup.add_argument("node_id")
    p_sup.add_argument("--by", required=True)

    p_app = qsub.add_parser("approve", help="Move PROPOSED nodes to READY by release, epic, or id")
    add_qcommon(p_app)
    grp = p_app.add_mutually_exclusive_group(required=True)
    grp.add_argument("--release", default="")
    grp.add_argument("--epic", default="")
    grp.add_argument("--id", dest="node_id", default="")

    p_ren = qsub.add_parser("render", help="Render QUEUE_DAG.md next to QUEUE.json")
    add_qcommon(p_ren)
    p_ren.add_argument("--out", type=Path, default=None)


def run_queue_cli(args: argparse.Namespace, deps: Any, env: dict[str, str], *, cfg: rconfig.TowerConfig) -> int:
    qpath = args.queue if args.queue is not None else cfg.control_dir / QUEUE_FILENAME
    qcmd = args.queue_cmd
    now_dt = deps.now().astimezone(timezone.utc)
    now_iso = rrelay.format_utc(now_dt)
    if qcmd in ("next", "claim") and args.local_quota is None:
        args.local_quota = cfg.max_local_lanes

    def _lane_identity() -> dict[str, Any]:
        return {k: getattr(args, k, None) for k in LANE_FIELDS if getattr(args, k, None) is not None}

    def _close_lane(before: dict[str, Any], outcome: str, node: dict[str, Any]) -> dict[str, Any]:
        started = rrelay.parse_iso_utc(str(before.get("started_at") or ""))
        with rrelay.lease_flock(qpath):
            rconfig.append_lane(
                qpath.parent, deps.read_text, deps.write_text, now_iso,
                node=node["id"], epic=node.get("epic"), lane=before.get("owner_lane"), pr=node.get("pr"),
                effort=node.get("effort"), status=outcome, attempts=node.get("attempts"),
                duration_s=int((now_dt - started).total_seconds()) if started else None,
                session_id=before.get("session_id"), log_path=before.get("log_path"),
                reason=node.get("failure_reason") if outcome != "DONE" else None,
                not_before=node.get("not_before") if outcome == "QUOTA_HIT" else None,
            )
            if qpath.parent != cfg.control_dir:
                return {}
            return rconfig.sync_mirror(cfg, deps.read_text, deps.write_text, now_iso)

    if qcmd == "validate":
        data, err = _load_queue_raw(deps.read_text, qpath)
        if err or data is None:
            _emit(args.json, {"ok": False, "error": "QUEUE_LOAD_FAILED", "detail": err}, f"QUEUE_INVALID: {err}")
            return 1
        val = validate_queue_data(data)
        txt = f"QUEUE_VALID nodes={val['node_count']}" if val["ok"] else "QUEUE_INVALID:\n" + "\n".join(f"  - {e}" for e in val["errors"])
        _emit(args.json, val, txt)
        return 0 if val["ok"] else 1

    if qcmd == "next":
        def _next(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            reaped = reap_expired_leases(data, now_dt)
            nodes = [n for n in data.get("nodes", []) if isinstance(n, dict)]
            by_id = {n["id"]: n for n in nodes}
            running = [n for n in nodes if n.get("status") == "RUNNING"]
            active_local = sum(1 for n in running if n.get("hardware") == "local")
            active_paths = [_normalized_node_paths(n) for n in running]
            res: dict[str, Any] = {
                "ok": True, "cmd": "queue next", "active_running": len(running),
                "max_workers": args.max_workers, "reaped": reaped, "waiting": {}, "items": [],
            }
            if args.limit <= 0 or len(running) >= args.max_workers:
                return 0, bool(reaped), res
            cands = [
                n for n in nodes
                if n.get("kind") == "task" and n.get("status") == "READY"
                and (args.hardware is None or n.get("hardware") == args.hardware)
                and _deps_satisfied(n, by_id)
            ]
            cands.sort(key=_node_sort_key)
            res["waiting"] = {n["id"]: n["not_before"] for n in cands if waits_until(n, now_dt)}
            selected: list[dict[str, Any]] = []
            used_paths = list(active_paths)
            for n in cands:
                if n["id"] in res["waiting"]:
                    continue
                if len(running) + len(selected) >= args.max_workers or len(selected) >= args.limit:
                    break
                if n.get("hardware") == "local" and active_local >= args.local_quota:
                    continue
                np = _normalized_node_paths(n)
                if any(find_path_overlap(np, up) for up in used_paths):
                    continue
                selected.append(n)
                used_paths.append(np)
                if n.get("hardware") == "local":
                    active_local += 1
            res["items"] = selected
            return 0, bool(reaped), res

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _next)
        if rc != 0:
            _emit(args.json, res, f"QUEUE_NEXT_FAILED: {res.get('detail') or res.get('errors')}")
            return rc
        if not res["items"]:
            txt = f"QUEUE_NEXT empty (active_running={res['active_running']}/{res['max_workers']})"
            if res["waiting"]:
                txt += f" waiting={len(res['waiting'])} until {min(res['waiting'].values())}"
        else:
            txt = "\n".join(f"{n['id']} prio={n['priority']} hw={n['hardware']} paths={','.join(n['paths'])}" for n in res["items"])
        _emit(args.json, res, txt)
        return 0

    if qcmd == "claim":
        if not (args.ttl > 0 and args.ttl < float("inf")):
            _emit(args.json, {"ok": False, "error": "INVALID_TTL"}, "QUEUE_CLAIM_REJECTED INVALID_TTL")
            return 1
        if not args.manual:
            lpath = rrelay.lease_path_for(qpath.parent, args.lease_path)
            caller = rrelay.resolve_caller_id(args.owner_id, env)
            lease = rrelay.check_lease(deps.read_text, lpath, caller)
            if not lease["ok"]:
                _emit(args.json, {"ok": False, "error": lease["error"], "detail": lease["detail"]}, f"QUEUE_CLAIM_REJECTED {lease['error']}: {lease['detail']}")
                return 1

        def _claim(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            reaped = reap_expired_leases(data, now_dt)
            dirty = bool(reaped)
            nodes = [n for n in data.get("nodes", []) if isinstance(n, dict)]
            by_id = {n["id"]: n for n in nodes}
            node = _find_node(data, args.node_id)
            if node is None:
                return 1, dirty, {"ok": False, "error": "NODE_NOT_FOUND", "detail": args.node_id}
            if node.get("kind") == "gate":
                return 1, dirty, {"ok": False, "error": "NODE_IS_GATE", "detail": "use queue done for gates"}
            if node.get("status") != "READY":
                return 1, dirty, {"ok": False, "error": "NODE_NOT_READY", "detail": f"status={node.get('status')}"}
            wait = waits_until(node, now_dt)
            if wait:
                return 1, dirty, {"ok": False, "error": "NOT_BEFORE_ACTIVE", "detail": f"usage limit until {wait}"}
            if not _deps_satisfied(node, by_id):
                return 1, dirty, {"ok": False, "error": "DEPS_UNSATISFIED", "detail": "dependencies not DONE/SUPERSEDED"}
            if node.get("effort") == "max" and not (node.get("contract_issue") or node.get("max_reason")):
                return 1, dirty, {"ok": False, "error": "MAX_EFFORT_JUSTIFICATION_REQUIRED", "detail": "effort=max requires contract_issue or max_reason"}
            running = [n for n in nodes if n.get("status") == "RUNNING"]
            if len(running) >= args.max_workers:
                return 1, dirty, {"ok": False, "error": "MAX_WORKERS_REACHED", "detail": f"{len(running)}/{args.max_workers}"}
            if node.get("hardware") == "local" and sum(1 for n in running if n.get("hardware") == "local") >= args.local_quota:
                return 1, dirty, {"ok": False, "error": "LOCAL_QUOTA_REACHED", "detail": f"local_quota={args.local_quota}"}
            cand_paths = _normalized_node_paths(node)
            consumer = str(node.get("consumer") or "").strip()
            if consumer and not node.get("allow_external_consumer"):
                cpath = consumer.split(":", 1)[0].strip()
                if cpath and not any(paths_overlap(cpath, p) for p in cand_paths):
                    return 1, dirty, {"ok": False, "error": "CONSUMER_OUTSIDE_PATHS", "detail": f"consumer {cpath} is outside paths"}
            for other in running:
                ov = find_path_overlap(cand_paths, _normalized_node_paths(other))
                if ov:
                    return 1, dirty, {"ok": False, "error": "PATH_OVERLAP", "detail": f"{ov[0]} overlaps {ov[1]} on RUNNING '{other['id']}'"}
            if not args.offline and cfg.gh_repo:
                rc_pr, out_pr, err_pr = deps.run(
                    ["gh", "pr", "list", "-R", cfg.gh_repo, "--state", "open", "--limit", "100", "--json", "number,files"], 20
                )
                if rc_pr == 0:
                    try:
                        for pr in json.loads(out_pr or "[]"):
                            pfiles = [normalize_path(f.get("path", "")) for f in (pr.get("files") or []) if isinstance(f, dict)]
                            ov = find_path_overlap(cand_paths, pfiles)
                            if ov:
                                return 1, dirty, {"ok": False, "error": "OPEN_PR_PATH_OVERLAP", "detail": f"PR #{pr.get('number')} touches {ov[1]}"}
                    except json.JSONDecodeError:
                        pass
            node["status"] = "RUNNING"
            node["attempts"] = int(node.get("attempts", 0) or 0) + 1
            node["owner_lane"] = args.lane
            node["lease_until"] = rrelay.format_utc(now_dt + timedelta(minutes=args.ttl))
            node["updated_at"] = now_iso
            node.pop("not_before", None)
            node.update(_lane_identity(), started_at=now_iso)
            data["updated_at"] = now_iso
            return 0, True, {"ok": True, "cmd": "queue claim", "node": node, "reaped": reaped}

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _claim)
        txt = f"QUEUE_CLAIMED {args.node_id} lane={args.lane} lease_until={res['node']['lease_until']}" if rc == 0 else f"QUEUE_CLAIM_REJECTED {res.get('error')}: {res.get('detail') or res.get('errors')}"
        _emit(args.json, res, txt)
        return rc

    if qcmd == "renew":
        if not (args.ttl > 0 and args.ttl < float("inf")):
            _emit(args.json, {"ok": False, "error": "INVALID_TTL"}, "QUEUE_RENEW_REJECTED INVALID_TTL")
            return 1

        def _renew(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            node = _find_node(data, args.node_id)
            if node is None:
                return 1, False, {"ok": False, "error": "NODE_NOT_FOUND", "detail": args.node_id}
            if node.get("status") != "RUNNING":
                return 1, False, {"ok": False, "error": "NODE_NOT_RUNNING", "detail": f"status={node.get('status')}"}
            if args.pid is not None:
                node.pop("lane_rc", None)
            node.update(_lane_identity(), lease_until=rrelay.format_utc(now_dt + timedelta(minutes=args.ttl)), updated_at=now_iso)
            data["updated_at"] = now_iso
            return 0, True, {"ok": True, "cmd": "queue renew", "node": node}

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _renew)
        txt = f"QUEUE_RENEWED {args.node_id} lease_until={res['node']['lease_until']}" if rc == 0 else f"QUEUE_RENEW_REJECTED {res.get('error')}: {res.get('detail') or res.get('errors')}"
        _emit(args.json, res, txt)
        return rc

    before: dict[str, Any] = {}

    if qcmd == "done":
        pr_val: Any = int(args.pr) if (args.pr is not None and str(args.pr).isdigit()) else args.pr

        def _done(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            node = _find_node(data, args.node_id)
            if node is None:
                return 1, False, {"ok": False, "error": "NODE_NOT_FOUND", "detail": args.node_id}
            before.update(node)
            _release(node, "DONE", now_iso)
            if args.pr is not None:
                node["pr"] = pr_val
            data["updated_at"] = now_iso
            return 0, True, {"ok": True, "cmd": "queue done", "node": node}

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _done)
        if rc == 0 and before.get("kind") == "task" and before.get("status") != "DONE":
            res["mirror"] = _close_lane(before, "DONE", res["node"])
        txt = f"QUEUE_DONE {args.node_id}" + (f" pr={pr_val}" if args.pr is not None and rc == 0 else "") if rc == 0 else f"QUEUE_DONE_FAILED {res.get('error')}: {res.get('detail')}"
        _emit(args.json, res, txt)
        return rc

    if qcmd == "fail":
        reason = rrelay.to_ascii(rrelay.redact_secrets(args.reason.replace("\r", " ").replace("\n", " ").strip()))
        reason = reason or ("usage limit reached" if args.quota else "")
        if not reason:
            _emit(args.json, {"ok": False, "error": "INVALID_REASON"}, "QUEUE_FAIL_REJECTED INVALID_REASON: --reason required")
            return 1
        not_before = now_dt + timedelta(minutes=QUOTA_BACKOFF_MIN)
        if args.not_before:
            parsed = rrelay.parse_iso_utc(args.not_before) if re.search(r"(?:Z|[+-]\d\d:\d\d)$", args.not_before) else None
            if parsed is None or not args.quota:
                detail = "--not-before requires --quota" if parsed else "--not-before must be ISO-8601 with Z or timezone offset"
                _emit(args.json, {"ok": False, "error": "INVALID_NOT_BEFORE", "detail": detail}, f"QUEUE_FAIL_REJECTED INVALID_NOT_BEFORE: {detail}")
                return 1
            not_before = parsed

        def _fail(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            node = _find_node(data, args.node_id)
            if node is None:
                return 1, False, {"ok": False, "error": "NODE_NOT_FOUND", "detail": args.node_id}
            if args.quota and node.get("status") != "RUNNING":
                return 1, False, {"ok": False, "error": "NODE_NOT_RUNNING", "detail": f"status={node.get('status')}"}
            attempts = int(node.get("attempts", 0) or 0)
            max_attempts_raw = node.get("max_attempts")
            max_attempts = int(max_attempts_raw) if _is_real_int(max_attempts_raw) else 1
            before.update(node)
            _release(node, "READY" if args.quota or (args.requeue and attempts < max_attempts) else "FAILED", now_iso)
            if args.quota:
                node["attempts"] = max(0, attempts - 1)
                node["not_before"] = rrelay.format_utc(not_before)
            node["failure_reason"] = reason
            data["updated_at"] = now_iso
            return 0, True, {"ok": True, "cmd": "queue fail", "node": node}

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _fail)
        if rc == 0 and before.get("status") != res["node"]["status"]:
            outcome = "QUOTA_HIT" if args.quota else ("REQUEUED" if res["node"]["status"] == "READY" else "FAILED")
            res["mirror"] = _close_lane(before, outcome, res["node"])
        txt = f"QUEUE_FAILED {args.node_id} status={res['node']['status']}" + (f" not_before={res['node']['not_before']}" if args.quota else "") if rc == 0 else f"QUEUE_FAIL_ERROR {res.get('error')}: {res.get('detail')}"
        _emit(args.json, res, txt)
        return rc

    if qcmd == "supersede":
        def _sup(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            node = _find_node(data, args.node_id)
            if node is None:
                return 1, False, {"ok": False, "error": "NODE_NOT_FOUND", "detail": args.node_id}
            _release(node, "SUPERSEDED", now_iso)
            node["superseded_by"] = args.by
            data["updated_at"] = now_iso
            return 0, True, {"ok": True, "cmd": "queue supersede", "node": node}

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _sup)
        _emit(args.json, res, f"QUEUE_SUPERSEDED {args.node_id} by={args.by}" if rc == 0 else f"QUEUE_SUPERSEDE_FAILED: {res.get('detail')}")
        return rc

    if qcmd == "approve":
        def _app(data: dict[str, Any]) -> tuple[int, bool, dict[str, Any]]:
            approved: list[str] = []
            for n in data.get("nodes", []):
                if not isinstance(n, dict) or n.get("status") != "PROPOSED":
                    continue
                if (args.node_id and n.get("id") == args.node_id) or (args.epic and n.get("epic") == args.epic) or (args.release and n.get("release") == args.release):
                    n["status"] = "READY"
                    n["updated_at"] = now_iso
                    approved.append(n["id"])
            if approved:
                data["updated_at"] = now_iso
            return 0, bool(approved), {"ok": True, "cmd": "queue approve", "approved": approved}

        rc, res = _update_queue_locked(qpath, deps.read_text, deps.write_text, _app)
        _emit(args.json, res, f"QUEUE_APPROVED count={len(res.get('approved', []))}: {', '.join(res.get('approved', []))}" if rc == 0 else f"QUEUE_APPROVE_FAILED: {res.get('detail')}")
        return rc

    if qcmd == "render":
        data, err = _load_queue_raw(deps.read_text, qpath)
        if err or data is None:
            _emit(args.json, {"ok": False, "error": "QUEUE_LOAD_FAILED", "detail": err}, f"QUEUE_RENDER_FAILED: {err}")
            return 1
        out_path = args.out if args.out is not None else qpath.with_name(RENDER_FILENAME)
        deps.write_text(out_path, render_queue_markdown(data))
        _emit(args.json, {"ok": True, "cmd": "queue render", "out": str(out_path)}, f"QUEUE_RENDERED {out_path}")
        return 0

    return 1
