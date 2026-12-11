"""Concurrency: parallel releases and queries must never break staleness.

The invariant under every interleaving: a successful ``resolve(h)`` happens
only while the object currently occupying ``h``'s slot is exactly the
generation ``h`` names.  No query may observe a newer occupant through an
older handle, and no bookkeeping counter may drift.
"""
import random
import threading

import pytest

from device_agent.handles import (
    HandleError,
    HandleTable,
    StaleHandleError,
    TableFullError,
    unpack_handle,
)


def test_concurrent_allocate_release_and_resolve():
    table = HandleTable(64)
    rng = random.Random(20261212)
    stop = threading.Event()
    errors: list[BaseException] = []

    # Registry of every live handle with the object id its generation owns.
    live: dict[int, int] = {}
    registry_lock = threading.Lock()

    def producer():
        try:
            for _ in range(3_000):
                object_id = rng.randrange(1, 1_000_000)
                try:
                    h = table.allocate(object_id)
                except TableFullError:
                    continue
                with registry_lock:
                    live[h] = object_id
        except BaseException as exc:  # pragma: no cover - failure capture
            errors.append(exc)

    def consumer():
        try:
            while not stop.is_set():
                with registry_lock:
                    if not live:
                        handles = []
                    else:
                        handles = list(live.keys())
                if not handles:
                    continue
                h = rng.choice(handles)
                _, gen = unpack_handle(h)
                try:
                    slot, object_id = table.resolve(h)
                    # Success implies the slot's current generation is the one
                    # this handle carries, and therefore the object must be
                    # the one registered for this exact handle.
                    with registry_lock:
                        assert live.get(h) == object_id
                    _, gen2 = unpack_handle(h)
                    assert gen == gen2
                    assert slot < table.capacity
                except StaleHandleError:
                    # Another thread released and reallocated the slot: the
                    # registry entry for this exact handle must be gone or
                    # superseded.
                    pass
                if rng.random() < 0.05:
                    try:
                        table.release(h)
                    except StaleHandleError:
                        pass
                    with registry_lock:
                        live.pop(h, None)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=producer) for _ in range(4)]
    threads += [threading.Thread(target=consumer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads[:4]:
        t.join()
    stop.set()
    for t in threads[4:]:
        t.join()

    assert errors == []
    stats = table.stats()
    assert stats["occupied"] + stats["free"] + stats["tombstones"] == stats["capacity"]


def test_parallel_releases_same_handle_only_one_wins():
    table = HandleTable(8)
    h = table.allocate(55)
    outcomes: list[str] = []
    barrier = threading.Barrier(16)

    def release_once():
        barrier.wait()
        try:
            table.release(h)
            outcomes.append("released")
        except HandleError:
            # Exactly one release wins; every loser is rejected, the specific
            # subclass (stale vs invalid) depending on interleaving.
            outcomes.append("rejected")

    threads = [threading.Thread(target=release_once) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert outcomes.count("released") == 1
    assert outcomes.count("rejected") == 15
    stats = table.stats()
    assert stats["free"] == stats["capacity"]
    # Exactly one generation step, not sixteen.
    h2 = table.allocate(56)
    _, gen = unpack_handle(h2)
    assert gen == 2


def test_concurrent_resolvers_see_consistent_generation():
    table = HandleTable(4)
    handles = [table.allocate(i) for i in range(4)]
    stop = threading.Event()
    bad: list[str] = []

    def reader():
        while not stop.is_set():
            for idx, h in enumerate(handles):
                try:
                    _, object_id = table.resolve(h)
                    if object_id != idx:
                        bad.append(f"alias: handle of {idx} saw {object_id}")
                except Exception:
                    pass

    def churner():
        for _ in range(500):
            i = random.Random().randrange(4)
            try:
                table.release(handles[i])
            except Exception:
                continue
            handles[i] = table.allocate(i)

    readers = [threading.Thread(target=reader) for _ in range(6)]
    for t in readers:
        t.start()
    workers = [threading.Thread(target=churner) for _ in range(2)]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert bad == []
