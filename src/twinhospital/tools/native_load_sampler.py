#!/usr/bin/env python3
"""Sample runner, native OpenHIS and vLLM load into a JSONL file while native batches run.

Every few seconds it writes CPU cores and resident memory per runner (one per batch folder), for the
native OpenHIS backends, PostgreSQL clusters and gateways under TH_NATIVE_STATE, plus vLLM queue,
token and prefix-cache counters and GPU utilization. It records numbers only, never request text.
It stops when OUTPUT with the suffix .stop exists.

  native_load_sampler.py OUTPUT.jsonl --vllm http://127.0.0.1:23801 --gpus 7 --batch-dir DIR [--batch-dir DIR ...]
"""

import argparse
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import cast

STATE = Path(os.environ.get("TH_NATIVE_STATE", "/srv/twinhospital-native/projects"))
TICK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
METRICS = {
    "vllm:num_requests_running": "running",
    "vllm:num_requests_waiting": "waiting",
    "vllm:prompt_tokens_total": "prompt_tokens",
    "vllm:generation_tokens_total": "generation_tokens",
    "vllm:prefix_cache_queries_total": "prefix_queries",
    "vllm:prefix_cache_hits_total": "prefix_hits",
    "vllm:kv_cache_usage_perc": "kv_usage",
    "vllm:num_preemptions_total": "preemptions",
}


def processes():
    rows = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            rows[int(pid)] = (cmd, int(stat[11]) + int(stat[12]), int(stat[21]) * PAGE, int(stat[1]))
        except (OSError, IndexError, ValueError):
            continue
    return rows


def postmasters():
    pids = set()
    for f in STATE.glob("*/pgdata/postmaster.pid"):
        try:
            pids.add(int(f.read_text().split()[0]))
        except (OSError, ValueError, IndexError):
            pass
    return pids


def classify(cmd, pid, ppid, masters, batch_dirs):
    if pid in masters or ppid in masters:
        return "postgres"
    for b in batch_dirs:
        if b in cmd and "python" in cmd:
            return "runner:" + Path(b).name
    if "health-app.jar" in cmd and str(STATE) in cmd:
        return "openhis_backend"
    if "nginx" in cmd and str(STATE) in cmd:
        return "gateway"
    return None


def vllm_metrics(url):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        text = opener.open(url.rstrip("/") + "/metrics", timeout=5).read().decode()
    except Exception:
        return {}
    found = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if name in METRICS:
            try:
                key = METRICS[name]
                found[key] = found.get(key, 0.0) + float(line.rsplit(" ", 1)[1])
            except ValueError:
                pass
    return found


def gpu_load(gpus):
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "-i",
                gpus,
                "--query-gpu=index,utilization.gpu,memory.used",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=10,
        )
    except Exception:
        return {}
    util, mem = {}, {}
    for line in out.strip().splitlines():
        index, u, m = (part.strip() for part in line.split(","))
        util[index], mem[index] = int(u), int(m)
    return {"gpu_util": util, "gpu_mem_mib": mem}


def main():
    p = argparse.ArgumentParser(description=cast(str, __doc__).splitlines()[0])
    p.add_argument("output", type=Path)
    p.add_argument("--vllm", action="append", default=[], help="vLLM base URL; repeat for several servers")
    p.add_argument("--gpus", default="", help="GPU indices for nvidia-smi, for example 4,5,6,7")
    p.add_argument("--batch-dir", action="append", default=[], help="batch output folder; repeat per batch")
    p.add_argument("--interval", type=float, default=5.0)
    a = p.parse_args()
    stop = a.output.with_suffix(".stop")
    prev, prev_t = processes(), time.monotonic()
    with a.output.open("a") as f:
        while not stop.exists():
            time.sleep(a.interval)
            now, now_t = processes(), time.monotonic()
            dt = now_t - prev_t
            cpu, rss = {}, {}
            masters = postmasters()
            for pid, (cmd, ticks, resident, ppid) in now.items():
                kind = classify(cmd, pid, ppid, masters, a.batch_dir)
                if kind is None:
                    continue
                before = prev.get(pid)
                used = ticks - before[1] if before and before[0] == cmd else 0
                cpu[kind] = cpu.get(kind, 0.0) + used / TICK / dt
                rss[kind] = rss.get(kind, 0) + resident
            row = {
                "t": time.time(),
                "cpu_cores": {k: round(v, 2) for k, v in cpu.items()},
                "rss_mib": {k: round(v / 2**20) for k, v in rss.items()},
            }
            for url in a.vllm:
                metrics = vllm_metrics(url)
                for key, value in metrics.items():
                    row[key] = row.get(key, 0.0) + value
            if a.gpus:
                row.update(gpu_load(a.gpus))
            f.write(json.dumps(row) + "\n")
            f.flush()
            prev, prev_t = now, now_t


if __name__ == "__main__":
    main()
