#!/usr/bin/env python3
"""Watch an inbox directory on a Linux SSH host and execute bundles created by pack.py.

Drop NAME.tgz into DIR at any time. Jobs across bundles run in parallel within the host's
CPU and memory budget. DIR/worker holds results.txt and logs/NAME/JOB.log.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import threading
import time


def _host_mem_gb() -> float:
    try:
        m = re.search(r"MemTotal:\s+(\d+)", Path("/proc/meminfo").read_text(encoding="utf-8"))
        if m:
            return max(int(m.group(1)) / (2**20) - 3, 1.0)
    except OSError:
        pass
    return 4.0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", nargs="?", default=".", help="inbox directory to watch (default: current directory)")
    ap.add_argument("--once", action="store_true", help="exit once every bundle currently in DIR finishes")
    ap.add_argument("--settle-s", type=float, default=3.0, help="seconds a .tgz must remain unchanged before pickup")
    args = ap.parse_args(argv)

    inbox = os.path.abspath(args.dir)
    root = f"{inbox}/worker"
    cpus = os.cpu_count() or 1
    mem = _host_mem_gb()
    start_ts = time.time()
    lock = threading.Lock()
    queue: list[dict] = []
    bundles: dict[str, dict] = {}
    held: set[tuple[str, str]] = set()
    running: set[str] = set()
    free = {"mem": mem, "cpu": cpus}
    taking = True

    def say(text: str) -> None:
        line = f"[{(time.time() - start_ts) / 60:5.1f}] {text}"
        print(line, flush=True)
        with open(f"{root}/results.txt", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def tail(path: str, size: int) -> str:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()[-size:]

    def sh(cmd: str, cwd: str, env: dict[str, str], log: str, limit_min: float = 60) -> tuple[int, int]:
        with open(log, "ab") as out:
            child = subprocess.Popen(
                ["timeout", "-k", "10", str(int(limit_min * 60)), "bash", "-c", cmd],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            )
            _, status, usage = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        return child.returncode, usage.ru_maxrss // 1024

    def take(path: str) -> None:
        name = os.path.basename(path)[:-4]
        source, tree, logs = f"{root}/in/{name}", f"{root}/trees/{name}", f"{root}/logs/{name}"
        for folder in (source, tree, logs):
            shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(source)
        os.makedirs(logs)
        with tarfile.open(path) as tar:
            tar.extractall(source, filter="data")
        os.rename(path, f"{path}.taken")
        spec = json.loads(Path(f"{source}/bundle.json").read_text(encoding="utf-8"))
        log = f"{logs}/setup.log"
        env = dict(os.environ, **{k: os.path.expandvars(v) for k, v in spec["env"].items()})
        base = f"{root}/base/" + hashlib.sha256(json.dumps([spec["repo"], spec["setup"]]).encode()).hexdigest()[:12]
        steps: list[tuple[str, str]] = []
        if not os.path.exists(f"{base}.ready"):
            shutil.rmtree(base, ignore_errors=True)
            steps = [
                (f"git clone -q --recurse-submodules {spec['repo']} {base}", root),
                *((s, base) for s in spec["setup"]),
                (f"touch {base}.ready", root),
            ]
        drop_list = " ".join(["build", *spec["drop"]])
        steps += [(f"cp -a {base} {tree}", root)] + [
            (s, tree)
            for s in (
                f"rm -rf {drop_list}",
                f"git fetch -q origin && git checkout -q --detach {spec['base']} && git submodule update -q --init --recursive",
                f"git apply --index --binary --allow-empty {source}/tree.patch",
                f'test "$(git write-tree)" = {spec["tree"]}',
                spec["prepare"] or "true",
            )
        ]
        for cmd, cwd in steps:
            code, _ = sh(cmd, cwd, env, log)
            if code:
                say(f"FAIL {name}: setup step returned {code}: {cmd}\n{tail(log, 1500)}")
                return
        jobs = [
            dict(j, bundle=name, tree=tree, env=env, mem=min(j["mem"], mem), cpu=min(j["cpu"], cpus))
            for j in spec["jobs"]
        ]
        with lock:
            bundles[name] = {"left": len(jobs), "bad": [], "times": [], "start": time.time()}
            queue[:] = jobs + queue if spec["first"] else queue + jobs
        say(f"took {name}: {len(jobs)} jobs")

    def watch() -> None:
        nonlocal taking
        while True:
            ready = [p for p in glob.glob(f"{inbox}/*.tgz") if time.time() - os.path.getmtime(p) > args.settle_s]
            for path in sorted(ready, key=os.path.getmtime):
                try:
                    take(path)
                except Exception as error:
                    say(f"FAIL {os.path.basename(path)}: {error!r}")
                    if os.path.exists(path):
                        os.rename(path, f"{path}.bad")
            if args.once and not glob.glob(f"{inbox}/*.tgz"):
                taking = False
                return
            time.sleep(0.5 if args.once else 2.0)

    def lock_key(job: dict) -> tuple[str, str] | None:
        return ("*" if job["lock"] == "gpu" else job["bundle"], job["lock"]) if job["lock"] else None

    def work(job: dict) -> None:
        name, label = job["bundle"], f"{job['bundle']}/{job['name']}"
        log = f"{root}/logs/{name}/{re.sub(r'[^A-Za-z0-9._-]', '_', job['name'])}.log"
        t0 = time.time()
        code, peak = sh(job["cmd"], job["tree"], job["env"], log, job["limit"])
        seconds = time.time() - t0
        good = (code != 0) if job["must_fail"] else code == 0
        if job["must_fail"] or not good:
            say(
                f"{'ok  ' if good else 'FAIL'} {label} returned {code}"
                f"{' and had to fail' if job['must_fail'] else ''}, {seconds:.0f} s\n{tail(log, 1500)}"
            )
        with lock:
            free["mem"] += job["mem"]
            free["cpu"] += job["cpu"]
            lk = lock_key(job)
            if lk:
                held.discard(lk)
            running.discard(label)
            b = bundles[name]
            b["left"] -= 1
            b["times"].append((seconds, peak, job["name"]))
            if not good:
                b["bad"].append(job["name"])
            done = b if not b["left"] else None
        if done:
            slow, big = max(done["times"]), max(done["times"], key=lambda t: t[1])
            say(
                f"DONE {name}: {len(done['times']) - len(done['bad'])}/{len(done['times'])} ok in "
                f"{(time.time() - done['start']) / 60:.0f} min. Slowest {slow[2]} {slow[0]:.0f} s. "
                f"Largest {big[2]} {big[1]} MB. Failed: {', '.join(done['bad']) or 'none'}"
            )
            if not done["bad"]:
                shutil.rmtree(job["tree"], ignore_errors=True)

    os.makedirs(f"{root}/base", exist_ok=True)
    os.makedirs(f"{root}/trees", exist_ok=True)
    say(f"ready: {cpus} CPUs, {mem:.0f} GB for jobs, watching {inbox}")
    threading.Thread(target=watch, daemon=True).start()
    beat = time.time()
    while taking or queue or running:
        with lock:
            for job in list(queue):
                lk = lock_key(job)
                if job["mem"] <= free["mem"] and job["cpu"] <= free["cpu"] and (not lk or lk not in held):
                    queue.remove(job)
                    free["mem"] -= job["mem"]
                    free["cpu"] -= job["cpu"]
                    if lk:
                        held.add(lk)
                    running.add(f"{job['bundle']}/{job['name']}")
                    threading.Thread(target=work, args=(job,), daemon=True).start()
            now_running = ", ".join(sorted(running))
        if time.time() - beat > 600 and now_running:
            beat = time.time()
            say(f"running {now_running}. {len(queue)} waiting")
        time.sleep(0.2 if args.once else 1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
