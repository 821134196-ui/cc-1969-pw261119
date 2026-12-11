"""Service snapshot save and restore, including corruption rejection."""
import os

import pytest

from device_agent.handles import (
    GEN_MAX,
    GenerationExhaustedError,
    HandleTable,
    InvalidHandleError,
    StaleHandleError,
    unpack_handle,
)
from device_agent.snapshot import SnapshotError, restore_snapshot, save_snapshot


def _mixed_table(capacity: int = 16, gen_max: int | None = None) -> HandleTable:
    table = HandleTable(capacity, **({"gen_max": gen_max} if gen_max else {}))
    handles = [table.allocate(100 + i) for i in range(capacity)]
    table.release(handles[2])
    table.release(handles[5])
    fresh = table.allocate(900)  # reuses one freed slot at a newer generation
    table.release(fresh)
    return table


def test_roundtrip_preserves_every_state(tmp_path):
    table = _mixed_table()
    before = table.stats()
    live_before = list(table.iter_live())
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)

    restored = restore_snapshot(path)
    assert restored.capacity == table.capacity
    assert restored.gen_max == table.gen_max
    assert restored.stats() == before
    assert list(restored.iter_live()) == live_before

    # All handles that were live before the snapshot stay live afterwards.
    for slot, gen, object_id in live_before:
        handle = (gen << 23) | slot
        assert restored.resolve(handle) == (slot, object_id)


def test_staleness_survives_snapshot_restore(tmp_path):
    table = HandleTable(8)
    h1 = table.allocate(77)
    table.release(h1)
    h2 = table.allocate(88)  # reused slot, generation 2
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)

    restored = restore_snapshot(path)
    assert restored.resolve(h2)[1] == 88
    with pytest.raises(StaleHandleError):
        restored.resolve(h1)


def test_tombstones_survive_snapshot_restore(tmp_path):
    table = HandleTable(4, gen_max=2)
    h = table.allocate(1)
    table.release(h)
    h = table.allocate(2)
    with pytest.raises(GenerationExhaustedError):
        table.release(h)
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)

    restored = restore_snapshot(path)
    assert restored.stats()["tombstones"] == 1
    with pytest.raises(InvalidHandleError):
        restored.resolve(h)
    # Tombstoned slot stays out of the free pool after restore.
    h2 = restored.allocate(5)
    h3 = restored.allocate(6)
    h4 = restored.allocate(7)
    from device_agent.handles import TableFullError
    with pytest.raises(TableFullError):
        restored.allocate(8)


def test_restore_rejects_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        restore_snapshot(str(tmp_path / "nope.bin"))


def test_restore_rejects_bad_magic(tmp_path):
    path = str(tmp_path / "bad.bin")
    with open(path, "wb") as fh:
        fh.write(b"NOTAHNDL" + os.urandom(64))
    with pytest.raises(SnapshotError, match="magic"):
        restore_snapshot(path)


def test_restore_rejects_truncation(tmp_path):
    table = _mixed_table(capacity=8)
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)
    raw = open(path, "rb").read()
    # Cut the tail off at several points; every cut must be detected.
    for cut in (len(raw) - 1, len(raw) - 40, 36, 20):
        damaged = str(tmp_path / f"cut-{cut}.bin")
        with open(damaged, "wb") as fh:
            fh.write(raw[:cut])
        with pytest.raises(SnapshotError):
            restore_snapshot(damaged)


def test_restore_rejects_trailing_garbage(tmp_path):
    table = HandleTable(4)
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)
    damaged = str(tmp_path / "extra.bin")
    with open(path, "rb") as src, open(damaged, "wb") as dst:
        dst.write(src.read())
        dst.write(b"\x00")
    with pytest.raises(SnapshotError, match="trailing"):
        restore_snapshot(damaged)


def test_restore_rejects_tampered_invariants(tmp_path):
    table = _mixed_table(capacity=8)
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)
    raw = bytearray(open(path, "rb").read())

    # 1. Forge a free_count that does not match the reachable free stack.
    tampered = bytearray(raw)
    tampered[8 + 8 + 4] = 255  # free_head+8..: free_count field
    p1 = str(tmp_path / "tamper-count.bin")
    open(p1, "wb").write(tampered)
    with pytest.raises(SnapshotError):
        restore_snapshot(p1)

    # 2. Mark an occupied slot free without linking it into the stack.
    from device_agent.snapshot import HEADER_SIZE
    tampered = bytearray(raw)
    tampered[HEADER_SIZE] = 0  # status of slot 0 -> FREE
    p2 = str(tmp_path / "tamper-status.bin")
    open(p2, "wb").write(tampered)
    with pytest.raises(SnapshotError):
        restore_snapshot(p2)

    # 3. Corrupt gen_max.
    tampered = bytearray(raw)
    tampered[8:16] = (0).to_bytes(8, "little")
    p3 = str(tmp_path / "tamper-genmax.bin")
    open(p3, "wb").write(tampered)
    with pytest.raises(SnapshotError):
        restore_snapshot(p3)


def test_save_is_atomic_no_partial_file_on_failure(tmp_path, monkeypatch):
    table = HandleTable(4)
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)

    real_replace = os.replace

    def boom(src, dst):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        save_snapshot(table, path)
    # The previous good snapshot is untouched and still restorable.
    restored = restore_snapshot(path)
    assert restored.capacity == 4
    # No temp files left behind.
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".handle-snap-")]


def test_save_then_mutate_then_restore_keeps_point_in_time(tmp_path):
    table = HandleTable(8)
    h = table.allocate(1)
    path = str(tmp_path / "snap.bin")
    save_snapshot(table, path)
    table.release(h)
    table.allocate(2)  # mutate after the snapshot

    restored = restore_snapshot(path)
    # Snapshot reflects the earlier state: generation-1 handle still valid.
    assert restored.resolve(h) == (unpack_handle(h)[0], 1)
