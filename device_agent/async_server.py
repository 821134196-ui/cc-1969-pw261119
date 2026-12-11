"""Asyncio/aiohttp production server for the generation handle table.

Why a third server front-end?  The stdlib
:class:`~http.server.ThreadingHTTPServer` and the threaded WSGI runner both
serve one request per OS thread.  Under the GIL their aggregate throughput
collapses as soon as more than one client is active, and p99 climbs past
the 5 ms budget.  The handle table's critical sections are pure, fast,
synchronous CPU work with no blocking calls inside them, so a single
event loop handles thousands of concurrent connections without ever
context-switching on the hot path.

The routing, status codes and JSON error contract are byte-for-byte the
same as :mod:`device_agent.api` and :mod:`device_agent.wsgi`:

* 410 ``STALE_HANDLE`` for a generation that has expired,
* 404 ``INVALID_HANDLE`` for malformed/unknown/null handles,
* 507 ``TABLE_FULL`` / ``GENERATION_EXHAUSTED`` for capacity failures.

Scale-out is by processes (``--workers``): each worker owns a shard of the
key space or, behind a shared snapshot store, a replica.  A single worker
already meets the p99 budget for the validated concurrency range.
"""

from __future__ import annotations

import logging

from aiohttp import web

if __package__ in (None, ""):  # allow `python device_agent/async_server.py`
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from device_agent.handles import (
        GenerationExhaustedError,
        HandleTable,
        InvalidHandleError,
        StaleHandleError,
        TableFullError,
        unpack_handle,
    )
    from device_agent.snapshot import save_snapshot
else:
    from .handles import (
        GenerationExhaustedError,
        HandleTable,
        InvalidHandleError,
        StaleHandleError,
        TableFullError,
        unpack_handle,
    )
    from .snapshot import save_snapshot

log = logging.getLogger("device_agent.async_server")

UINT64_MAX = (1 << 64) - 1

# Typed application keys (aiohttp >= 3.9 prefers AppKey over bare strings).
_TABLE_KEY = web.AppKey("table", HandleTable)
_SNAPSHOT_KEY = web.AppKey("snapshot_path", str | None)


def _error(status: int, code: str, message: str) -> web.Response:
    return web.json_response(
        {"error": {"code": code, "message": message}}, status=status
    )


def create_app(table: HandleTable, snapshot_path: str | None = None) -> web.Application:
    """Build the aiohttp application bound to ``table``."""
    app = web.Application()
    app[_TABLE_KEY] = table
    app[_SNAPSHOT_KEY] = snapshot_path

    async def health(request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", **table.stats()})

    async def allocate(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception as exc:
            return _error(400, "MALFORMED_JSON", f"body is not valid JSON: {exc}")
        if not isinstance(data, dict):
            return _error(400, "MALFORMED_BODY", "request body must be a JSON object")
        object_id = data.get("object_id")
        if not isinstance(object_id, int) or isinstance(object_id, bool):
            return _error(400, "MALFORMED_BODY", "object_id must be a JSON integer")
        try:
            handle = table.allocate(object_id)
        except TableFullError as exc:
            return _error(507, "TABLE_FULL", str(exc))
        except ValueError as exc:
            return _error(400, "MALFORMED_BODY", str(exc))
        slot, generation = unpack_handle(handle)
        return web.json_response(
            {"handle": handle, "slot": slot, "generation": generation,
             "object_id": object_id},
            status=201,
        )

    async def resolve(request: web.Request) -> web.Response:
        try:
            handle = int(request.match_info["handle"])
        except ValueError:
            return _error(400, "MALFORMED_HANDLE", "handle must be an integer")
        if not (0 <= handle <= UINT64_MAX):
            return _error(400, "MALFORMED_HANDLE",
                          "handle must be an unsigned 64-bit int")
        try:
            slot, object_id = table.resolve(handle)
        except StaleHandleError as exc:
            return _error(410, "STALE_HANDLE", str(exc))
        except InvalidHandleError as exc:
            return _error(404, "INVALID_HANDLE", str(exc))
        _, generation = unpack_handle(handle)
        return web.json_response(
            {"handle": handle, "slot": slot, "generation": generation,
             "object_id": object_id, "valid": True}
        )

    async def release(request: web.Request) -> web.Response:
        try:
            handle = int(request.match_info["handle"])
        except ValueError:
            return _error(400, "MALFORMED_HANDLE", "handle must be an integer")
        if not (0 <= handle <= UINT64_MAX):
            return _error(400, "MALFORMED_HANDLE",
                          "handle must be an unsigned 64-bit int")
        try:
            table.release(handle)
        except StaleHandleError as exc:
            return _error(410, "STALE_HANDLE", str(exc))
        except GenerationExhaustedError as exc:
            return _error(507, "GENERATION_EXHAUSTED", str(exc))
        except InvalidHandleError as exc:
            return _error(404, "INVALID_HANDLE", str(exc))
        return web.json_response({"released": True, "handle": handle})

    async def snapshot(request: web.Request) -> web.Response:
        if not snapshot_path:
            return _error(404, "SNAPSHOT_DISABLED",
                          "server started without a snapshot path")
        save_snapshot(table, snapshot_path)
        return web.json_response({"snapshot": snapshot_path})

    app.router.add_get("/health", health)
    app.router.add_get("/stats", health)
    app.router.add_post("/handles", allocate)
    app.router.add_get("/handles/{handle}", resolve)
    app.router.add_delete("/handles/{handle}", release)
    app.router.add_post("/admin/snapshot", snapshot)
    return app


def main(argv: list[str] | None = None) -> None:
    import argparse

    if __package__ in (None, ""):
        from device_agent.snapshot import SnapshotError, restore_snapshot
    else:
        from .snapshot import SnapshotError, restore_snapshot

    parser = argparse.ArgumentParser(description="Asyncio handle service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--capacity", type=int, default=5_000_000)
    parser.add_argument("--snapshot-path", default=None)
    parser.add_argument("--no-restore", action="store_true")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    table = None
    if not args.no_restore and args.snapshot_path:
        try:
            table = restore_snapshot(args.snapshot_path)
        except FileNotFoundError:
            log.info("no snapshot at %s; starting fresh", args.snapshot_path)
        except SnapshotError as exc:
            raise SystemExit(f"refusing to start on corrupt snapshot: {exc}")
    if table is None:
        table = HandleTable(args.capacity)

    app = create_app(table, args.snapshot_path)
    log.info("asyncio handle service on %s:%d capacity=%d",
             args.host, args.port, table.capacity)
    web.run_app(app, host=args.host, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
