"""Empty-slot lookup: free-stack discipline under every churn pattern."""
import random

import pytest

from device_agent.handles import (
    HandleTable,
    TableFullError,
    unpack_handle,
)


def test_fresh_table_fills_every_slot_exactly_once():
    table = HandleTable(16)
    slots_used = set()
    for object_id in range(16):
        h = table.allocate(object_id)
        slot, gen = unpack_handle(h)
        assert gen == 1  # pristine slots always start at generation 1
        slots_used.add(slot)
    assert slots_used == set(range(16))
    assert table.stats()["free"] == 0
    with pytest.raises(TableFullError):
        table.allocate(999)


def test_released_slot_is_returned_to_pool():
    table = HandleTable(4)
    handles = [table.allocate(i) for i in range(4)]
    table.release(handles[1])
    table.release(handles[3])
    stats = table.stats()
    assert stats["free"] == 2 and stats["occupied"] == 2

    recycled_slots = set()
    h = table.allocate(10)
    recycled_slots.add(unpack_handle(h)[0])
    h = table.allocate(11)
    recycled_slots.add(unpack_handle(h)[0])
    # LIFO: most recently released slot comes out first, but both freed slots
    # are the ones reused.
    assert recycled_slots == {1, 3}
    assert table.stats()["free"] == 0
    with pytest.raises(TableFullError):
        table.allocate(12)


def test_no_slot_handed_out_twice_while_occupied():
    table = HandleTable(32)
    rng = random.Random(7)
    occupied: dict[int, int] = {}  # slot -> handle
    for step in range(20_000):
        if occupied and rng.random() < 0.5:
            slot = rng.choice(list(occupied))
            table.release(occupied.pop(slot))
        else:
            try:
                h = table.allocate(step)
            except TableFullError:
                continue
            slot, _ = unpack_handle(h)
            assert slot not in occupied, f"slot {slot} double-allocated at step {step}"
            occupied[slot] = h
        stats = table.stats()
        assert stats["occupied"] == len(occupied)
        assert stats["free"] + stats["occupied"] + stats["tombstones"] == 32


def test_tombstoned_slot_skipped_by_free_lookup():
    table = HandleTable(4, gen_max=1)
    h0 = table.allocate(0)
    # Retire slot 0.
    with pytest.raises(Exception):
        table.release(h0)
    # Remaining three slots allocate normally in some order, never slot 0.
    seen = set()
    for i in range(3):
        h = table.allocate(i + 1)
        slot, _ = unpack_handle(h)
        assert slot != 0
        seen.add(slot)
    assert seen == {1, 2, 3}
    with pytest.raises(TableFullError):
        table.allocate(99)


def test_alternating_single_slot_keeps_free_count_coherent():
    table = HandleTable(1)
    for cycle in range(1_000):
        h = table.allocate(cycle)
        assert table.stats()["free"] == 0
        table.release(h)
        assert table.stats()["free"] == 1
    assert table.stats()["occupied"] == 0
