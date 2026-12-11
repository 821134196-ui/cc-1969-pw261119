"""HTTP control-plane API for the generation handle table.

Endpoints
---------
==============================  =============================================
``POST   /handles``             allocate; body ``{"object_id": <uint32>}``
``GET    /handles/<handle>``    resolve; 410 marks a stale generation
``DELETE /handles/<handle>``    release and advance the slot's generation
``GET    /stats``               capacity/occupancy counters
``GET    /health``              liveness probe for the availability SLO
``POST   /admin/snapshot``      force a durable snapshot
==============================  =============================================

Every error response is JSON of the form
``{"error": {"code": "...", "message": "..."}}``.  Clients holding an old
generation receive HTTP 410 with ``code = "STALE_HANDLE"``; that is the
contract the device agent relies on to detect slot reuse.

The server is dependency-free (stdlib only) and serves requests from a
thread pool so concurrent releases and queries hit the table's own lock
only for microsecond-sized critical sections.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .handles import (
    GenerationExhaustedError,
    HandleTable,
    InvalidHandleError,
    StaleHandleError,
    TableFullError,
    pack_handle,
    unpack_handle,
)
from .snapshot import SnapshotError, restore_snapshot, save_snapshot

log = logging.getLogger("device_agent.api")

UINT64_MAX = (1 << 64) - 1


class HandleHTTPHandler(BaseHTTPRequestHandler):
    server_version = "HandleService/1.0"

    # Injected onto the server instance:
    #   server.table, server.snapshot_path, server.started_at, server.lock

    # ------------------------------------------------------------ plumbing

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _BadRequest("MALFORMED_JSON", f"body is not valid JSON: {exc}")
        if not isinstance(data, dict):
            raise _BadRequest("MALFORMED_BODY", "request body must be a JSON object")
        return data

    def _handle_from_path(self) -> int:
        tail = urlparse(self.path).path.rsplit("/", 1)[-1]
        try:
            handle = int(tail, 10)
        except ValueError:
            raise _BadRequest("MALFORMED_HANDLE", f"{tail!r} is not an integer handle")
        if not (0 <= handle <= UINT64_MAX):
            raise _BadRequest("MALFORMED_HANDLE", "handle must be an unsigned 64-bit int")
        return handle

    def log_message(self, fmt, *args):  # route through stdlib logging
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------- routing

    def do_GET(self):  # noqa: N802 (stdlib naming)
        path = urlparse(self.path).path
        try:
            if path == "/health":
                self._send_json(HTTPStatus.OK, self.server.health_payload())
            elif path == "/stats":
                self._send_json(HTTPStatus.OK, self.server.table.stats())
            elif path.startswith("/handles/"):
                self._resolve()
            else:
                self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", path)
        except _BadRequest as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, exc.code, str(exc))

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/handles":
                self._allocate()
            elif path == "/admin/snapshot":
                self._snapshot()
            else:
                self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", path)
        except _BadRequest as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, exc.code, str(exc))

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path.startswith("/handles/"):
                self._release()
            else:
                self._send_error(HTTPStatus.NOT_FOUND, "NOT_FOUND", path)
        except _BadRequest as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, exc.code, str(exc))

    # ------------------------------------------------------------- actions

    def _allocate(self) -> None:
        data = self._read_json_body()
        object_id = data.get("object_id")
        if not isinstance(object_id, int) or isinstance(object_id, bool):
            raise _BadRequest("MALFORMED_BODY", "object_id must be a JSON integer")
        table = self.server.table
        try:
            handle = table.allocate(object_id)
        except TableFullError as exc:
            self._send_error(HTTPStatus.INSUFFICIENT_STORAGE, "TABLE_FULL", str(exc))
            return
        except ValueError as exc:
            raise _BadRequest("MALFORMED_BODY", str(exc))
        slot, generation = unpack_handle(handle)
        self._send_json(
            HTTPStatus.CREATED,
            {"handle": handle, "slot": slot, "generation": generation,
             "object_id": object_id},
        )

    def _resolve(self) -> None:
        handle = self._handle_from_path()
        table = self.server.table
        try:
            slot, object_id = table.resolve(handle)
        except StaleHandleError as exc:
            # The contractual "your generation expired" response.
            self._send_error(HTTPStatus.GONE, "STALE_HANDLE", str(exc))
            return
        except InvalidHandleError as exc:
            self._send_error(HTTPStatus.NOT_FOUND, "INVALID_HANDLE", str(exc))
            return
        _, generation = unpack_handle(handle)
        self._send_json(
            HTTPStatus.OK,
            {"handle": handle, "slot": slot, "generation": generation,
             "object_id": object_id, "valid": True},
        )

    def _release(self) -> None:
        handle = self._handle_from_path()
        table = self.server.table
        try:
            table.release(handle)
        except StaleHandleError as exc:
            self._send_error(HTTPStatus.GONE, "STALE_HANDLE", str(exc))
            return
        except GenerationExhaustedError as exc:
            # The object was released and the slot retired; report the
            # exhaustion explicitly so control-plane metrics can alert.
            self._send_error(
                HTTPStatus.INSUFFICIENT_STORAGE, "GENERATION_EXHAUSTED", str(exc)
            )
            return
        except InvalidHandleError as exc:
            self._send_error(HTTPStatus.NOT_FOUND, "INVALID_HANDLE", str(exc))
            return
        self._send_json(HTTPStatus.OK, {"released": True, "handle": handle})

    def _snapshot(self) -> None:
        path = self.server.snapshot_path
        if not path:
            self._send_error(
                HTTPStatus.NOT_FOUND, "SNAPSHOT_DISABLED",
                "server started without --snapshot-path",
            )
            return
        save_snapshot(self.server.table, path)
        self._send_json(HTTPStatus.OK, {"snapshot": path, "saved_at": time.time()})


class _BadRequest(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class HandleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, table: HandleTable, snapshot_path: str | None):
        super().__init__(address, HandleHTTPHandler)
        self.table = table
        self.snapshot_path = snapshot_path
        self.started_at = time.time()
        self._stop = threading.Event()
        self._snapshot_thread: threading.Thread | None = None
        self._snapshot_interval = 0.0

    def health_payload(self) -> dict:
        stats = self.table.stats()
        return {
            "status": "ok",
            "uptime_s": round(time.time() - self.started_at, 3),
            "snapshot_path": self.snapshot_path,
            **stats,
        }

    def start_periodic_snapshots(self, interval_s: float) -> None:
        self._snapshot_interval = interval_s

        def loop():
            while not self._stop.wait(interval_s):
                if self.snapshot_path:
                    try:
                        save_snapshot(self.table, self.snapshot_path)
                    except OSError as exc:
                        log.error("periodic snapshot failed: %s", exc)

        self._snapshot_thread = threading.Thread(
            target=loop, name="snapshot-loop", daemon=True
        )
        self._snapshot_thread.start()

    def graceful_shutdown(self) -> None:
        self._stop.set()
        self.shutdown()


def build_server(
    host: str,
    port: int,
    capacity: int,
    snapshot_path: str | None = None,
    restore: bool = True,
) -> HandleServer:
    table = None
    if restore and snapshot_path:
        try:
            table = restore_snapshot(snapshot_path)
            log.info("restored %d-slot table from %s", table.capacity, snapshot_path)
        except FileNotFoundError:
            log.info("no snapshot at %s; starting fresh", snapshot_path)
        except SnapshotError as exc:
            raise SystemExit(f"refusing to start on corrupt snapshot: {exc}")
    if table is None:
        table = HandleTable(capacity)
    return HandleServer((host, port), table, snapshot_path)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Generation handle HTTP service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--capacity", type=int, default=5_000_000)
    parser.add_argument("--snapshot-path", default=None)
    parser.add_argument("--snapshot-interval", type=float, default=0.0,
                        help="periodic snapshot interval in seconds (0 = off)")
    parser.add_argument("--no-restore", action="store_true",
                        help="ignore any existing snapshot at startup")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    server = build_server(
        args.host, args.port, args.capacity,
        args.snapshot_path, restore=not args.no_restore,
    )

    def _terminate(signum, _frame):
        log.info("received signal %s, shutting down", signum)
        threading.Thread(target=server.graceful_shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)

    if args.snapshot_interval > 0 and args.snapshot_path:
        server.start_periodic_snapshots(args.snapshot_interval)

    try:
        log.info("handle service listening on %s:%d (capacity=%d)",
                 args.host, args.port, server.table.capacity)
        server.serve_forever()
    finally:
        if args.snapshot_path:
            save_snapshot(server.table, args.snapshot_path)
            log.info("final snapshot written to %s", args.snapshot_path)
        server.server_close()


if __name__ == "__main__":
    main()
