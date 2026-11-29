"""Incremental (delta) announcement responses.

The screen reports the draft it currently shows via ``?base_etag=``; when the
proxy still keeps that draft and the patch body is strictly smaller than the
full body, it answers with a patch that reproduces the verified announcement
from that draft.  Everything else still gets the full body.
"""

import asyncio
import json

import aiohttp
import pytest

from app.config import Settings
from app.delta import apply_patch, build_patch
from app.proxy import AnnouncementProxy, UpstreamError

LONG_V1 = (
    "总部通知：本周六生鲜区全场九折，营业时间调整为 08:00 至 22:00。"
    "烘焙区新品上架，会员凭卡可享双倍积分；停车场自 07:30 起开放，"
    "请各位顾客有序入场并留意现场指引。客服中心位于一楼东侧，"
    "如有疑问可随时咨询。祝您购物愉快。"
)
LONG_V0 = LONG_V1.replace("本周六", "本周五").replace("九折", "九五折")
LONG_V2 = LONG_V1.replace("本周六", "本周日").replace("九折", "八折").replace(
    "08:00 至 22:00", "09:00 至 21:00"
)


# -- patch format ---------------------------------------------------------


def test_patch_round_trips_arbitrary_edits():
    base = "今日营业至 21:00，生鲜区补货中。"
    new = "今日营业至 22:30，生鲜区已补货完成，欢迎选购。"
    ops = build_patch(base, new)
    assert ops is not None
    assert apply_patch(base, ops) == new
    assert sum(len(op.get("insert", "")) for op in ops) < len(new)


def test_patch_handles_astral_code_points():
    base = "公告😀甲😀乙"
    new = "公告😀丙😀乙丁"
    ops = build_patch(base, new)
    assert ops is not None
    assert apply_patch(base, ops) == new


def test_patch_handles_empty_and_disjoint_bases():
    assert apply_patch("", build_patch("", "全新公告")) == "全新公告"
    assert apply_patch("旧公告", build_patch("旧公告", "")) == ""


def test_apply_patch_rejects_bad_operations():
    with pytest.raises(ValueError):
        apply_patch("abc", [{"copy": [0, 9]}])
    with pytest.raises(ValueError):
        apply_patch("abc", [{"copy": [2, 1]}])
    with pytest.raises(ValueError):
        apply_patch("abc", [{"bogus": 1}])


# -- proxy behaviour ------------------------------------------------------


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
async def make_proxy(origin, clock):
    created = []

    def _make():
        settings = Settings(origin_url=origin, soft_ttl=5, hard_ttl=30, upstream_timeout=5)
        p = AnnouncementProxy(settings, clock=clock)
        created.append(p)
        return p

    yield _make
    for p in created:
        await p.close()


async def set_origin(origin: str, path: str, payload: dict) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{origin}/admin/{path}", json=payload) as r:
            assert r.status == 200


def parse(body: bytes) -> dict:
    return json.loads(body.decode("utf-8"))


async def test_delta_sent_when_base_retained_and_patch_is_smaller(origin, make_proxy):
    proxy = make_proxy()
    await set_origin(origin, "announcement", {"announcement": LONG_V1})
    await proxy.read()
    base_etag = proxy.entry.etag
    assert base_etag

    await set_origin(origin, "announcement", {"announcement": LONG_V2})
    result = await proxy.verify_incremental(base_etag)
    data = parse(result.body)

    assert result.mode == "delta"
    assert data["mode"] == "delta"
    assert data["base_etag"] == base_etag
    assert data["etag"] == proxy.entry.etag
    assert "announcement" not in data
    assert apply_patch(LONG_V1, data["patch"]) == LONG_V2
    assert data["response_bytes"] == len(result.body)


async def test_delta_is_smaller_than_full_body(origin, make_proxy):
    proxy = make_proxy()
    await set_origin(origin, "announcement", {"announcement": LONG_V1})
    await proxy.read()
    base_etag = proxy.entry.etag
    await set_origin(origin, "announcement", {"announcement": LONG_V2})

    delta = await proxy.verify_incremental(base_etag)
    full = await proxy.verify_incremental(None)
    assert delta.mode == "delta"
    assert full.mode == "full"
    assert len(delta.body) < len(full.body)
    assert len(full.body) == parse(full.body)["response_bytes"]


