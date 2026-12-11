"""Generation-tagged handle table.

An external handle is an opaque 64-bit unsigned integer packing a *slot
index* and a *generation*::

    handle = (generation << SLOT_BITS) | slot

Slot 0's generation 0 is reserved: an occupied slot always stores a positive
generation, so a zero handle can never resolve to a live object.

Releasing a slot increments its generation and links the slot back onto the
free stack *with the incremented value retained*.  When the slot is reused,
the new occupant receives that newer generation, while every handle minted
for the previous occupant carries the older one and resolution fails with
:class:`StaleHandleError` instead of aliasing the new object.

When a slot's live generation would exceed ``GEN_MAX`` the slot is
*tombstoned*: it is removed from the free list forever and no handle can
ever resolve through it.  This closes the generation-wrap (ABA) hazard.

Per-slot storage is three uint32 arrays plus one status byte; 5,000,000
slots occupy roughly 65 MB — see ``bench/bench_memory.py``.
"""

from __future__ import annotations

import threading
from array import array

# 23 slot bits => 8,388,608 addressable slots, covering the 5,000,000-slot
# deployment target with headroom.
SLOT_BITS = 23
GEN_BITS = 64 - SLOT_BITS
SLOT_MAX = (1 << SLOT_BITS) - 1
GEN_MAX = (1 << GEN_BITS) - 1

# Sentinel for "no next free slot" / "no object".  Larger than any legal slot
# index or object id (legal values are <= SLOT_MAX < NIL).
NIL = (1 << 32) - 1
UINT32_MAX = NIL

# Slot lifecycle states.
STATUS_FREE = 0
STATUS_OCCUPIED = 1
STATUS_TOMBSTONED = 2

# Per-slot flag bits used by the snapshot format.
FLAG_FREE = 0x01
FLAG_TOMBSTONE = 0x02


class HandleError(Exception):
    """Base class for every handle resolution failure."""


class InvalidHandleError(HandleError):
    """The handle is malformed (out-of-range bits) or names an empty/tombstoned slot."""


class StaleHandleError(HandleError):
    """The handle's slot is live but occupied by a newer generation."""


class TableFullError(HandleError):
    """No free (and not-yet-tombstoned) slot remains."""


class GenerationExhaustedError(HandleError):
    """A slot reached GEN_MAX releases and was retired as a tombstone."""


def pack_handle(slot: int, generation: int) -> int:
    """Pack ``(slot, generation)`` into one 64-bit unsigned handle."""
    if not (0 <= slot <= SLOT_MAX):
        raise InvalidHandleError(f"slot {slot} out of range")
    if not (0 <= generation <= GEN_MAX):
        raise InvalidHandleError(f"generation {generation} out of range")
    return (generation << SLOT_BITS) | slot


def unpack_handle(handle: int) -> tuple[int, int]:
    """Inverse of :func:`pack_handle` with full 64-bit range validation."""
    if not isinstance(handle, int) or not (0 <= handle <= (1 << 64) - 1):
        raise InvalidHandleError("handle must be an unsigned 64-bit integer")
    return handle & SLOT_MAX, handle >> SLOT_BITS


