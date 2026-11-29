"""HTTP-level tests through the real aiohttp apps (proxy + origin)."""

import asyncio
import json

import aiohttp
import pytest


async def get_json(client, url, **kwargs):
    async with client.get(url, **kwargs) as resp:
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


# -- incremental verification over HTTP -----------------------------------


LONG_V1 = (
    "总部通知：本周六生鲜区全场九折，营业时间调整为 08:00 至 22:00。"
    "烘焙区新品上架，会员凭卡可享双倍积分；停车场自 07:30 起开放，"
    "请各位顾客有序入场并留意现场指引。客服中心位于一楼东侧，"
    "如有疑问可随时咨询。祝您购物愉快。"
)
LONG_V2 = LONG_V1.replace("本周六", "本周日").replace("九折", "八折").replace(
    "08:00 至 22:00", "09:00 至 21:00"
)


async def raw_get(client, url, **kwargs):
    async with client.get(url, **kwargs) as resp:
        return resp.status, await resp.read()


def apply_patch(base, ops):
    chars = list(base)
    out = ""
    for op in ops:
        if "copy" in op:
            start, end = op["copy"]
            out += "".join(chars[start:end])
        else:
            out += op["insert"]
    return out


async def test_verify_reports_received_body_bytes(client, proxy_url, origin):
    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V1})
    status, body = await raw_get(client, proxy_url + "/announcement")
    assert status == 200
    read = json.loads(body)
    assert read["mode"] == "full"
    assert read["response_bytes"] == len(body)

    status, body = await raw_get(client, proxy_url + "/verify")
    assert status == 200
    verified = json.loads(body)
    assert verified["response_bytes"] == len(body)


async def test_verify_returns_delta_rooted_at_reported_draft(client, proxy_url, origin):
    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V1})
    _, first = await get_json(client, proxy_url + "/announcement")
    base_etag = first["etag"]

    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V2})
    status, body = await raw_get(
        client, proxy_url + "/verify", params={"base_etag": base_etag}
    )
    assert status == 200
    data = json.loads(body)
    assert data["mode"] == "delta"
    assert data["base_etag"] == base_etag
    assert "announcement" not in data
    assert data["response_bytes"] == len(body)
    assert apply_patch(LONG_V1, data["patch"]) == LONG_V2

    _, full_body = await raw_get(client, proxy_url + "/verify")
    full = json.loads(full_body)
    assert full["mode"] == "full"
    assert len(body) < len(full_body)
    assert full["announcement"] == LONG_V2


async def test_verify_ignores_stale_base_and_still_returns_full(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V2})
    _, body = await raw_get(
        client, proxy_url + "/verify", params={"base_etag": '"no-such-draft"'}
    )
    data = json.loads(body)
    assert data["mode"] == "full"
    assert data["announcement"] == LONG_V2


async def test_concurrent_verifies_share_origin_but_use_each_base(
    client, proxy_url, origin
):
    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V1})
    _, first = await get_json(client, proxy_url + "/announcement")
    base_a = first["etag"]

    # Two pages move on independently: one refreshes, one stays on base_a.
    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V2})
    _, second = await get_json(client, proxy_url + "/verify")
    base_b = second["etag"]
    assert base_a != base_b

    await post_json(client, origin + "/admin/announcement", {"announcement": LONG_V2 + "（加急）"})
    await post_json(client, origin + "/admin/delay", {"delay": 0.3})

    async with client.get(origin + "/admin/state") as resp:
        before = (await resp.json())["announcement_requests"]
    results = await asyncio.gather(
        raw_get(client, proxy_url + "/verify", params={"base_etag": base_a}),
        raw_get(client, proxy_url + "/verify", params={"base_etag": base_b}),
    )
    async with client.get(origin + "/admin/state") as resp:
        after = (await resp.json())["announcement_requests"]
    assert after - before == 1

    old_status, old_body = results[0]
    new_status, new_body = results[1]
    assert old_status == new_status == 200
    old_data, new_data = json.loads(old_body), json.loads(new_body)
    assert old_data["mode"] == new_data["mode"] == "delta"
    assert old_data["base_etag"] == base_a
    assert new_data["base_etag"] == base_b
    assert apply_patch(LONG_V1, old_data["patch"]) == LONG_V2 + "（加急）"
    assert apply_patch(LONG_V2, new_data["patch"]) == LONG_V2 + "（加急）"


async def test_verify_failure_keeps_screen_copy_available(client, proxy_url, origin):
    await get_json(client, proxy_url + "/announcement")
    await post_json(client, origin + "/admin/fail", {"fail": True})
    status, data = await get_json(client, proxy_url + "/verify", params={"base_etag": '"x"'})
    assert status == 502
    assert data["error"] == "origin_unavailable"
    assert data["has_copy"] is True
    status, data = await get_json(client, proxy_url + "/announcement")
    assert status == 200
    assert data["announcement"]


async def test_state_reports_retention_and_delta_counts(client, proxy_url, origin):
    await get_json(client, proxy_url + "/api/state")
    status, data = await get_json(client, proxy_url + "/api/state")
    cache = data["cache"]
    assert "retained" in cache and "delta_responses" in cache
    assert "full_responses" in cache