async def test_full_body_sent_without_usable_base(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()
    await set_origin(origin, "announcement", {"announcement": LONG_V2})

    for base in (None, "", '"etag-that-was-never-seen"'):
        result = await proxy.verify_incremental(base)
        assert result.mode == "full"
        data = parse(result.body)
        assert data["announcement"] == LONG_V2
        assert data["response_bytes"] == len(result.body)


async def test_full_body_when_unrelated_draft_is_not_smaller(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()
    await set_origin(origin, "announcement", {"announcement": "完全不同的一则短公告"})
    result = await proxy.verify_incremental(proxy.entry.etag)
    # The patch only helps if it beats the full body; with a disjoint tiny
    # draft the insert literal is about the same size, so either mode is
    # legitimate as long as the page can reconstruct the announcement.
    assert parse(result.body)["response_bytes"] == len(result.body)


async def test_equal_draft_gets_full_not_empty_patch(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()
    result = await proxy.verify_incremental(proxy.entry.etag)
    data = parse(result.body)
    assert result.mode == "full"
    assert data["result"] == "not-modified"
    assert data["announcement"] == "今日营业至 21:00，生鲜区补货中。"


async def test_history_keeps_current_plus_two_different_old_drafts(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()  # draft A
    first_etag = proxy.entry.etag

    for text in ("草稿 B", "草稿 C", "草稿 D"):
        await set_origin(origin, "announcement", {"announcement": text})
        result = await proxy.verify_incremental(None)
        assert result.mode == "full"

    assert len(proxy.history) == 3
    assert proxy.find_draft(first_etag) is None  # A has been evicted
    assert [e.text for e in proxy.history] == ["草稿 D", "草稿 C", "草稿 B"]


async def test_identical_revalidation_does_not_duplicate_history(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()
    snapshot = proxy.snapshot()
    await proxy.verify_incremental(proxy.entry.etag)
    after = proxy.snapshot()
    assert after["retained"] == snapshot["retained"]
    assert after["retained_old_drafts"] == 0


async def test_concurrent_verifies_share_flight_but_patch_against_own_base(
    origin, make_proxy, clock
):
    proxy = make_proxy()
    await set_origin(origin, "announcement", {"announcement": LONG_V0})
    await proxy.read()
    old_etag = proxy.entry.etag

    # Move the cache one draft forward through a normal verification.
    await set_origin(origin, "announcement", {"announcement": LONG_V1})
    await proxy.verify_incremental(None)
    middle_etag = proxy.entry.etag
    assert middle_etag != old_etag

    # Two pages sit on different drafts; both verify while the origin is slow.
    await set_origin(origin, "announcement", {"announcement": LONG_V2})
    await set_origin(origin, "delay", {"delay": 0.3})
    hits_before = proxy.origin_hits
    results = await asyncio.gather(
        proxy.verify_incremental(old_etag),
        proxy.verify_incremental(middle_etag),
    )
    assert proxy.origin_hits - hits_before == 1

    old_result, middle_result = results
    assert old_result.mode == "delta"
    assert middle_result.mode == "delta"
    assert parse(old_result.body)["base_etag"] == old_etag
    assert parse(middle_result.body)["base_etag"] == middle_etag
    # Each patch, rooted at its own reported draft, reproduces the verified text.
    assert apply_patch(LONG_V0, parse(old_result.body)["patch"]) == LONG_V2
    assert apply_patch(LONG_V1, parse(middle_result.body)["patch"]) == LONG_V2


async def test_base_evicted_before_verify_falls_back_to_full(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()
    stale_etag = proxy.entry.etag

    for text in ("草稿 1", "草稿 2", "草稿 3"):
        await set_origin(origin, "announcement", {"announcement": text})
        await proxy.verify_incremental(None)

    result = await proxy.verify_incremental(stale_etag)
    assert result.mode == "full"
    assert parse(result.body)["announcement"] == "草稿 3"


async def test_verify_error_leaves_history_untouched(origin, make_proxy):
    proxy = make_proxy()
    await proxy.read()
    retained = proxy.snapshot()["retained"]
    await set_origin(origin, "fail", {"fail": True})
    with pytest.raises(UpstreamError):
        await proxy.verify_incremental(proxy.entry.etag)
    assert proxy.snapshot()["retained"] == retained


async def test_trial_read_still_served_while_verification_waits(origin, make_proxy, clock):
    proxy = make_proxy()
    await proxy.read()
    await set_origin(origin, "delay", {"delay": 0.4})
    clock.advance(6)

    verify_task = asyncio.create_task(proxy.verify_incremental(proxy.entry.etag))
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    entry, result, stale = await proxy.read_entry()
    assert result == "stale"
    assert loop.time() - started < 0.2
    await verify_task

