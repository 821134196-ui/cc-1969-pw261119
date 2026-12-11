"""Generation field reaching its limit: tombstone retirement semantics.

The production limit is 2**41-1 releases per slot; a small injected
``gen_max`` makes the boundary directly testable.
"""
import pytest

from device_agent.handles import (
    GEN_MAX,
    GenerationExhaustedError,
    HandleTable,
    InvalidHandleError,
    StaleHandleError,
    TableFullError,
    pack_handle,
)


def test_default_gen_max_is_full_field_width():
    table = HandleTable(4)
    assert table.gen_max == GEN_MAX


def test_slot_tombstoned_when_generation_exhausted():
    table = HandleTable(2, gen_max=3)
    last_handle = None
    for gen in (1, 2, 3):
        h = table.allocate(gen)
        assert pack_handle(0, gen) == h
        last_handle = h
        if gen < 3:
            table.release(h)

    # Releasing the generation-3 occupant cannot mint generation 4.
    with pytest.raises(GenerationExhaustedError):
        table.release(last_handle)

    stats = table.stats()
    assert stats["tombstones"] == 1
    assert stats["free"] == 1
    assert stats["occupied"] == 0


def test_tombstoned_slot_is_never_reallocated():
    table = HandleTable(2, gen_max=1)
    h = table.allocate(1)
    with pytest.raises(GenerationExhaustedError):
        table.release(h)

    # The other slot is still usable — but releasing it at gen_max=1 would
    # retire it too, so allocate and resolve without releasing.
    h_other = table.allocate(99)
    assert h_other != h
    assert table.resolve(h_other)[1] == 99

    # Only the tombstoned slot remains "free-looking" but it is excluded from
    # the free stack, so allocation now fails with TableFullError.
    with pytest.raises(TableFullError):
        table.allocate(101)


def test_no_handle_ever_resolves_through_tombstone():
    table = HandleTable(1, gen_max=2)
    h1 = table.allocate(1)
    table.release(h1)
    h2 = table.allocate(2)
    with pytest.raises(GenerationExhaustedError):
        table.release(h2)

    # The last live handle, an older stale handle, and zero all fail.
    with pytest.raises(InvalidHandleError):
        table.resolve(h2)
    with pytest.raises(InvalidHandleError):
        table.resolve(h1)
    with pytest.raises(InvalidHandleError):
        table.resolve(0)
    assert table.is_valid(h2) is False


def test_releasing_tombstoned_slot_raises_invalid_not_exhausted_twice():
    table = HandleTable(1, gen_max=1)
    h = table.allocate(1)
    with pytest.raises(GenerationExhaustedError):
        table.release(h)
    # A confused client retrying the release gets a stable INVALID answer.
    with pytest.raises(InvalidHandleError):
        table.release(h)


def test_stale_and_exhaustion_paths_are_distinct_errors():
    table = HandleTable(1, gen_max=4)
    h1 = table.allocate(1)
    table.release(h1)
    h2 = table.allocate(2)
    # Old handle on a live newer occupant is stale, not invalid.
    with pytest.raises(StaleHandleError):
        table.resolve(h1)
    table.release(h2)
    # Now free: old past-generation handles are stale, not invalid.
    with pytest.raises(StaleHandleError):
        table.resolve(h1)
    with pytest.raises(StaleHandleError):
        table.resolve(h2)


def test_invalid_gen_max_construction_rejected():
    with pytest.raises(ValueError):
        HandleTable(4, gen_max=0)
    with pytest.raises(ValueError):
        HandleTable(4, gen_max=GEN_MAX + 1)
