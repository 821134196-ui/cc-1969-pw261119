"""End-to-end HTTP API tests against an in-process HandleServer."""
import http.client
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from device_agent.api import HandleServer, build_server
from device_agent.handles import HandleTable


@pytest.fixture()
def server():
    srv = HandleServer(("127.0.0.1", 0), HandleTable(64), None)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    host, port = srv.server_address
    base = f"http://{host}:{port}"
    yield base
    srv.graceful_shutdown()
    thread.join(timeout=5)
    srv.server_close()


def _request(base, method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(base + path, data=data, method=method,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_health_and_stats(server):
    status, body = _request(server, "GET", "/health")
    assert status == 200 and body["status"] == "ok"
    assert body["capacity"] == 64
    status, body = _request(server, "GET", "/stats")
    assert status == 200 and body["occupied"] == 0


def test_allocate_resolve_release_cycle(server):
    status, body = _request(server, "POST", "/handles", {"object_id": 4242})
    assert status == 201
    handle = body["handle"]
    assert body["generation"] == 1 and body["slot"] == 0

    status, body = _request(server, "GET", f"/handles/{handle}")
    assert status == 200 and body["object_id"] == 4242 and body["valid"] is True

    status, body = _request(server, "DELETE", f"/handles/{handle}")
    assert status == 200 and body["released"] is True


def test_stale_handle_returns_410_with_contract_code(server):
    _, body = _request(server, "POST", "/handles", {"object_id": 1})
    old = body["handle"]
    _request(server, "DELETE", f"/handles/{old}")
    _, body = _request(server, "POST", "/handles", {"object_id": 2})
    new = body["handle"]
    assert new != old

    status, body = _request(server, "GET", f"/handles/{old}")
    assert status == 410
    assert body["error"]["code"] == "STALE_HANDLE"

    # DELETE on the stale handle gets the same contractual code.
    status, body = _request(server, "DELETE", f"/handles/{old}")
    assert status == 410 and body["error"]["code"] == "STALE_HANDLE"

    status, body = _request(server, "GET", f"/handles/{new}")
    assert status == 200 and body["object_id"] == 2


def test_empty_and_malformed_handles_are_404_or_400(server):
    status, body = _request(server, "GET", "/handles/0")
    assert status == 404 and body["error"]["code"] == "INVALID_HANDLE"

    status, body = _request(server, "GET", "/handles/not-a-number")
    assert status == 400 and body["error"]["code"] == "MALFORMED_HANDLE"

    big = (1 << 64)
    status, body = _request(server, "GET", f"/handles/{big}")
    assert status == 400 and body["error"]["code"] == "MALFORMED_HANDLE"


def test_allocate_validation_and_table_full():
    srv = HandleServer(("127.0.0.1", 0), HandleTable(2), None)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
    try:
        status, body = _request(base, "POST", "/handles", {"object_id": "nope"})
        assert status == 400 and body["error"]["code"] == "MALFORMED_BODY"

        status, _ = _request(base, "POST", "/handles", {"object_id": 1})
        assert status == 201
        _request(base, "POST", "/handles", {"object_id": 2})
        status, body = _request(base, "POST", "/handles", {"object_id": 3})
        assert status == 507 and body["error"]["code"] == "TABLE_FULL"
    finally:
        srv.graceful_shutdown()
        thread.join(timeout=5)
        srv.server_close()


def test_unknown_route_and_bad_json(server):
    status, body = _request(server, "GET", "/nope")
    assert status == 404 and body["error"]["code"] == "NOT_FOUND"

    req = Request(server + "/handles", data=b"{bad json", method="POST",
                  headers={"Content-Type": "application/json"})
    try:
        urlopen(req, timeout=5)
        assert False, "expected HTTPError"
    except HTTPError as exc:
        assert exc.code == 400
        assert json.loads(exc.read())["error"]["code"] == "MALFORMED_JSON"


def test_snapshot_endpoint_and_restart_recovery(tmp_path):
    snap = str(tmp_path / "svc.bin")
    srv = HandleServer(("127.0.0.1", 0), HandleTable(16), snap)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
    try:
        _, body = _request(base, "POST", "/handles", {"object_id": 501})
        handle = body["handle"]
        status, body = _request(base, "POST", "/admin/snapshot")
        assert status == 200 and body["snapshot"] == snap
    finally:
        srv.graceful_shutdown()
        thread.join(timeout=5)
        srv.server_close()

    # A brand-new server process equivalent: restore from the same file.
    srv2 = build_server("127.0.0.1", 0, 16, snapshot_path=snap, restore=True)
    assert srv2.table.is_valid(handle)
    thread2 = threading.Thread(target=srv2.serve_forever, daemon=True)
    thread2.start()
    base2 = f"http://{srv2.server_address[0]}:{srv2.server_address[1]}"
    try:
        status, body = _request(base2, "GET", f"/handles/{handle}")
        assert status == 200 and body["object_id"] == 501
    finally:
        srv2.graceful_shutdown()
        thread2.join(timeout=5)
        srv2.server_close()


def test_snapshot_disabled_without_path(server):
    status, body = _request(server, "POST", "/admin/snapshot")
    assert status == 404 and body["error"]["code"] == "SNAPSHOT_DISABLED"
