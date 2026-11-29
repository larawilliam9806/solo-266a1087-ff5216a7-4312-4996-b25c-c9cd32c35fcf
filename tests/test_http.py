"""HTTP-level tests through the real aiohttp apps (proxy + origin)."""

import asyncio

import aiohttp
import pytest


async def get_json(client, url):
    async with client.get(url) as resp:
        return resp.status, await resp.json()


async def post_json(client, url, payload):
    async with client.post(url, json=payload) as resp:
        return resp.status, await resp.json()


async def test_index_and_state_served(client, proxy_url):
    async with client.get(proxy_url + "/") as resp:
        assert resp.status == 200
        body = await resp.text()
        assert "门店公告屏" in body
    status, data = await get_json(client, proxy_url + "/api/state")
    assert status == 200
    assert data["cache"]["present"] is False
    assert data["origin_reachable"] is True


async def test_read_then_fresh_cache(client, proxy_url, origin):
    status, first = await get_json(client, proxy_url + "/announcement")
    assert status == 200
    assert first["result"] == "origin"
    assert first["announcement"]

    async with client.get(origin + "/admin/state") as resp:
        hits = (await resp.json())["announcement_requests"]
    status, second = await get_json(client, proxy_url + "/announcement")
    assert status == 200
    assert second["result"] == "cache"
    assert second["stale"] is False
    async with client.get(origin + "/admin/state") as resp:
        assert (await resp.json())["announcement_requests"] == hits


async def test_stale_read_served_with_marker(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/announcement", {"announcement": "更新后的公告"})
    await post_json(client, origin + "/admin/delay", {"delay": 0.3})
    await asyncio.sleep(0.45)  # soft TTL 0.3s, hard TTL 1.0s

    loop = asyncio.get_running_loop()
    started = loop.time()
    status, data = await get_json(client, proxy_url + "/announcement")
    elapsed = loop.time() - started
    assert status == 200
    assert data["stale"] is True
    assert data["result"] == "stale"
    assert elapsed < 0.3
    assert data["announcement"] != "更新后的公告"

    # Background refresh (0.3s) replaces the copy and restarts the clock.
    await asyncio.sleep(0.45)
    status, data = await get_json(client, proxy_url + "/announcement")
    assert status == 200
    assert data["announcement"] == "更新后的公告"
    assert data["stale"] is False
    assert data["age_seconds"] < 0.3


async def test_verify_waits_and_updates(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/announcement", {"announcement": "新公告 A"})
    status, data = await get_json(client, proxy_url + "/verify")
    assert status == 200
    assert data["verified"] is True
    assert data["result"] == "updated"
    assert data["announcement"] == "新公告 A"
    assert data["age_seconds"] < 0.2


async def test_verify_not_modified_reuses_body(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await asyncio.sleep(0.4)
    status, data = await get_json(client, proxy_url + "/verify")
    assert status == 200
    assert data["result"] == "not-modified"
    assert data["age_seconds"] < 0.2
    async with client.get(origin + "/admin/state") as resp:
        assert (await resp.json())["not_modified_requests"] >= 1


async def test_verify_error_when_origin_503(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/fail", {"fail": True})
    status, data = await get_json(client, proxy_url + "/verify")
    assert status == 502
    assert data["error"] == "origin_unavailable"
    assert data["has_copy"] is True


async def test_read_error_without_any_copy(client, proxy_url, origin):
    await post_json(client, origin + "/admin/fail", {"fail": True})
    status, data = await get_json(client, proxy_url + "/announcement")
    assert status == 502
    assert data["error"] == "origin_unavailable"
    assert data["has_copy"] is False


async def test_stale_read_survives_origin_503(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/fail", {"fail": True})
    await asyncio.sleep(0.45)
    status, data = await get_json(client, proxy_url + "/announcement")
    assert status == 200
    assert data["stale"] is True

    # After hard TTL the copy is unusable and the wait fails.
    await asyncio.sleep(0.7)
    status, data = await get_json(client, proxy_url + "/announcement")
    assert status == 502


async def test_concurrent_requests_share_upstream_flight(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/delay", {"delay": 0.4})
    await asyncio.sleep(0.45)

    async with client.get(origin + "/admin/state") as resp:
        before = (await resp.json())["announcement_requests"]

    # A stale read triggers the background flight; verify joins it.
    results = await asyncio.gather(
        get_json(client, proxy_url + "/announcement"),
        asyncio.sleep(0.05),
        get_json(client, proxy_url + "/verify"),
    )
    read_status, read_data = results[0]
    verify_status, verify_data = results[2]
    assert read_status == 200 and read_data["stale"] is True
    assert verify_status == 200

    async with client.get(origin + "/admin/state") as resp:
        after = (await resp.json())["announcement_requests"]
    assert after - before == 1


async def test_control_endpoints_validate(client, proxy_url):
    status, data = await post_json(client, proxy_url + "/api/origin/delay", {"delay": -5})
    assert status == 400
    status, data = await post_json(client, proxy_url + "/api/origin/fail", {"fail": "yes"})
    assert status == 400
    status, data = await post_json(
        client, proxy_url + "/api/origin/announcement", {"announcement": "  "}
    )
    assert status == 400
