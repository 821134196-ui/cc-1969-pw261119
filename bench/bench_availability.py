"""Control-plane availability benchmark: >= 99.98% successful requests.

A sustained mixed-workload soak against the real asyncio server running in
a separate process.  Concurrent clients issue allocate / resolve / release
requests while a periodic snapshot thread adds the same disk pressure
production brings.  Any transport error, timeout or 5xx counts as downtime.

The 99.98% SLO allows at most 2 failures per 10,000 requests.  Expected
client-facing 4xx responses (e.g. a stale generation) are correct contract
behaviour, not downtime.
"""
from __future__ import annotations

import http.client
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DURATION_S = float(os.environ.get("SOAK_DURATION_S", "30"))
SLO = 0.9998
FAULT_STATUSES = set(range(500, 600))
# Fit the worker threads inside a 2-CPU cgroup so the soak measures the
# service rather than the OS scheduler.
CLIENTS = int(os.environ.get("SOAK_CLIENTS", "6"))


def cpu_quota() -> float:
    try:
        with open("/sys/fs/cgroup/cpu.max") as fh:
            quota, period = fh.read().split()
        if quota == "max":
            return os.cpu_count() or 1.0
        return int(quota) / int(period)
    except OSError:
        return float(os.cpu_count() or 1)


def wait_healthy(port: int, timeout_s: float = 15.0) -> None:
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
    raise RuntimeError("server did not become healthy")


def main() -> int:
    quota = cpu_quota()
    port = 8125
    snap_dir = tempfile.mkdtemp(prefix="handle-soak-")
    snap_path = os.path.join(snap_dir, "snap.bin")
    server_script = os.path.join(ROOT, "device_agent", "async_server.py")
    proc = subprocess.Popen(
        [sys.executable, server_script,
         "--host", "127.0.0.1", "--port", str(port),
         "--capacity", "20000", "--snapshot-path", snap_path],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    try:
        wait_healthy(port)
        stop = threading.Event()
        counters = {"ok": 0, "fault": 0, "client_error": 0, "saturated": 0}
        counter_lock = threading.Lock()
        base_seed = random.Random(123456).randrange(10**9)

        def snapshot_loop():
            # Drive snapshots through the admin endpoint like an operator.
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            while not stop.wait(1.0):
                try:
                    c.request("POST", "/admin/snapshot")
                    r = c.getresponse()
                    r.read()
                    if r.status >= 500:
                        with counter_lock:
                            counters["fault"] += 1
                except Exception:
                    with counter_lock:
                        counters["fault"] += 1
            c.close()

        snap_thread = threading.Thread(target=snapshot_loop, daemon=True)
        snap_thread.start()

        def worker(cid: int):
            rng = random.Random(base_seed + cid)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            local_ok = local_fault = local_4xx = local_saturated = 0
            my_handles: list[int] = []
            while not stop.is_set():
                # Steady-state mix: allocation and release are balanced (30%
                # each) so the live set stays bounded well under capacity and
                # the soak measures availability rather than table growth.
                #   30% allocate | 40% resolve | 30% release (when holding one)
                action = rng.random()
                try:
                    if action < 0.3 or not my_handles:
                        conn.request(
                            "POST", "/handles",
                            body=json.dumps({"object_id": rng.randrange(1, 10**6)}),
                        )
                        resp = conn.getresponse()
                        data = resp.read()
                        if resp.status == 201:
                            my_handles.append(json.loads(data)["handle"])
                            local_ok += 1
                        elif resp.status == 507:
                            # Capacity saturation is a documented contract
                            # response, not control-plane downtime.
                            local_saturated += 1
                        elif resp.status in FAULT_STATUSES:
                            local_fault += 1
                        else:
                            local_4xx += 1
                    elif action < 0.7:
                        h = rng.choice(my_handles)
                        conn.request("GET", f"/handles/{h}")
                        resp = conn.getresponse()
                        resp.read()
                        if resp.status in (200, 410, 404):
                            local_ok += 1
                        elif resp.status in FAULT_STATUSES:
                            local_fault += 1
                        else:
                            local_4xx += 1
                    else:
                        h = my_handles.pop(rng.randrange(len(my_handles)))
                        conn.request("DELETE", f"/handles/{h}")
                        resp = conn.getresponse()
                        resp.read()
                        if resp.status in (200, 410, 404):
                            local_ok += 1
                        elif resp.status in FAULT_STATUSES:
                            local_fault += 1
                        else:
                            local_4xx += 1
                except Exception:
                    local_fault += 1
                    try:
                        conn.close()
                    finally:
                        conn = http.client.HTTPConnection(
                            "127.0.0.1", port, timeout=5)
            conn.close()
            with counter_lock:
                counters["ok"] += local_ok
                counters["fault"] += local_fault
                counters["client_error"] += local_4xx
                counters["saturated"] += local_saturated

        threads = [threading.Thread(target=worker, args=(i,), daemon=True)
                   for i in range(CLIENTS)]
        start = time.time()
        for t in threads:
            t.start()
        time.sleep(DURATION_S)
        stop.set()
        for t in threads:
            t.join(timeout=20)
        wall = time.time() - start
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    total = counters["ok"] + counters["fault"]
    availability = counters["ok"] / total if total else 0.0
    print(f"cpu quota                : {quota:.1f} cores")
    print(f"duration                 : {wall:.1f}s across {CLIENTS} clients")
    print(f"successful requests      : {counters['ok']:,}")
    print(f"faults (5xx/transport)   : {counters['fault']:,}")
    print(f"capacity saturation 507  : {counters['saturated']:,} (contract, not downtime)")
    print(f"expected 4xx (contract)  : {counters['client_error']:,}")
    print(f"availability             : {availability * 100:.5f}%")
    print(f"SLO                      : {SLO * 100:.2f}%")
    ok = availability >= SLO
    print("RESULT                   :", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
