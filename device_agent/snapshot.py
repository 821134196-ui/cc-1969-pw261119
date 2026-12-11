"""Binary snapshots and crash recovery for :class:`HandleTable`.

On-disk layout (little-endian, all integers unsigned):

================  ===========  ===============================================
field             size         meaning
================  ===========  ===============================================
magic             8 bytes      ``b'DAHNDL01'``
capacity          uint32       table capacity
gen_max           uint64       per-slot generation limit
free_head         uint32       head slot of the free stack (NIL if empty)
free_count        uint32       number of free slots
tomb_count        uint32       number of tombstoned slots
reserved          uint32       zeroed, forward-compatible padding
status[]          capacity     one state byte per slot
generation[]      4 * capacity uint32 per slot
object_id[]       4 * capacity uint32 per slot
next_free[]       4 * capacity uint32 per slot
================  ===========  ===============================================

The lock is held only long enough to copy the arrays; disk writes happen
without the table lock so snapshots never stall the query path.

Writes go to a temporary file followed by ``os.replace`` so a crash never
leaves a half-written snapshot behind.  Restore re-validates every table
invariant and refuses corrupted files with :class:`SnapshotError`.
"""

from __future__ import annotations

import os
import tempfile
from array import array

from .handles import (
    NIL,
    STATUS_FREE,
    STATUS_OCCUPIED,
    STATUS_TOMBSTONED,
    HandleTable,
)

MAGIC = b"DAHNDL01"
HEADER_SIZE = 8 + 4 + 8 + 4 * 3 + 4  # 36 bytes
_SUPPORTED_VERSION_LAYOUT = 1


class SnapshotError(Exception):
    """The snapshot file is missing, truncated or fails invariant checks."""


def save_snapshot(table: HandleTable, path: str) -> None:
    """Write an atomic snapshot of ``table`` to ``path``."""
    # Short critical section: copy the arrays, then do all disk I/O lock-free.
    with table._lock:
        snapshot = (
            table.capacity,
            table.gen_max,
            table._free_head,
            table._free_count,
            table._tomb_count,
            bytearray(table._status),
            array("I", table._gen),
            array("I", table._obj),
            array("I", table._next_free),
        )
    capacity, gen_max, free_head, free_count, tomb_count, status, gen, obj, nf = snapshot

    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(prefix=".handle-snap-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            header = (
                MAGIC
                + capacity.to_bytes(4, "little")
                + gen_max.to_bytes(8, "little")
                + free_head.to_bytes(4, "little")
                + free_count.to_bytes(4, "little")
                + tomb_count.to_bytes(4, "little")
                + (0).to_bytes(4, "little")
            )
            assert len(header) == HEADER_SIZE
            fh.write(header)
            fh.write(bytes(status))
            gen.tofile(fh)
            obj.tofile(fh)
            nf.tofile(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        # Make sure the directory entry itself is durable.
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise


def _read_exact(fh, size: int, what: str) -> bytes:
    chunk = fh.read(size)
    if len(chunk) != size:
        raise SnapshotError(f"truncated snapshot while reading {what}")
    return chunk


def restore_snapshot(path: str) -> HandleTable:
    """Rebuild a :class:`HandleTable` from a snapshot written by
    :func:`save_snapshot`, validating all invariants before returning."""
    try:
        fh = open(path, "rb")
    except FileNotFoundError:
        raise
    with fh:
        magic = _read_exact(fh, 8, "magic")
        if magic != MAGIC:
            raise SnapshotError("bad magic: not a handle-table snapshot")
        capacity = int.from_bytes(_read_exact(fh, 4, "capacity"), "little")
        gen_max = int.from_bytes(_read_exact(fh, 8, "gen_max"), "little")
        free_head = int.from_bytes(_read_exact(fh, 4, "free_head"), "little")
        free_count = int.from_bytes(_read_exact(fh, 4, "free_count"), "little")
        tomb_count = int.from_bytes(_read_exact(fh, 4, "tomb_count"), "little")
        _read_exact(fh, 4, "reserved")

        if capacity == 0 or capacity > (1 << 32) - 1:
            raise SnapshotError(f"illegal capacity {capacity}")
        if not (1 <= gen_max <= (1 << 41) - 1):
            raise SnapshotError(f"illegal gen_max {gen_max}")

        status_raw = _read_exact(fh, capacity, "status array")
        status = bytearray(status_raw)

        try:
            gen = array("I")
            gen.fromfile(fh, capacity)
            obj = array("I")
            obj.fromfile(fh, capacity)
            next_free = array("I")
            next_free.fromfile(fh, capacity)
        except (EOFError, ValueError) as exc:
            # EOFError: fewer items than requested; ValueError: a partial
            # trailing item whose byte count is not a multiple of the width.
            raise SnapshotError(f"truncated snapshot array: {exc}") from exc
        trailing = fh.read(1)
        if trailing:
            raise SnapshotError("snapshot contains trailing garbage")

    table = HandleTable(capacity, gen_max=gen_max)
    table._status = status
    table._gen = gen
    table._obj = obj
    table._next_free = next_free
    table._free_head = free_head
    table._free_count = free_count
    table._tomb_count = tomb_count

    _validate_restored(table)
    return table


def _validate_restored(table: HandleTable) -> None:
    """Re-check every structural invariant of a restored table."""
    cap = table.capacity
    seen_free = 0
    seen_occupied = 0
    seen_tomb = 0
    on_free_stack = bytearray(cap)

    slot = table._free_head
    while slot != NIL:
        if slot >= cap:
            raise SnapshotError(f"free stack references slot {slot} >= capacity")
        if on_free_stack[slot]:
            raise SnapshotError(f"free stack cycles through slot {slot}")
        on_free_stack[slot] = 1
        if table._status[slot] != STATUS_FREE:
            raise SnapshotError(f"slot {slot} on free stack is not marked free")
        if table._next_free[slot] == slot:
            raise SnapshotError(f"free stack self-loop at slot {slot}")
        seen_free += 1
        slot = table._next_free[slot]

    for i in range(cap):
        st = table._status[i]
        if st == STATUS_FREE:
            if not on_free_stack[i]:
                raise SnapshotError(f"free slot {i} missing from free stack")
            if table._obj[i] != NIL:
                raise SnapshotError(f"free slot {i} still references an object")
        elif st == STATUS_OCCUPIED:
            seen_occupied += 1
            if table._gen[i] == 0:
                raise SnapshotError(f"occupied slot {i} has generation 0")
            if table._obj[i] == NIL:
                raise SnapshotError(f"occupied slot {i} has no object")
            if table._next_free[i] != NIL:
                raise SnapshotError(f"occupied slot {i} linked into free stack")
        elif st == STATUS_TOMBSTONED:
            seen_tomb += 1
            if on_free_stack[i]:
                raise SnapshotError(f"tombstoned slot {i} linked into free stack")
            if table._next_free[i] != NIL:
                raise SnapshotError(f"tombstoned slot {i} has free-list link")
        else:
            raise SnapshotError(f"slot {i} has invalid status byte {st}")

    if seen_free != table._free_count:
        raise SnapshotError(
            f"free_count {table._free_count} != reachable free slots {seen_free}"
        )
    if seen_tomb != table._tomb_count:
        raise SnapshotError(
            f"tomb_count {table._tomb_count} != tombstoned slots {seen_tomb}"
        )
    if seen_free + seen_occupied + seen_tomb != cap:
        raise SnapshotError("slot state counts do not sum to capacity")
