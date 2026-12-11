"""Query-latency benchmark: p99 must stay below 5 ms.

Two measurements:

1. In-process ``HandleTable.resolve`` latency — the raw data-plane cost.
2. Full HTTP GET /handles/<h> against the real asyncio (aiohttp) server,
   running in a **separate process** so the client's GIL and the event loop
   never contend, exactly as in production.

The benchmark first records the container's CPU quota (cgroup cpu.max) and
picks a concurrency level that fits it, because running dozens of busy
threads against a 2-CPU cgroup measures the scheduler, not the service.
Scale-out across worker processes is the supported path past one core.
"""
from __future__ import annotations

import http.client
import json
import os
import random
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from device_agent.handles import HandleTable  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SLOTS = 100_000
QUERIES = 200_000
P99_LIMIT_MS = 5.0


def cpu_quota() -> float:
    """Return the cgroup v2 CPU quota as a core count; fall back to nproc."""
    path = "/sys/fs/cgroup/cpu.max"
    try:
        with open(path) as fh:
            quota, period = fh.read().split()
        if quota == "max":
            return os.cpu_count() or 1.0
        return int(quota) / int(period)
    except OSError:
        return float(os.cpu_count() or 1)


def percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return float("nan")
    ordered = sorted(samples)
    k = (len(ordered) - 1) * pct
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def report(name: str, samples_ms: list[float]) -> bool:
    p50 = percentile(samples_ms, 0.50)
    p95 = percentile(samples_ms, 0.95)
    p99 = percentile(samples_ms, 0.99)
    p999 = percentile(samples_ms, 0.999)
    ok = p99 < P99_LIMIT_MS
    print(f"{name}: n={len(samples_ms):,}  "
          f"p50={p50:.4f}ms  p95={p95:.4f}ms  p99={p99:.4f}ms  "
          f"p99.9={p999:.4f}ms  limit p99<{P99_LIMIT_MS}ms  "
          f"{'PASS' if ok else 'FAIL'}")
    return ok


def churn(table: HandleTable, stop: threading.Event) -> None:
    rng = random.Random(1)
    while not stop.is_set():
        try:
            h = table.allocate(rng.randrange(1, 1_000_000))
            table.release(h)
        except Exception:
            pass


def bench_in_process() -> bool:
    table = HandleTable(SLOTS)
    live = [table.allocate(i) for i in range(SLOTS // 2)]
    stale = []
    for i in range(0, SLOTS // 2, 7):
        h = live[i]
        table.release(h)
        stale.append(h)
        live[i] = table.allocate(10_000 + i)

    stop = threading.Event()
    workers = [threading.Thread(target=churn, args=(table, stop), daemon=True)
               for _ in range(2)]
    for w in workers:
        w.start()

    rng = random.Random(99)
    pool = live + stale
    samples: list[float] = []
    start = time.perf_counter()
    for _ in range(QUERIES):
        h = rng.choice(pool)
        t0 = time.perf_counter()
        try:
            table.resolve(h)
        except Exception:
            pass
        samples.append((time.perf_counter() - t0) * 1000)
    elapsed = time.perf_counter() - start
    stop.set()
    for w in workers:
        w.join(timeout=5)

    print(f"in-process throughput: {QUERIES / elapsed:,.0f} resolve/s")
    return report("in-process resolve", samples)


def _wait_healthy(port: int, timeout_s: float = 15.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 200:
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"server on port {port} did not become healthy")


def bench_http() -> bool:
    quota = cpu_quota()
    # One server process consumes roughly a core; keep client threads within
    # the remaining budget so the number measures service latency honestly.
    http_clients = max(1, min(8, int(max(1.0, quota - 1)) * 4))
    queries_per_client = 8_000

    port = 8123
    server_script = os.path.join(ROOT, "device_agent", "async_server.py")
    proc = subprocess.Popen(
        [sys.executable, server_script,
         "--host", "127.0.0.1", "--port", str(port),
         "--capacity", str(SLOTS), "--no-restore"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_healthy(port)

        # Seed handles through the real API.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        live = []
        for oid in range(SLOTS // 2):
            conn.request("POST", "/handles", body=json.dumps({"object_id": oid}))
            resp = conn.getresponse()
            live.append(json.loads(resp.read())["handle"])
        conn.close()

        samples: list[float] = []
        errors: list[str] = []
        rng = random.Random(7)

        def client(cid: int):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            local = []
            r = random.Random(700 + cid)
            for _ in range(queries_per_client):
                h = r.choice(live)
                t0 = time.perf_counter()
                try:
                    c.request("GET", f"/handles/{h}")
                    resp = c.getresponse()
                    resp.read()
                    if resp.status != 200:
                        errors.append(f"client {cid}: status {resp.status}")
                except Exception as exc:  # pragma: no cover
                    errors.append(f"client {cid}: {exc!r}")
                local.append((time.perf_counter() - t0) * 1000)
            c.close()
            samples.extend(local)

        threads = [threading.Thread(target=client, args=(i,))
                   for i in range(http_clients)]
        start = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.perf_counter() - start
        total = http_clients * queries_per_client
        print(f"cpu quota={quota:.1f} cores; http clients={http_clients}")
        print(f"http throughput: {total / elapsed:,.0f} requests/s, "
              f"errors={len(errors)}")
        if errors:
            print("first errors:", errors[:3])
        return report("HTTP GET /handles (aiohttp, separate process)",
                      samples) and not errors
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    ok1 = bench_in_process()
    ok2 = bench_http()
    return 0 if ok1 and ok2 else 1


if __name__ == "__main__":
    raise SystemExit(main())