class HandleTable:
    """Fixed-capacity, thread-safe generation handle table."""

    def __init__(self, capacity: int, gen_max: int | None = None):
        if not isinstance(capacity, int) or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        if capacity > SLOT_MAX + 1:
            raise ValueError(f"capacity {capacity} exceeds {SLOT_MAX + 1}")
        # Production uses the full 41-bit field; tests inject a small limit so
        # the tombstone path is exercisable without 2**41 releases.
        if gen_max is None:
            gen_max = GEN_MAX
        if not (1 <= gen_max <= GEN_MAX):
            raise ValueError(f"gen_max must be within [1, {GEN_MAX}]")
        self.capacity = capacity
        self.gen_max = gen_max
        # Generation semantics per slot state:
        #   free       -> next generation that allocate() will hand out
        #                 (0 only for a pristine, never-used slot)
        #   occupied   -> the live generation the current handle carries
        #   tombstoned -> 0
        self._gen = array("I", [0]) * capacity
        # Object id per occupied slot; UINT32_MAX when none.
        self._obj = array("I", [UINT32_MAX]) * capacity
        # Intrusive free stack: for a free slot, the next free slot index;
        # NIL for occupied/tombstoned slots and the bottom of the stack.
        self._next_free = array("I", [NIL]) * capacity
        # Lifecycle state byte per slot.  All slots start free.
        self._status = bytearray([STATUS_FREE]) * capacity
        # Initial free stack: capacity-1 -> ... -> 0 -> NIL (pop returns 0).
        for i in range(capacity - 1):
            self._next_free[i] = i + 1
        self._free_head = 0
        self._free_count = capacity
        self._tomb_count = 0
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ stats

    def stats(self) -> dict:
        with self._lock:
            return {
                "capacity": self.capacity,
                "occupied": self.capacity - self._free_count - self._tomb_count,
                "free": self._free_count,
                "tombstones": self._tomb_count,
            }

    # ------------------------------------------------------------- allocation

    def allocate(self, object_id: int) -> int:
        """Allocate a slot for ``object_id`` and return a fresh handle.

        Raises :class:`TableFullError` when every slot is occupied or
        tombstoned.
        """
        if not isinstance(object_id, int) or not (0 <= object_id < UINT32_MAX):
            raise ValueError("object_id must fit in uint32 and not be NIL")
        with self._lock:
            slot = self._free_head
            if slot == NIL:
                raise TableFullError("handle table exhausted")
            # Pristine slots carry 0; their first live generation is 1.
            # Reused free slots carry the generation reserved on last release.
            gen = self._gen[slot]
            if gen == 0:
                gen = 1
            self._free_head = self._next_free[slot]
            self._next_free[slot] = NIL
            self._status[slot] = STATUS_OCCUPIED
            self._gen[slot] = gen
            self._obj[slot] = object_id
            self._free_count -= 1
            return pack_handle(slot, gen)

    # ------------------------------------------------------------- resolution

    def resolve(self, handle: int) -> tuple[int, int]:
        """Return ``(slot, object_id)`` for a currently-valid handle.

        Error classification:

        * :class:`InvalidHandleError` — malformed handle, the null handle
          (generation 0), a never-issued future generation, an empty slot
          that has never held an object, or a tombstoned slot.
        * :class:`StaleHandleError` — the handle names a generation that was
          issued in the past but has since been released, whether or not the
          slot has already been reused.  Such a handle can never alias a
          newer occupant.
        """
        slot, gen = unpack_handle(handle)
        with self._lock:
            if slot >= self.capacity:
                raise InvalidHandleError(f"slot {slot} beyond capacity")
            if gen == 0:
                raise InvalidHandleError("generation 0 is the null handle")
            status = self._status[slot]
            if status == STATUS_TOMBSTONED:
                raise InvalidHandleError(f"slot {slot} is tombstoned")
            current = self._gen[slot]
            if status == STATUS_OCCUPIED:
                if gen == current:
                    return slot, self._obj[slot]
                if gen < current:
                    raise StaleHandleError(
                        f"handle generation {gen} expired; slot {slot} is at "
                        f"generation {current}"
                    )
                raise InvalidHandleError(
                    f"generation {gen} was never issued on slot {slot} "
                    f"(live generation {current})"
                )
            # Free slot.  ``current`` is the generation that will be handed
            # out next; 0 only on a pristine, never-used slot.
            if current == 0:
                raise InvalidHandleError(f"slot {slot} has never been occupied")
            if gen <= current:
                raise StaleHandleError(
                    f"handle generation {gen} expired; slot {slot} is free and "
                    f"will next issue generation {current}"
                )
            raise InvalidHandleError(
                f"generation {gen} was never issued on slot {slot} "
                f"(next free generation {current})"
            )

    def is_valid(self, handle: int) -> bool:
        """Non-raising counterpart of :meth:`resolve`."""
        try:
            self.resolve(handle)
            return True
        except HandleError:
            return False

    # ---------------------------------------------------------------- release

    def release(self, handle: int) -> None:
        """Release the slot named by ``handle`` and advance its generation.

        Repeating a release with the same handle raises
        :class:`StaleHandleError` (the slot has already advanced).  If the
        live generation was GEN_MAX the slot is tombstoned and
        :class:`GenerationExhaustedError` is raised instead.
        """
        slot, gen = unpack_handle(handle)
        with self._lock:
            if slot >= self.capacity:
                raise InvalidHandleError(f"slot {slot} beyond capacity")
            if gen == 0:
                raise InvalidHandleError("generation 0 is the null handle")
            status = self._status[slot]
            if status == STATUS_TOMBSTONED:
                raise InvalidHandleError(f"slot {slot} is tombstoned")
            if status == STATUS_FREE:
                next_gen = self._gen[slot]
                if next_gen != 0 and gen < next_gen:
                    raise StaleHandleError(
                        f"handle generation {gen} expired; slot {slot} is free "
                        f"and will next issue generation {next_gen}"
                    )
                raise InvalidHandleError(
                    f"slot {slot} holds no live object for generation {gen}"
                )
            current = self._gen[slot]
            if current != gen:
                if gen < current:
                    raise StaleHandleError(
                        f"handle generation {gen} expired; slot {slot} is at "
                        f"generation {current}"
                    )
                raise InvalidHandleError(
                    f"generation {gen} was never issued on slot {slot}"
                )
            self._obj[slot] = UINT32_MAX
            if current >= self.gen_max:
                # Retire the slot: never reallocate, never accept a handle.
                self._status[slot] = STATUS_TOMBSTONED
                self._gen[slot] = 0
                self._next_free[slot] = NIL
                self._tomb_count += 1
                raise GenerationExhaustedError(
                    f"slot {slot} reached generation limit gen_max={self.gen_max}"
                )
            # Reserve the next generation on the free slot so reuse can never
            # re-issue a generation any past client has seen.
            self._gen[slot] = current + 1
            self._next_free[slot] = self._free_head
            self._status[slot] = STATUS_FREE
            self._free_head = slot
            self._free_count += 1

    # ------------------------------------------------------------- iteration

    def iter_live(self):
        """Yield ``(slot, generation, object_id)`` for every occupied slot."""
        with self._lock:
            for slot in range(self.capacity):
                if self._status[slot] == STATUS_OCCUPIED:
                    yield slot, self._gen[slot], self._obj[slot]
