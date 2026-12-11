"""End-to-end tests for the asyncio (aiohttp) production server.

Uses aiohttp's test utilities on an in-process app, exercising the same
routing and error contract as the threaded front-ends.
"""
import pytest

from device_agent.async_server import create_app
from device_agent.handles import HandleTable

aiohttp = pytest.importorskip("aiohttp")
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402


@pytest.fixture()
async def client():
    table = HandleTable(64)
    app = create_app(table)
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_health_and_stats(client):
    resp = await client.get("/health")
    assert resp.status == 200
    body = await resp.json()
    assert body["status"] == "ok" and body["capacity"] == 64


async def test_allocate_resolve_release(client):
    resp = await client.post("/handles", json={"object_id": 4242})
    assert resp.status == 201
    body = await resp.json()
    handle = body["handle"]
    assert body["generation"] == 1

    resp = await client.get(f"/handles/{handle}")
    assert resp.status == 200
    assert (await resp.json())["object_id"] == 4242

    resp = await client.delete(f"/handles/{handle}")
    assert resp.status == 200
    assert (await resp.json())["released"] is True


async def test_stale_generation_returns_410(client):
    resp = await client.post("/handles", json={"object_id": 1})
    old = (await resp.json())["handle"]
    await client.delete(f"/handles/{old}")
    resp = await client.post("/handles", json={"object_id": 2})
    new = (await resp.json())["handle"]
    assert new != old

    resp = await client.get(f"/handles/{old}")
    assert resp.status == 410
    assert (await resp.json())["error"]["code"] == "STALE_HANDLE"

    resp = await client.delete(f"/handles/{old}")
    assert resp.status == 410

    resp = await client.get(f"/handles/{new}")
    assert resp.status == 200


async def test_invalid_and_malformed_handles(client):
    resp = await client.get("/handles/0")
    assert resp.status == 404
    assert (await resp.json())["error"]["code"] == "INVALID_HANDLE"

    resp = await client.get("/handles/not-a-number")
    assert resp.status == 400

    resp = await client.get(f"/handles/{1 << 64}")
    assert resp.status == 400


async def test_allocate_validation_and_full_table():
    table = HandleTable(2)
    app = create_app(table)
    async with TestClient(TestServer(app)) as c:
        resp = await c.post("/handles", json={"object_id": "nope"})
        assert resp.status == 400
        await c.post("/handles", json={"object_id": 1})
        await c.post("/handles", json={"object_id": 2})
        resp = await c.post("/handles", json={"object_id": 3})
        assert resp.status == 507
        assert (await resp.json())["error"]["code"] == "TABLE_FULL"


async def test_unknown_route_and_bad_json(client):
    resp = await client.get("/nope")
    assert resp.status == 404

    resp = await client.post("/handles", data=b"{bad",
                             headers={"Content-Type": "application/json"})
    assert resp.status == 400
    assert (await resp.json())["error"]["code"] == "MALFORMED_JSON"


async def test_snapshot_endpoint(tmp_path):
    snap = str(tmp_path / "async.bin")
    table = HandleTable(16)
    app = create_app(table, snapshot_path=snap)
    async with TestClient(TestServer(app)) as c:
        resp = await c.post("/handles", json={"object_id": 7})
        handle = (await resp.json())["handle"]
        resp = await c.post("/admin/snapshot")
        assert resp.status == 200

    # A fresh app restoring the same file keeps the handle valid.
    from device_agent.snapshot import restore_snapshot
    restored = restore_snapshot(snap)
    assert restored.is_valid(handle)
