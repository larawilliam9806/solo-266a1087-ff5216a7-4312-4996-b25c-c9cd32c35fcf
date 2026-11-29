import asyncio
import hashlib
import os
from dataclasses import dataclass

from aiohttp import web

DEFAULT_ANNOUNCEMENT = "今日营业至 21:00，生鲜区补货中。"


@dataclass
class OriginState:
    text: str = DEFAULT_ANNOUNCEMENT
    delay: float = 0.0
    fail: bool = False
    announcement_requests: int = 0
    not_modified_requests: int = 0


STATE = web.AppKey("origin_state", OriginState)


def etag_for(text: str) -> str:
    return '"' + hashlib.sha1(text.encode("utf-8")).hexdigest() + '"'


def state_payload(state: OriginState) -> dict:
    return {
        "announcement": state.text,
        "etag": etag_for(state.text),
        "delay": state.delay,
        "fail": state.fail,
        "announcement_requests": state.announcement_requests,
        "not_modified_requests": state.not_modified_requests,
    }


async def get_announcement(request: web.Request) -> web.StreamResponse:
    state = request.app[STATE]
    state.announcement_requests += 1
    delay = state.delay
    if delay > 0:
        await asyncio.sleep(delay)
    if state.fail:
        return web.Response(
            status=503,
            text="origin unavailable (simulated)\n",
            content_type="text/plain",
            charset="utf-8",
        )
    etag = etag_for(state.text)
    if request.headers.get("If-None-Match") == etag:
        state.not_modified_requests += 1
        return web.Response(status=304, headers={"ETag": etag})
    return web.Response(
        status=200,
        text=state.text,
        content_type="text/plain",
        charset="utf-8",
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


async def admin_state(request: web.Request) -> web.StreamResponse:
    return web.json_response(state_payload(request.app[STATE]))


async def _read_json(request: web.Request) -> dict | None:
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


async def set_announcement(request: web.Request) -> web.StreamResponse:
    state = request.app[STATE]
    payload = await _read_json(request)
    text = payload.get("announcement") if payload else None
    if not isinstance(text, str) or not text.strip():
        return web.json_response(
            {"error": "announcement must be non-empty text"}, status=400
        )
    state.text = text
    return web.json_response(state_payload(state))


async def set_delay(request: web.Request) -> web.StreamResponse:
    state = request.app[STATE]
    payload = await _read_json(request)
    delay = payload.get("delay") if payload else None
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        return web.json_response({"error": "delay must be a number"}, status=400)
    if delay < 0 or delay > 120:
        return web.json_response(
            {"error": "delay must be between 0 and 120"}, status=400
        )
    state.delay = float(delay)
    return web.json_response(state_payload(state))


async def set_fail(request: web.Request) -> web.StreamResponse:
    state = request.app[STATE]
    payload = await _read_json(request)
    fail = payload.get("fail") if payload else None
    if not isinstance(fail, bool):
        return web.json_response({"error": "fail must be a boolean"}, status=400)
    state.fail = fail
    return web.json_response(state_payload(state))


def create_app() -> web.Application:
    app = web.Application()
    app[STATE] = OriginState()
    app.router.add_get("/announcement", get_announcement)
    app.router.add_get("/admin/state", admin_state)
    app.router.add_post("/admin/announcement", set_announcement)
    app.router.add_post("/admin/delay", set_delay)
    app.router.add_post("/admin/fail", set_fail)
    return app


def main() -> None:
    port = int(os.environ.get("ORIGIN_PORT", "8001"))
    web.run_app(create_app(), port=port)


if __name__ == "__main__":
    main()
