#!/usr/bin/env python3
"""Universal conversation handoff and atomic Control Tower relay engine.

Pure stdlib:
- Strict CAS TOWER_LEASE.json updates (fcntl.flock + tmp + fsync + os.replace).
- Append-only DECISIONS.md SHA-256 prefix lock (`DECISIONS_PREFIX_MISMATCH`).
- Single-use UUID relay_token bound before spawning the successor chat.
- Verified RELAY_ACK.json check (exact relay_token + git merge-base ancestor) with rollback.
- Anti-loop circuit breaker (30 min cooldown + halt at consecutive_aborts >= 2).
- Pluggable backends: `antigravity` (automatic ConversationService spawn) and `manual`
  (universal copy-paste bootstrap prompt for Claude Code, Codex, or any chat).
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import time
from typing import Any, Callable, Iterator, Optional
import urllib.error
import urllib.request
import uuid

LEASE_FILENAME = "TOWER_LEASE.json"
ACK_FILENAME = "RELAY_ACK.json"
DECISIONS_FILENAME = "DECISIONS.md"
DECISIONS_PREFIX_KEYS = ("decisions_prefix_lines", "decisions_prefix_sha256")
DEFAULT_RELAY_MODEL = "pro"
DEFAULT_RELAY_TIMEOUT_S = 150
DEFAULT_RELAY_POLL_S = 3.0
RELAY_COMPACTION_THRESHOLD = 2
VALID_RELAY_BACKENDS = ("manual", "antigravity")
RELAY_COOLDOWN_S = 30 * 60
MAX_CONSECUTIVE_ABORTS = 2
RUN_STATE_IDLE = "RUN_STATE_IDLE"

RONOVE_BIN = Path(__file__).resolve().parent.parent / "bin" / "ronove"

HttpPostFn = Callable[[str, dict[str, Any], dict[str, str], int], dict[str, Any]]

SECRET_PATTERNS = (
    re.compile(r"(gh[pousr]_[A-Za-z0-9_]{16,})"),
    re.compile(r"(github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"(sk-[A-Za-z0-9_-]{20,})"),
    re.compile(r"(AIza[0-9A-Za-z_-]{30,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9._\-+/=]{16,})", re.IGNORECASE),
    re.compile(r"(x-codeium-csrf-token\s*[:=]\s*\S+)", re.IGNORECASE),
    re.compile(r"(-----BEGIN [A-Z ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+PRIVATE KEY-----)"),
)


def redact_secrets(text: str) -> str:
    out = text
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def to_ascii(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def lease_path_for(control_dir: Path, override: Optional[Path] = None) -> Path:
    return override if override is not None else control_dir / LEASE_FILENAME


def ack_path_for(control_dir: Path, lease_path: Optional[Path] = None) -> Path:
    return lease_path.with_name(ACK_FILENAME) if lease_path is not None else control_dir / ACK_FILENAME


def resolve_caller_id(override: str, env: dict[str, str]) -> str:
    return (
        (override or "").strip()
        or env.get("RONOVE_SESSION_ID", "").strip()
        or env.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        or env.get("CLAUDE_SESSION_ID", "").strip()
        or env.get("CODEX_THREAD_ID", "").strip()
    )


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(raw: str) -> Optional[datetime]:
    val = (raw or "").strip()
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def write_atomic_fs(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".atomic_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def lease_flock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_lease(read_text: Callable[[Path], Optional[str]], path: Path) -> Optional[dict[str, Any]]:
    raw = read_text(path)
    if raw is None or not raw.strip():
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _serialize_lease(data: dict[str, Any]) -> str:
    return to_ascii(json.dumps(data, indent=2, sort_keys=True) + "\n")


def decisions_prefix(text: Optional[str], count: Optional[int] = None) -> dict[str, Any]:
    """Fingerprint the first `count` lines of DECISIONS.md, by default up to the last non-blank line."""
    lines = (text or "").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    lines = lines[:count]
    digest = hashlib.sha256("".join(f"{ln}\n" for ln in lines).encode("utf-8")).hexdigest() if lines else ""
    return {"decisions_prefix_lines": len(lines), "decisions_prefix_sha256": digest}


def decisions_prefix_error(recorded: dict[str, Any], text: Optional[str]) -> str:
    """Explain how DECISIONS.md stopped extending the recorded prefix; empty when append-only holds."""
    digest = str(recorded.get("decisions_prefix_sha256") or "")
    if not digest:
        return ""
    count = int(recorded.get("decisions_prefix_lines") or 0)
    found = decisions_prefix(text, count)
    if found["decisions_prefix_lines"] < count:
        return f"DECISIONS.md has {found['decisions_prefix_lines']} lines, the lease recorded {count}"
    if found["decisions_prefix_sha256"] != digest:
        return f"the first {count} lines of DECISIONS.md changed since the lease recorded them"
    return ""


def update_lease_cas(
    path: Path,
    read_text: Callable[[Path], Optional[str]],
    write_text: Callable[[Path, str], None],
    mutate_fn: Callable[[Optional[dict[str, Any]]], tuple[bool, Optional[dict[str, Any]], dict[str, Any]]],
) -> tuple[bool, dict[str, Any]]:
    """Serialize read-check-write on TOWER_LEASE.json under an exclusive fcntl.flock."""
    with lease_flock(path):
        cur = read_lease(read_text, path)
        ok, new_lease, result = mutate_fn(cur)
        if new_lease is not None:
            for key in DECISIONS_PREFIX_KEYS:
                if cur and key in cur:
                    new_lease.setdefault(key, cur[key])
            write_text(path, _serialize_lease(new_lease))
        return ok, result


def default_http_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: int = 20) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip() else {}


def call_conversation_service(
    http_post: HttpPostFn, ls_addr: str, csrf: str, method: str, payload: dict[str, Any], timeout_s: int = 20,
) -> dict[str, Any]:
    base = ls_addr.rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    url = f"{base}/exa.api_server_pb.ConversationService/{method}"
    return http_post(url, payload, {"x-codeium-csrf-token": csrf}, timeout_s)


def _query_conversation_run_state(
    conversation_id: str, http_post: Optional[HttpPostFn], env: Optional[dict[str, str]],
) -> tuple[bool, str, str]:
    e = env or {}
    ls_addr = str(e.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    csrf = str(e.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    if not ls_addr or not csrf:
        return False, "", "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN missing"
    post = http_post or default_http_post
    try:
        got = call_conversation_service(post, ls_addr, csrf, "GetConversation", {"conversationId": conversation_id})
        conv = got.get("conversation") if isinstance(got.get("conversation"), dict) else got
        state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
        run_state = str(state.get("runState") or "").strip()
        if not run_state:
            return False, "", f"GetConversation returned empty state.runState for {conversation_id}"
        return True, run_state, ""
    except Exception as exc:
        return False, "", str(exc)


def set_lease_bootstrap_ready(
    read_text: Callable[[Path], Optional[str]],
    write_text: Callable[[Path, str], None],
    now_fn: Callable[[], datetime],
    path: Path,
    *,
    caller_id: str = "",
    force: bool = False,
    http_post: Optional[HttpPostFn] = None,
    env: Optional[dict[str, str]] = None,
) -> tuple[bool, dict[str, Any]]:
    ts = format_utc(now_fn())

    def _mutate(cur: Optional[dict[str, Any]]) -> tuple[bool, Optional[dict[str, Any]], dict[str, Any]]:
        if cur is None:
            lease = {
                "owner_id": "", "generation": 0, "status": "BOOTSTRAP_READY",
                "updated_at": ts, "previous_owner_id": "", "next_owner_id": "",
                "relay_token": "", "last_relay_at": "", "consecutive_aborts": 0,
            }
            return True, lease, {"ok": True, "action": "SET_BOOTSTRAP_READY", "lease": lease}

        old_owner = str(cur.get("owner_id", ""))
        old_gen = int(cur.get("generation", 0) or 0)
        old_status = str(cur.get("status", ""))
        prev_owner = str(cur.get("previous_owner_id", ""))
        last_relay_at = str(cur.get("last_relay_at", ""))

        if old_status == "BOOTSTRAP_READY":
            lease = {
                "owner_id": "", "generation": old_gen, "status": "BOOTSTRAP_READY",
                "updated_at": ts, "previous_owner_id": prev_owner or old_owner,
                "next_owner_id": "", "relay_token": "",
                "last_relay_at": last_relay_at, "consecutive_aborts": 0,
            }
            return True, lease, {"ok": True, "action": "REFRESH_BOOTSTRAP_READY", "lease": lease}

        can_release = force or (not old_owner) or (bool(caller_id) and old_owner == caller_id)
        if not can_release:
            ok_rs, run_state, err_rs = _query_conversation_run_state(old_owner, http_post, env)
            if ok_rs and run_state == RUN_STATE_IDLE:
                can_release = True
            else:
                detail = (
                    f"owner {old_owner} is not idle (runState={run_state})"
                    if ok_rs else f"cannot verify owner {old_owner} is idle ({err_rs})"
                )
                return False, None, {"ok": False, "error": "LEASE_OWNER_ALIVE", "detail": detail, "lease": cur}

        lease = {
            "owner_id": "", "generation": old_gen, "status": "BOOTSTRAP_READY",
            "updated_at": ts, "previous_owner_id": old_owner or prev_owner,
            "next_owner_id": "", "relay_token": "",
            "last_relay_at": last_relay_at, "consecutive_aborts": 0,
        }
        return True, lease, {"ok": True, "action": "SET_BOOTSTRAP_READY", "lease": lease}

    return update_lease_cas(path, read_text, write_text, _mutate)


def claim_lease(
    read_text: Callable[[Path], Optional[str]],
    write_text: Callable[[Path, str], None],
    now_fn: Callable[[], datetime],
    path: Path,
    caller_id: str,
    generation: Optional[int] = None,
    force: bool = False,
    *,
    relay_token: str = "",
    bootstrap: bool = False,
    http_post: Optional[HttpPostFn] = None,
    env: Optional[dict[str, str]] = None,
) -> tuple[bool, dict[str, Any]]:
    if not caller_id:
        return False, {"ok": False, "error": "MISSING_CALLER_ID", "detail": "caller session/conversation ID is empty; pass --owner-id"}
    ts = format_utc(now_fn())
    token_arg = (relay_token or "").strip()

    def _claim(cur: Optional[dict[str, Any]]) -> tuple[bool, Optional[dict[str, Any]], dict[str, Any]]:
        decisions_text = read_text(path.with_name(DECISIONS_FILENAME))
        if cur is not None:
            err = decisions_prefix_error(cur, decisions_text)
            if err and not force:
                return False, None, {
                    "ok": False, "error": "DECISIONS_PREFIX_MISMATCH",
                    "detail": f"{err}; restore DECISIONS.md or pass --force", "lease": cur,
                }
        prefix = decisions_prefix(decisions_text)

        if cur is None:
            if token_arg:
                return False, None, {
                    "ok": False, "error": "INVALID_RELAY_TOKEN",
                    "detail": "relay_token supplied but TOWER_LEASE.json is missing", "caller_id": caller_id,
                }
            gen = int(generation) if (generation is not None and generation > 0) else 1
            lease = {
                "owner_id": caller_id, "generation": gen, "status": "ACTIVE",
                "updated_at": ts, "previous_owner_id": "", "next_owner_id": "",
                "relay_token": "", "last_relay_at": "", "consecutive_aborts": 0, **prefix,
            }
            return True, lease, {"ok": True, "action": "BOOTSTRAP", "lease": lease}

        old_owner = str(cur.get("owner_id", ""))
        old_gen = int(cur.get("generation", 0) or 0)
        old_status = str(cur.get("status", ""))
        next_owner = str(cur.get("next_owner_id", ""))
        expected_token = str(cur.get("relay_token", "") or "")
        last_relay_at = str(cur.get("last_relay_at", "") or "")
        consec_aborts = int(cur.get("consecutive_aborts", 0) or 0)

        if token_arg:
            if (
                old_status == "HANDING_OFF"
                and expected_token
                and token_arg == expected_token
                and next_owner in ("", caller_id)
                and caller_id != old_owner
            ):
                lease = {
                    "owner_id": caller_id, "generation": max(old_gen, 1) + 1, "status": "ACTIVE",
                    "updated_at": ts, "previous_owner_id": old_owner, "next_owner_id": "",
                    "relay_token": "", "last_relay_at": ts, "consecutive_aborts": 0, **prefix,
                }
                return True, lease, {"ok": True, "action": "TAKEOVER", "lease": lease}
            return False, None, {
                "ok": False, "error": "INVALID_RELAY_TOKEN",
                "detail": f"relay token rejected (status={old_status}, owner={old_owner}, next_owner={next_owner or 'any'})",
                "lease": cur, "caller_id": caller_id,
            }

        if bootstrap:
            if old_status == "BOOTSTRAP_READY" or not old_owner:
                gen = int(generation) if (generation is not None and generation > 0) else (old_gen + 1 if old_gen > 0 else 1)
                prev = str(cur.get("previous_owner_id", "") or old_owner)
                lease = {
                    "owner_id": caller_id, "generation": gen, "status": "ACTIVE",
                    "updated_at": ts, "previous_owner_id": prev, "next_owner_id": "",
                    "relay_token": "", "last_relay_at": last_relay_at, "consecutive_aborts": 0, **prefix,
                }
                return True, lease, {"ok": True, "action": "BOOTSTRAP", "lease": lease}
            if old_owner == caller_id and old_status == "ACTIVE":
                lease = {
                    "owner_id": caller_id, "generation": max(old_gen, 1), "status": "ACTIVE",
                    "updated_at": ts, "previous_owner_id": str(cur.get("previous_owner_id", "")),
                    "next_owner_id": "", "relay_token": "",
                    "last_relay_at": last_relay_at, "consecutive_aborts": consec_aborts, **prefix,
                }
                return True, lease, {"ok": True, "action": "REFRESH", "lease": lease}
            ok_rs, run_state, err_rs = _query_conversation_run_state(old_owner, http_post, env)
            if not ok_rs:
                return False, None, {
                    "ok": False, "error": "BOOTSTRAP_OWNER_STATE_UNKNOWN",
                    "detail": f"refusing bootstrap takeover: cannot verify {old_owner} runState ({err_rs})",
                    "lease": cur, "caller_id": caller_id,
                }
            if run_state != RUN_STATE_IDLE:
                return False, None, {
                    "ok": False, "error": "LEASE_OWNER_ALIVE",
                    "detail": f"refusing bootstrap takeover: owner {old_owner} runState={run_state} != {RUN_STATE_IDLE}",
                    "lease": cur, "caller_id": caller_id,
                }
            gen = int(generation) if (generation is not None and generation > 0) else (max(old_gen, 1) + 1)
            lease = {
                "owner_id": caller_id, "generation": gen, "status": "ACTIVE",
                "updated_at": ts, "previous_owner_id": old_owner, "next_owner_id": "",
                "relay_token": "", "last_relay_at": last_relay_at, "consecutive_aborts": 0, **prefix,
            }
            return True, lease, {"ok": True, "action": "BOOTSTRAP_IDLE_TAKEOVER", "previous_run_state": run_state, "lease": lease}

        if old_status == "BOOTSTRAP_READY" and not force:
            return False, None, {
                "ok": False, "error": "BOOTSTRAP_REQUIRED",
                "detail": "lease is BOOTSTRAP_READY; rerun with --bootstrap to claim cold start",
                "lease": cur, "caller_id": caller_id,
            }

        if old_owner == caller_id:
            lease = {
                "owner_id": caller_id, "generation": max(old_gen, 1), "status": "ACTIVE",
                "updated_at": ts, "previous_owner_id": str(cur.get("previous_owner_id", "")),
                "next_owner_id": "", "relay_token": "",
                "last_relay_at": last_relay_at, "consecutive_aborts": consec_aborts, **prefix,
            }
            return True, lease, {"ok": True, "action": "REFRESH", "lease": lease}

        if old_status == "HANDING_OFF" and next_owner in ("", caller_id):
            if expected_token:
                return False, None, {
                    "ok": False, "error": "INVALID_RELAY_TOKEN",
                    "detail": "HANDING_OFF lease requires matching --relay-token", "lease": cur, "caller_id": caller_id,
                }
            lease = {
                "owner_id": caller_id, "generation": max(old_gen, 1) + 1, "status": "ACTIVE",
                "updated_at": ts, "previous_owner_id": old_owner, "next_owner_id": "",
                "relay_token": "", "last_relay_at": ts, "consecutive_aborts": 0, **prefix,
            }
            return True, lease, {"ok": True, "action": "TAKEOVER", "lease": lease}

        if force:
            gen = int(generation) if (generation is not None and generation > 0) else (old_gen + 1)
            lease = {
                "owner_id": caller_id, "generation": gen, "status": "ACTIVE",
                "updated_at": ts, "previous_owner_id": old_owner, "next_owner_id": "",
                "relay_token": "", "last_relay_at": last_relay_at, "consecutive_aborts": 0, **prefix,
            }
            return True, lease, {"ok": True, "action": "FORCE_TAKEOVER", "lease": lease}

        return False, None, {
            "ok": False, "error": "LEASE_OWNED_BY_OTHER",
            "detail": f"lease is {old_status} owned by {old_owner} (gen={old_gen}); caller={caller_id}",
            "lease": cur, "caller_id": caller_id,
        }

    return update_lease_cas(path, read_text, write_text, _claim)


def check_lease(read_text: Callable[[Path], Optional[str]], path: Path, caller_id: str) -> dict[str, Any]:
    cur = read_lease(read_text, path)
    if cur is None:
        return {"ok": False, "error": "LEASE_MISSING", "detail": f"missing {path}; run ronove claim-lease --bootstrap", "status": "MISSING"}
    owner = str(cur.get("owner_id", ""))
    status = str(cur.get("status", ""))
    gen = int(cur.get("generation", 0) or 0)
    match = bool(caller_id) and owner == caller_id and status == "ACTIVE"
    if not match:
        detail = f"lease status={status} owner={owner or 'none'} gen={gen}; caller={caller_id or 'unknown'}"
        return {"ok": False, "error": "LEASE_MISMATCH", "detail": detail, "owner_id": owner, "generation": gen, "status": status, "match": False}
    err = decisions_prefix_error(cur, read_text(path.with_name(DECISIONS_FILENAME)))
    if err:
        return {"ok": False, "error": "DECISIONS_PREFIX_MISMATCH", "detail": err, "owner_id": owner, "generation": gen, "status": status, "match": False}
    return {"ok": True, "owner_id": owner, "generation": gen, "status": status, "match": True, "lease": cur}


def check_git_clean_for_relay(run: Callable[[list[str], int], tuple[int, str, str]], repo: Path) -> tuple[bool, str]:
    rc, out, err = run(["git", "-C", str(repo), "rev-parse", "--git-dir"], 10)
    if rc != 0:
        return False, f"git rev-parse failed: {(err or out).strip()}"
    gdir = Path(out.strip())
    if not gdir.is_absolute():
        gdir = repo / gdir
    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", "rebase-apply"):
        if (gdir / marker).exists():
            return False, f"git operation in progress ({marker}); finish or abort before relay"
    return True, "ok"


def read_and_verify_ack(
    read_text: Callable[[Path], Optional[str]],
    ack_path: Path,
    *,
    expected_owner: str,
    expected_gen: int,
    expected_token: str = "",
    expected_main_sha: str = "",
    run: Optional[Callable[[list[str], int], tuple[int, str, str]]] = None,
    repo: Optional[Path] = None,
) -> tuple[bool, Optional[dict[str, Any]], str]:
    raw = read_text(ack_path)
    if raw is None or not raw.strip():
        return False, None, f"missing {ack_path.name}"
    try:
        ack = json.loads(raw)
    except json.JSONDecodeError as exc:
        return False, None, f"invalid {ack_path.name}: {exc}"
    if not isinstance(ack, dict):
        return False, None, f"{ack_path.name} root must be a JSON object"
    if str(ack.get("owner_id", "")).strip() != expected_owner:
        return False, ack, f"ack owner_id={ack.get('owner_id')!r} != {expected_owner!r}"
    if int(ack.get("generation", -1) or -1) != expected_gen:
        return False, ack, f"ack generation={ack.get('generation')!r} != {expected_gen}"
    if expected_token and str(ack.get("relay_token", "")).strip() != expected_token:
        return False, ack, "ack relay_token mismatch"
    if ack.get("audit_rc") not in (0, None):
        return False, ack, f"ack audit_rc={ack.get('audit_rc')!r} != 0"
    ack_sha = str(ack.get("main_sha", "")).strip()
    if expected_main_sha:
        if not ack_sha:
            return False, ack, "ack missing main_sha"
        short = min(len(ack_sha), len(expected_main_sha))
        if short < 7:
            return False, ack, f"ack main_sha too short: {ack_sha!r}"
        same = ack_sha[:short].lower() == expected_main_sha[:short].lower()
        if not same:
            if run and repo:
                rc_anc, _, _ = run(["git", "-C", str(repo), "merge-base", "--is-ancestor", expected_main_sha, ack_sha], 10)
                same = rc_anc == 0
            if not same:
                return False, ack, f"ack main_sha={ack_sha} does not descend from {expected_main_sha}"
    return True, ack, "ok"


def build_gen_bootstrap_section(
    next_gen: int,
    cur_gen: int,
    old_id: str,
    handoff_path: Path,
    cfg: Any,
    relay_token: str,
    ack_path: Path,
) -> str:
    """First-turn bootstrap orders for Generation N+1 (portable across clients)."""
    cli = shlex.quote(str(RONOVE_BIN))
    repo_flag = f"--repo {shlex.quote(str(cfg.repo))}"
    claim_cmd = f"{cli} claim-lease --relay-token {relay_token} {repo_flag}"
    return "\n".join([
        f"## 0. Mandatory Bootstrap for Generation {next_gen}",
        "",
        f"> Atomic relay from Generation {cur_gen} (`{old_id}`). Run these steps in your **first turn**:",
        f"0. **Rule #0 (first command)**: run `{claim_cmd}` (`HANDING_OFF -> ACTIVE`, `gen={next_gen}`). If it exits 1, **abort immediately** without touching git or starting lanes.",
        f"1. **Verify live state and write `{ack_path}`**: check `git rev-parse --short origin/main`, open PRs, `QUEUE.json`, and `DECISIONS.md`, then write `{ack_path}` with `{{\"owner_id\": \"<YOUR_SESSION_ID>\", \"generation\": {next_gen}, \"relay_token\": \"{relay_token}\", \"main_sha\": \"<sha>\", \"open_prs\": [...], \"running_lanes\": [...], \"next_node\": \"<id>\", \"audit_rc\": 0}}`. If this file is missing or mismatched, Generation {cur_gen} reclaims the lease.",
        f"2. **Read live tower files** in `{cfg.control_dir}`: `WORKFLOW.md`, `STATE.md`, `DECISIONS.md`, `QUEUE.json`, and `LANES.jsonl` (durable mirror in `{cfg.mirror_dir}`). `DECISIONS.md` is append-only: editing or deleting prior lines blocks `claim-lease` and `relay` (`DECISIONS_PREFIX_MISMATCH`).",
        f"3. **Schedule a recurring watchdog** (`*/8 * * * *`, never a one-shot timer) that runs `{cli} doctor {repo_flag}` and applies the action printed for each alert.",
        f"4. **Keep the separation of roles**: the tower orchestrates (queue, git, CI, merges, relay); workers launched via `lane-run --node ID` write code. Max `{cfg.max_local_lanes}` parallel lanes, all heavy builds via `heavy-run`, max `{cfg.default_loc_cap}` product LOC added per PR (`{cli} scope-check {repo_flag}`), and relay with `{cli} relay --execute {repo_flag}` when `doctor` reports `RELAY_REQUIRED`.",
        f"- Full state written to: `{handoff_path}`",
        "",
    ])


def inject_bootstrap_section(handoff_text: str, bootstrap_md: str) -> str:
    lines = handoff_text.splitlines()
    if lines and lines[0].startswith("# "):
        return "\n".join([lines[0], "", bootstrap_md.rstrip(), "", *lines[1:]]).rstrip() + "\n"
    return bootstrap_md.rstrip() + "\n\n" + handoff_text.lstrip()


def run_relay(
    *,
    deps: Any,
    lease_path: Path,
    handoff_out: Path,
    caller_id: str,
    env: dict[str, str],
    cfg: Any,
    backend: str = "manual",
    model: str = DEFAULT_RELAY_MODEL,
    timeout_s: int = DEFAULT_RELAY_TIMEOUT_S,
    poll_s: float = DEFAULT_RELAY_POLL_S,
    execute: bool = False,
    force: bool = False,
    build_handoff_fn: Callable[[], str],
    token_factory: Optional[Callable[[], str]] = None,
    expected_main_sha: str = "",
    archive_old_on_confirm: bool = False,
    title_override: str = "",
    session: Optional[dict[str, Any]] = None,
) -> tuple[int, dict[str, Any]]:
    repo, tower = cfg.repo, f"{cfg.title} Control Tower"
    lease_info = check_lease(deps.read_text, lease_path, caller_id)
    if not lease_info["ok"]:
        return 1, {"cmd": "relay", "ok": False, "verdict": "RELAY_PREFLIGHT_BLOCKED", "failures": [lease_info["detail"]]}

    lease_cur = lease_info["lease"]
    cur_gen = int(lease_cur.get("generation", 1) or 1)
    next_gen = cur_gen + 1
    now_dt = deps.now()
    utc_date = now_dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
    failures: list[str] = []

    if not force:
        consec_aborts = int(lease_cur.get("consecutive_aborts", 0) or 0)
        if consec_aborts >= MAX_CONSECUTIVE_ABORTS:
            failures.append(f"consecutive_aborts={consec_aborts} >= {MAX_CONSECUTIVE_ABORTS}; inspect before --force")
        last_dt = parse_iso_utc(str(lease_cur.get("last_relay_at", "") or ""))
        if last_dt is not None:
            elapsed = (now_dt.astimezone(timezone.utc) - last_dt).total_seconds()
            if elapsed < RELAY_COOLDOWN_S:
                failures.append(f"cooldown active: {int(elapsed)}s < {RELAY_COOLDOWN_S}s since last relay; pass --force to override")

    git_ok, git_detail = check_git_clean_for_relay(deps.run, repo)
    if not git_ok:
        failures.append(git_detail)

    if backend == "antigravity":
        ls_addr = env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not ls_addr or not csrf:
            failures.append("backend=antigravity requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN")

    if failures:
        return 1, {"cmd": "relay", "ok": False, "verdict": "RELAY_PREFLIGHT_BLOCKED", "failures": failures}

    title = title_override.strip() or f"{tower} - Gen {next_gen} ({utc_date})"
    ack_path = ack_path_for(cfg.control_dir, lease_path)
    plan = {
        "old_id": caller_id, "cur_gen": cur_gen, "next_gen": next_gen,
        "title": title, "backend": backend, "model": model,
        "timeout_s": timeout_s, "handoff_out": str(handoff_out),
        "ack_path": str(ack_path), "session": session or {},
    }
    if not execute:
        return 0, {"cmd": "relay", "ok": True, "verdict": "RELAY_PLAN", "plan": plan}

    relay_token = (token_factory() if token_factory else str(uuid.uuid4())).strip()
    bootstrap = build_gen_bootstrap_section(next_gen, cur_gen, caller_id, handoff_out, cfg, relay_token, ack_path)
    handoff_text = to_ascii(redact_secrets(inject_bootstrap_section(build_handoff_fn(), bootstrap)))
    deps.write_text(handoff_out, handoff_text)

    ts = format_utc(deps.now())
    decisions_text = deps.read_text(lease_path.with_name(DECISIONS_FILENAME))
    prefix = decisions_prefix(decisions_text)

    def _begin_handoff(cur: Optional[dict[str, Any]]) -> tuple[bool, Optional[dict[str, Any]], dict[str, Any]]:
        if not cur or cur.get("owner_id") != caller_id or cur.get("status") != "ACTIVE":
            return False, None, {"ok": False, "detail": "lease changed concurrently before HANDING_OFF"}
        err = decisions_prefix_error(cur, decisions_text)
        if err:
            return False, None, {"ok": False, "detail": f"DECISIONS_PREFIX_MISMATCH: {err}"}
        updated = {**cur, "status": "HANDING_OFF", "next_owner_id": "", "relay_token": relay_token, "updated_at": ts, **prefix}
        return True, updated, {"ok": True, "lease": updated}

    ok_h, h_res = update_lease_cas(lease_path, deps.read_text, deps.write_text, _begin_handoff)
    if not ok_h:
        return 1, {"cmd": "relay", "ok": False, "verdict": "RELAY_PREFLIGHT_BLOCKED", "failures": [h_res.get("detail", "CAS failed")]}

    # Manual backend: lease is now HANDING_OFF with single-use token; operator pastes prompt into any chat.
    if backend == "manual":
        return 0, {
            "cmd": "relay", "ok": True, "verdict": "RELAY_READY_MANUAL",
            "generation": next_gen, "old_id": caller_id, "relay_token": relay_token,
            "handoff_out": str(handoff_out), "ack_path": str(ack_path), "plan": plan,
            "prompt": handoff_text,
        }

    # Antigravity automatic ConversationService spawn + confirmation poll + rollback.
    http_post = deps.http_post or default_http_post
    ls_addr = env["ANTIGRAVITY_LS_ADDRESS"].strip()
    csrf = env["ANTIGRAVITY_CSRF_TOKEN"].strip()
    env_proj = env.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    new_id = ""
    orig_title = f"{tower} - Gen {cur_gen} ({utc_date})"

    def _rollback(reason: str) -> tuple[int, dict[str, Any]]:
        def _revert(cur: Optional[dict[str, Any]]) -> tuple[bool, Optional[dict[str, Any]], dict[str, Any]]:
            if cur and cur.get("owner_id") == new_id and cur.get("status") == "ACTIVE":
                ok_ack, ack_data, ack_why = read_and_verify_ack(
                    deps.read_text, ack_path, expected_owner=new_id, expected_gen=next_gen,
                    expected_token=relay_token, expected_main_sha=expected_main_sha,
                    run=deps.run, repo=repo,
                )
                if ok_ack:
                    return True, None, {"confirmed": True, "ack": ack_data}
                reverted = {
                    **cur, "owner_id": caller_id, "generation": cur_gen, "status": "ACTIVE",
                    "next_owner_id": "", "relay_token": "",
                    "consecutive_aborts": int(cur.get("consecutive_aborts", 0) or 0) + 1,
                    "updated_at": format_utc(deps.now()),
                }
                return True, reverted, {"confirmed": False, "reason": f"{reason}; ack={ack_why}"}
            reverted = {
                **(cur or lease_cur), "owner_id": caller_id, "generation": cur_gen, "status": "ACTIVE",
                "next_owner_id": "", "relay_token": "",
                "consecutive_aborts": int((cur or lease_cur).get("consecutive_aborts", 0) or 0) + 1,
                "updated_at": format_utc(deps.now()),
            }
            return True, reverted, {"confirmed": False, "reason": reason}

        _, rev_res = update_lease_cas(lease_path, deps.read_text, deps.write_text, _revert)
        if rev_res.get("confirmed"):
            return 0, {
                "cmd": "relay", "ok": True, "verdict": "RELAY_CONFIRMED",
                "generation": next_gen, "old_id": caller_id, "new_id": new_id,
                "ack": rev_res.get("ack"), "plan": plan,
            }
        try:
            call_conversation_service(http_post, ls_addr, csrf, "UpdateConversationAnnotations",
                                      {"conversationId": caller_id, "annotations": {"pinned": True, "title": orig_title}})
            if new_id:
                call_conversation_service(http_post, ls_addr, csrf, "UpdateConversationAnnotations",
                                          {"conversationId": new_id, "annotations": {"pinned": False, "title": f"{title} [Aborted]"}})
        except Exception:
            pass
        return 1, {
            "cmd": "relay", "ok": False, "verdict": "RELAY_ABORTED",
            "generation": next_gen, "old_id": caller_id, "new_id": new_id,
            "reason": rev_res.get("reason", reason), "plan": plan,
        }

    try:
        got = call_conversation_service(http_post, ls_addr, csrf, "GetConversation", {"conversationId": caller_id})
        conv = got.get("conversation") if isinstance(got.get("conversation"), dict) else got
        ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        meta = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
        orig_title = str(ann.get("title") or orig_title)
        project_id = env_proj or str(meta.get("projectId") or "")

        created = call_conversation_service(http_post, ls_addr, csrf, "CreateConversation", {
            "projectId": project_id, "title": title, "initialPrompt": handoff_text, "model": model,
        })
        new_id = str(created.get("conversationId") or (created.get("conversation") or {}).get("id") or "").strip()
        if not new_id:
            return _rollback("CreateConversation returned empty conversationId")

        def _bind(cur: Optional[dict[str, Any]]) -> tuple[bool, Optional[dict[str, Any]], dict[str, Any]]:
            if cur and cur.get("status") == "HANDING_OFF" and cur.get("relay_token") == relay_token:
                return True, {**cur, "next_owner_id": new_id, "updated_at": format_utc(deps.now())}, {"ok": True}
            return True, None, {"ok": True}

        update_lease_cas(lease_path, deps.read_text, deps.write_text, _bind)

        waited = 0.0
        last_ack_err = "waiting for claim-lease"
        while waited <= timeout_s:
            cur = read_lease(deps.read_text, lease_path)
            if cur and cur.get("owner_id") == new_id and cur.get("status") == "ACTIVE":
                ok_ack, ack_data, last_ack_err = read_and_verify_ack(
                    deps.read_text, ack_path, expected_owner=new_id, expected_gen=next_gen,
                    expected_token=relay_token, expected_main_sha=expected_main_sha,
                    run=deps.run, repo=repo,
                )
                if ok_ack:
                    old_ann: dict[str, Any] = {"pinned": False, "title": f"{tower} - Gen {cur_gen} ({utc_date}) [Relayed -> Gen {next_gen}]"}
                    if archive_old_on_confirm:
                        old_ann["archived"] = True
                    try:
                        call_conversation_service(http_post, ls_addr, csrf, "UpdateConversationAnnotations",
                                                  {"conversationId": new_id, "annotations": {"pinned": True, "starred": True}})
                        call_conversation_service(http_post, ls_addr, csrf, "UpdateConversationAnnotations",
                                                  {"conversationId": caller_id, "annotations": old_ann})
                    except Exception:
                        pass
                    return 0, {
                        "cmd": "relay", "ok": True, "verdict": "RELAY_CONFIRMED",
                        "generation": next_gen, "old_id": caller_id, "new_id": new_id,
                        "link": f"[{tower} - Gen {next_gen}](conversation://{new_id})",
                        "ack": ack_data, "archived_old": bool(archive_old_on_confirm), "plan": plan,
                    }
            if waited >= timeout_s:
                break
            deps.sleep(poll_s)
            waited += poll_s
        return _rollback(f"timeout after {timeout_s}s ({last_ack_err})")
    except Exception as exc:
        return _rollback(f"relay exception: {exc}")
