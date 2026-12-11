"""Device agent external handle service.

A generation-tagged handle table: external clients hold an opaque 64-bit
handle encoding (slot, generation).  When a slot is released and reused, any
handle carrying the old generation fails resolution with ``StaleHandleError``
instead of aliasing the new occupant.
"""

from .handles import (
    HandleTable,
    InvalidHandleError,
    StaleHandleError,
    TableFullError,
    GenerationExhaustedError,
    pack_handle,
    unpack_handle,
)
from .snapshot import SnapshotError, save_snapshot, restore_snapshot

__all__ = [
    "HandleTable",
    "InvalidHandleError",
    "StaleHandleError",
    "TableFullError",
    "GenerationExhaustedError",
    "SnapshotError",
    "pack_handle",
    "unpack_handle",
    "save_snapshot",
    "restore_snapshot",
]
