"""Memory budget benchmark: 5,000,000 slots must stay under 280 MiB.

Two footprints are reported:

* *table data* — the four compact C arrays (``array``/``bytearray``).  The
  service stores no per-slot Python objects, so this is the real
  incremental cost of running 5M slots and is independent of client state.
* *process RSS* — measured with handles held in a compact uint64 array,
  i.e. what the service process itself consumes.  (Storing handles as a
  Python ``list`` of ints would add 32 B/handle of *client-side* cost and
  is deliberately not charged to the table.)

Exit code is non-zero if the budget is exceeded, so CI can gate on it.
"""
from __future__ import annotations

import os
import resource
import sys
from array import array

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from device_agent.handles import HandleTable  # noqa: E402

TARGET_SLOTS = 5_000_000
BUDGET_MIB = 280
MIB = 1024 * 1024


def rss_mib() -> float:
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # KiB on Linux
    return rss_kb / 1024


def main() -> int:
    baseline = rss_mib()
    table = HandleTable(TARGET_SLOTS)

    def table_bytes() -> int:
        return (
            len(table._gen) * table._gen.itemsize
            + len(table._obj) * table._obj.itemsize
            + len(table._next_free) * table._next_free.itemsize
            + len(table._status)
        )

    empty_footprint = table_bytes()

    # Occupy half the slots.  Handles live in a compact uint64 array so the
    # measurement reflects service storage, not a Python object per handle.
    handles = array("Q", (0 for _ in range(0)))
    append = handles.append
    for i in range(TARGET_SLOTS // 2):
        append(table.allocate(i))
    assert table.stats()["occupied"] == TARGET_SLOTS // 2
    assert len(handles) == TARGET_SLOTS // 2

    peak = rss_mib()
    delta = peak - baseline
    handles_mib = len(handles) * 8 / MIB

    print(f"capacity                 : {TARGET_SLOTS:,} slots")
    print(f"table arrays, empty      : {empty_footprint / MIB:8.2f} MiB "
          f"({empty_footprint / TARGET_SLOTS:.1f} bytes/slot)")
    print(f"table arrays, 50% used   : {table_bytes() / MIB:8.2f} MiB "
          f"(footprint is fixed; object ids pre-allocated)")
    print(f"compact handle array     : {handles_mib:8.2f} MiB (client state)")
    print(f"RSS baseline (empty proc): {baseline:8.2f} MiB")
    print(f"RSS peak (50% occupied)  : {peak:8.2f} MiB")
    print(f"RSS growth from baseline : {delta:8.2f} MiB")
    print(f"budget                   : {BUDGET_MIB:8d} MiB")

    # The gating metric: table storage plus observed process RSS both fit.
    ok = table_bytes() < BUDGET_MIB * MIB and peak < BUDGET_MIB
    print("RESULT                   :", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
