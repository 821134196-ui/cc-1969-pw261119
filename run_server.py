"""Command-line entry point for the production (waitress) handle service.

Usage:
    python3 run_server.py --host 0.0.0.0 --port 8080 --capacity 5000000 \
        --snapshot-path /var/lib/handle/snap.bin --snapshot-interval 30

Add ``--stdlib`` to fall back to the dependency-free ThreadingHTTPServer
from :mod:`device_agent.api`.
"""
from __future__ import annotations

import argparse
import logging
import signal
import threading

from device_agent.api import build_server
from device_agent.snapshot import save_snapshot
from device_agent.wsgi import make_app, serve_waitress


def main() -> None:
    parser = argparse.ArgumentParser(description="Generation handle service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--capacity", type=int, default=5_000_000)
    parser.add_argument("--snapshot-path", default=None)
    parser.add_argument("--snapshot-interval", type=float, default=0.0,
                        help="periodic snapshot interval in seconds (0 = off)")
    parser.add_argument("--no-restore", action="store_true")
    parser.add_argument("--threads", type=int, default=32)
    parser.add_argument("--stdlib", action="store_true",
                        help="use the stdlib HTTP server instead of waitress")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log = logging.getLogger("handle-service")

    if args.stdlib:
        server = build_server(
            args.host, args.port, args.capacity,
            args.snapshot_path, restore=not args.no_restore,
        )

        def _terminate(signum, _frame):
            log.info("signal %s received, shutting down", signum)
            threading.Thread(target=server.graceful_shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _terminate)
        signal.signal(signal.SIGINT, _terminate)
        if args.snapshot_interval > 0 and args.snapshot_path:
            server.start_periodic_snapshots(args.snapshot_interval)
        try:
            log.info("stdlib server on %s:%d capacity=%d",
                     args.host, args.port, server.table.capacity)
            server.serve_forever()
        finally:
            if args.snapshot_path:
                save_snapshot(server.table, args.snapshot_path)
            server.server_close()
        return

    app = make_app(
        args.capacity,
        snapshot_path=args.snapshot_path,
        restore=not args.no_restore,
    )
    stop = threading.Event()

    if args.snapshot_interval > 0 and args.snapshot_path:
        def loop():
            while not stop.wait(args.snapshot_interval):
                try:
                    save_snapshot(app.table, args.snapshot_path)
                except OSError as exc:
                    log.error("periodic snapshot failed: %s", exc)

        threading.Thread(target=loop, name="snapshot-loop", daemon=True).start()

    def _terminate(signum, _frame):
        log.info("signal %s received, shutting down", signum)
        stop.set()
        if args.snapshot_path:
            save_snapshot(app.table, args.snapshot_path)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)

    log.info("waitress server on %s:%d capacity=%d threads=%d",
             args.host, args.port, app.table.capacity, args.threads)
    serve_waitress(app, args.host, args.port, threads=args.threads)


if __name__ == "__main__":
    main()
