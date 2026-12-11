"""Core handle-table semantics: packing, staleness and reuse safety."""
import pytest

from device_agent.handles import (
    GEN_MAX,
    SLOT_BITS,
    SLOT_MAX,
    HandleTable,
    InvalidHandleError,
    StaleHandleError,
    pack_handle,
    unpack_handle,
)


def test_pack_unpack_roundtrip_boundaries():
    assert pack_handle(0, 0) == 0
    assert unpack_handle(0) == (0, 0)
    biggest = pack_handle(SLOT_MAX, GEN_MAX)
    assert biggest == (1 << 64) - 1
    assert unpack_handle(biggest) == (SLOT_MAX, GEN_MAX)
    # Bit split: all slot bits set, all generation bits set, no overlap.
    assert SLOT_MAX == (1 << SLOT_BITS) - 1
    assert GEN_MAX == ((1 << 64) - 1) >> SLOT_BITS


def test_pack_rejects_out_of_range():
    with pytest.raises(InvalidHandleError):
        pack_handle(SLOT_MAX + 1, 1)
    with pytest.raises(InvalidHandleError):
        pack_handle(0, GEN_MAX + 1)
    with pytest.raises(InvalidHandleError):
        unpack_handle(-1)
    with pytest.raises(InvalidHandleError):
        unpack_handle(1 << 64)
    with pytest.raises(InvalidHandleError):
        unpack_handle("123")  # type: ignore[arg-type]


def test_zero_handle_never_resolves():
    table = HandleTable(8)
    with pytest.raises(InvalidHandleError):
        table.resolve(0)
    assert table.is_valid(0) is False


def test_resolve_returns_registered_object():
    table = HandleTable(8)
    h = table.allocate(4242)
    slot, object_id = table.resolve(h)
    assert object_id == 4242
    assert unpack_handle(h) == (slot, 1)


def test_stale_handle_after_slot_reuse():
    """The headline guarantee: reuse must invalidate the old client."""
    table = HandleTable(2)
    h1 = table.allocate(100)
    slot1, _ = table.resolve(h1)
    table.release(h1)

    # Slot is free now; the old handle reports a past generation (stale),
    # never silently resolving to nothing or to a future occupant.
    with pytest.raises(StaleHandleError):
        table.resolve(h1)

    h2 = table.allocate(200)
    slot2, object_id = table.resolve(h2)
    assert slot2 == slot1  # the slot was reused
    assert object_id == 200

    # Old handle hits a live slot with a newer generation -> stale, never
    # aliased to object 200.
    with pytest.raises(StaleHandleError):
        table.resolve(h1)
    assert table.is_valid(h1) is False
    assert table.is_valid(h2) is True


def test_generation_advances_each_cycle():
    table = HandleTable(1)
    seen_generations = []
    handle = None
    for expected_gen in range(1, 6):
        handle = table.allocate(expected_gen * 10)
        _, gen = unpack_handle(handle)
        seen_generations.append(gen)
        table.release(handle)
    assert seen_generations == [1, 2, 3, 4, 5]
    # Every historical handle is stale once the slot moved on.
    for gen in range(1, 5):
        old = pack_handle(0, gen)
        with pytest.raises(StaleHandleError):
            table.resolve(old)


def test_double_release_is_stale_not_corruption():
    table = HandleTable(4)
    h = table.allocate(7)
    table.release(h)
    with pytest.raises(StaleHandleError):
        table.release(h)
    # Table stays usable and its counters are coherent.
    assert table.stats()["free"] == 4
    h2 = table.allocate(8)
    assert table.resolve(h2)[1] == 8


def test_handle_beyond_capacity_is_invalid():
    table = HandleTable(4)
    # A syntactically valid handle naming a slot the table does not have.
    foreign = pack_handle(4, 1)
    with pytest.raises(InvalidHandleError):
        table.resolve(foreign)
    with pytest.raises(InvalidHandleError):
        table.release(foreign)


def test_iter_live_matches_occupancy():
    table = HandleTable(8)
    handles = [table.allocate(i) for i in range(5)]
    table.release(handles[2])
    live = list(table.iter_live())
    assert len(live) == 4
    assert {obj for _, _, obj in live} == {0, 1, 3, 4}
