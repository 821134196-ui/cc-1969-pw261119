"""WSGI entry point and waitress runner for the handle service.

The stdlib :mod:`http.server` implementation in :mod:`device_agent.api`
spends most of its time in per-request HTTP parsing and thread hand-offs,
which pushes p99 above the 5 ms budget under concurrency.  This module
exposes the same routes through a minimal WSGI application served by
waitress: mature keep-alive connection handling and an efficient thread
pool, with no framework layer between the socket and the handle table.

The JSON error contract (including HTTP 410 ``STALE_HANDLE``) is identical
to :mod:`device_agent.api`.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

from .handles import (
    GenerationExhaustedError,
    HandleTable,
    InvalidHandleError,
    StaleHandleError,
    TableFullError,
    unpack_handle,
)
from .snapshot import save_snapshot

log = logging.getLogger("device_agent.wsgi")

UINT64_MAX = (1 << 64) - 1

# (status, machine-readable code) pairs.
_BAD_REQUEST = (400, "MALFORMED")
_NOT_FOUND = (404, "NOT_FOUND")
_STALE = (410, "STALE_HANDLE")
_INVALID = (404, "INVALID_HANDLE")
_FULL = (507, "TABLE_FULL")
_EXHAUSTED = (507, "GENERATION_EXHAUSTED")
_INTERNAL = (500, "INTERNAL_ERROR")


class HandleWSGIApp:
    """Callable WSGI application wrapping a :class:`HandleTable`."""

    def __init__(self, table: HandleTable, snapshot_path: str | None = None):
        self.table = table
        self.snapshot_path = snapshot_path

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _json(start_response, status: int, payload: dict):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        start_response(
            f"{status} {_REASON.get(status, 'OK')}",
            [("Content-Type", "application/json"),
             ("Content-Length", str(len(body)))],
        )
        return [body]

    def _error(self, start_response, pair, message: str):
        status, code = pair
        return self._json(start_response, status,
                          {"error": {"code": code, "message": message}})

    # ------------------------------------------------------------- routing

    def __call__(self, environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = urlparse(environ.get("SCRIPT_NAME", "") + environ.get("PATH_INFO", "")).path

        try:
            if method == "GET" and path == "/health":
                stats = self.table.stats()
                return self._json(start_response, 200,
                                  {"status": "ok", **stats})
            if method == "GET" and path == "/stats":
                return self._json(start_response, 200, self.table.stats())
            if method == "POST" and path == "/handles":
                return self._allocate(environ, start_response)
            if method == "POST" and path == "/admin/snapshot":
                return self._snapshot(start_response)
            if method == "GET" and path.startswith("/handles/"):
                return self._resolve(path, start_response)
            if method == "DELETE" and path.startswith("/handles/"):
                return self._release(path, start_response)
            return self._error(start_response, _NOT_FOUND, f"unknown route {path}")
        except _Malformed as exc:
            return self._error(start_response, (400, exc.code), str(exc))
        except Exception as exc:  # pragma: no cover - defensive catch-all
            log.exception("unhandled error")
            return self._error(start_response, _INTERNAL, str(exc))

    # ------------------------------------------------------------- actions

    def _read_body(self, environ) -> dict:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError as exc:
            raise _Malformed("MALFORMED_BODY", str(exc))
        if length <= 0:
            return {}
        raw = environ["wsgi.input"].read(length)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _Malformed("MALFORMED_JSON", f"body is not valid JSON: {exc}")
        if not isinstance(data, dict):
            raise _Malformed("MALFORMED_BODY", "request body must be a JSON object")
        return data

    @staticmethod
    def _handle_from_path(path: str) -> int:
        tail = path.rsplit("/", 1)[-1]
        try:
            handle = int(tail, 10)
        except ValueError:
            raise _Malformed("MALFORMED_HANDLE", f"{tail!r} is not an integer handle")
        if not (0 <= handle <= UINT64_MAX):
            raise _Malformed("MALFORMED_HANDLE",
                             "handle must be an unsigned 64-bit int")
        return handle

    def _allocate(self, environ, start_response):
        data = self._read_body(environ)
        object_id = data.get("object_id")
        if not isinstance(object_id, int) or isinstance(object_id, bool):
            raise _Malformed("MALFORMED_BODY", "object_id must be a JSON integer")
        try:
            handle = self.table.allocate(object_id)
        except TableFullError as exc:
            return self._error(start_response, _FULL, str(exc))
        except ValueError as exc:
            raise _Malformed("MALFORMED_BODY", str(exc))
        slot, generation = unpack_handle(handle)
        return self._json(start_response, 201, {
            "handle": handle, "slot": slot,
            "generation": generation, "object_id": object_id,
        })

    def _resolve(self, path, start_response):
        handle = self._handle_from_path(path)
        try:
            slot, object_id = self.table.resolve(handle)
        except StaleHandleError as exc:
            return self._error(start_response, _STALE, str(exc))
        except InvalidHandleError as exc:
            return self._error(start_response, _INVALID, str(exc))
        _, generation = unpack_handle(handle)
        return self._json(start_response, 200, {
            "handle": handle, "slot": slot, "generation": generation,
            "object_id": object_id, "valid": True,
        })

    def _release(self, path, start_response):
        handle = self._handle_from_path(path)
        try:
            self.table.release(handle)
        except StaleHandleError as exc:
            return self._error(start_response, _STALE, str(exc))
        except GenerationExhaustedError as exc:
            return self._error(start_response, _EXHAUSTED, str(exc))
        except InvalidHandleError as exc:
            return self._error(start_response, _INVALID, str(exc))
        return self._json(start_response, 200,
                          {"released": True, "handle": handle})

    def _snapshot(self, start_response):
        if not self.snapshot_path:
            return self._error(start_response, (404, "SNAPSHOT_DISABLED"),
                               "server started without a snapshot path")
        save_snapshot(self.table, self.snapshot_path)
        return self._json(start_response, 200,
                          {"snapshot": self.snapshot_path})


class _Malformed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_REASON = {
    200: "OK", 201: "Created", 400: "Bad Request", 404: "Not Found",
    410: "Gone", 500: "Internal Server Error", 507: "Insufficient Storage",
}


def make_app(capacity: int, snapshot_path: str | None = None,
             restore: bool = True) -> HandleWSGIApp:
    """Build the WSGI app, restoring from ``snapshot_path`` when present."""
    from .snapshot import SnapshotError, restore_snapshot

    table = None
    if restore and snapshot_path:
        try:
            table = restore_snapshot(snapshot_path)
            log.info("restored %d-slot table from %s",
                     table.capacity, snapshot_path)
        except FileNotFoundError:
            log.info("no snapshot at %s; starting fresh", snapshot_path)
        except SnapshotError as exc:
            raise SystemExit(f"refusing to start on corrupt snapshot: {exc}")
    if table is None:
        table = HandleTable(capacity)
    return HandleWSGIApp(table, snapshot_path)


def serve_waitress(app, host: str, port: int, threads: int = 32):
    """Run ``app`` under waitress. Imported lazily so the stdlib fallback
    works on environments where waitress is not installed."""
    from waitress import serve

    return serve(
        app, host=host, port=port, threads=threads,
        connection_limit=threads * 4,
        channel_timeout=30,
        ident="HandleService/1.0",
    )
