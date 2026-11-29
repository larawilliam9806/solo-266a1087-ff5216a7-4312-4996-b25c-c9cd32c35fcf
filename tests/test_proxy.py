import asyncio

import aiohttp
import pytest
import pytest_asyncio

from app.config import Settings
from app.proxy import AnnouncementProxy, UpstreamError


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@pytest_asyncio.fixture
async def proxy(origin):
    settings = Settings(origin_url=origin, soft_ttl=5, hard_ttl=30, upstream_timeout=5)
    p = AnnouncementProxy(settings, clock=FakeClock())
    yield p
    await p.close()


async def origin_state(origin: str) -> dict:
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{origin}/admin/state") as r:
            return await r.json()


async def set_origin(origin: str, path: str, payload: dict) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{origin}/admin/{path}", json=payload) as r:
            assert r.status == 200


async def test_first_read_waits_for_origin(proxy):
    body, ctype, result, stale = await proxy.read()
    assert result == "origin"
    assert stale is False
    assert proxy.age() == pytest.approx(0, abs=0.01)
    assert "营业" in body.decode()


async def test_fresh_read_does_not_touch_origin(proxy, origin):
    await proxy.read()
    before = (await origin_state(origin))["announcement_requests"]
    proxy.clock.advance(4.9)
    body, _, result, stale = await proxy.read()
    assert result == "cache"
    assert stale is False
    after = (await origin_state(origin))["announcement_requests"]
    assert after == before


async def test_stale_read_returns_immediately_and_revalidates_in_background(
    proxy, origin
):
    await proxy.read()
    await set_origin(origin, "announcement", {"announcement": "new text"})
    await set_origin(origin, "delay", {"delay": 0.4})
    proxy.clock.advance(5.5)

    loop = asyncio.get_running_loop()
    started = loop.time()
    body, _, result, stale = await proxy.read()
    elapsed = loop.time() - started
    assert result == "stale"
    assert stale is True
    assert elapsed < 0.3, f"stale read blocked for {elapsed:.2f}s"
    assert body.decode() != "new text"

    await asyncio.sleep(0.7)
    assert proxy.entry.body.decode() == "new text"
    assert proxy.is_fresh()


async def test_stale_read_serves_within_hard_ttl(proxy):
    await proxy.read()
    proxy.clock.advance(29.5)
    body, _, result, stale = await proxy.read()
    assert result == "stale" and stale is True


async def test_no_usable_copy_waits_for_origin(proxy, origin):
    await set_origin(origin, "delay", {"delay": 0.3})
    loop = asyncio.get_running_loop()
    started = loop.time()
    _, _, result, _ = await proxy.read()
    assert loop.time() - started >= 0.25
    assert result == "origin"


async def test_hard_expired_must_wait_for_origin(proxy, origin):
    await proxy.read()
    await set_origin(origin, "delay", {"delay": 0.3})
    proxy.clock.advance(30.5)
    loop = asyncio.get_running_loop()
    started = loop.time()
    _, _, result, stale = await proxy.read()
    assert loop.time() - started >= 0.25
    assert result == "origin" and stale is False


async def test_verify_sends_if_none_match_and_resets_timer(proxy, origin):
    original, _, _, _ = await proxy.read()
    state = await origin_state(origin)
    etag = state["etag"]
    await set_origin(origin, "delay", {"delay": 0.2})
    proxy.clock.advance(10)

    body, _, outcome = await proxy.verify()
    assert outcome == "not-modified"
    assert body == original  # 304 -> keep the cached body
    assert proxy.age() == pytest.approx(0, abs=0.01)
    assert proxy.is_fresh()
    state = await origin_state(origin)
    assert state["not_modified_requests"] >= 1
    assert proxy.entry.etag == etag


async def test_verify_always_waits_even_when_fresh(proxy, origin):
    await proxy.read()
    await set_origin(origin, "delay", {"delay": 0.25})
    loop = asyncio.get_running_loop()
    started = loop.time()
    await proxy.verify()
    assert loop.time() - started >= 0.2


async def test_concurrent_verify_and_read_share_one_origin_request(proxy, origin):
    await proxy.read()
    await set_origin(origin, "delay", {"delay": 0.4})
    proxy.clock.advance(8)

    hits_before = proxy.origin_hits
    read_task = asyncio.create_task(proxy.read())
    await asyncio.sleep(0.05)  # let the stale read kick off revalidation
    verify_task = asyncio.create_task(proxy.verify())
    results = await asyncio.gather(read_task, verify_task)
    assert proxy.origin_hits - hits_before == 1
    assert results[0][2] == "stale"
    assert results[1][2] == "not-modified"


async def test_verify_failure_keeps_deadline_and_reports_error(proxy, origin):
    await proxy.read()
    await set_origin(origin, "fail", {"fail": True})
    proxy.clock.advance(8)
    checked_before = proxy.entry.checked_at

    with pytest.raises(UpstreamError):
        await proxy.verify()
    assert proxy.entry.checked_at == checked_before
    assert proxy.is_usable_stale()


async def test_stale_read_still_works_when_origin_fails(proxy, origin):
    await proxy.read()
    original = proxy.entry.body
    await set_origin(origin, "fail", {"fail": True})
    proxy.clock.advance(8)

    body, _, result, stale = await proxy.read()
    assert result == "stale" and stale is True
    assert body == original
    await asyncio.sleep(0.1)
    assert proxy.is_usable_stale()


async def test_read_without_copy_times_out_with_error(proxy, origin):
    await set_origin(origin, "fail", {"fail": True})
    with pytest.raises(UpstreamError):
        await proxy.read()
    assert proxy.entry is None


async def test_hard_expired_read_fails_when_origin_down(proxy, origin):
    await proxy.read()
    await set_origin(origin, "fail", {"fail": True})
    proxy.clock.advance(31)
    with pytest.raises(UpstreamError):
        await proxy.read()
    assert proxy.entry.checked_at < proxy.clock() - 30
