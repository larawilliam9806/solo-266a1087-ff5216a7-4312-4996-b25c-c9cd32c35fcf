import json
from pathlib import Path

from aiohttp import web

from .config import Settings
from .proxy import AnnouncementProxy, ControlError, UpstreamError, serialize_with_size

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
PROXY = web.AppKey("proxy", AnnouncementProxy)


def get_proxy(request: web.Request) -> AnnouncementProxy:
    return request.app[PROXY]


def json_response(data: dict, status: int = 200) -> web.Response:
    return web.json_response(
        data, status=status, dumps=lambda d: json.dumps(d, ensure_ascii=False)
    )


def announcement_payload(proxy: AnnouncementProxy, entry, **extra) -> dict:
    age = proxy.clock() - entry.checked_at
    return {
        "announcement": entry.text,
        "content_type": entry.content_type,
        **extra,
        "age_seconds": round(age, 3),
        "etag": entry.etag,
    }


def error_payload(proxy: AnnouncementProxy, exc: UpstreamError) -> dict:
    return {
        "error": "origin_unavailable",
        "detail": str(exc),
        "result": "error",
        "age_seconds": None if proxy.age() is None else round(proxy.age(), 3),
        "has_copy": proxy.entry is not None,
    }


async def index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def handle_read(request: web.Request) -> web.StreamResponse:
    proxy = get_proxy(request)
    try:
        entry, result, stale = await proxy.read_entry()
    except UpstreamError as exc:
        return json_response(error_payload(proxy, exc), status=502)
    payload = announcement_payload(
        proxy, entry, result=result, stale=stale, verified=False
    )
    payload["mode"] = "full"
    return web.Response(
        body=serialize_with_size(payload),
        content_type="application/json",
        charset="utf-8",
    )


async def handle_verify(request: web.Request) -> web.StreamResponse:
    proxy = get_proxy(request)
    base_etag = request.query.get("base_etag") or request.headers.get("If-None-Match")
    try:
        result = await proxy.verify_incremental(base_etag)
    except UpstreamError as exc:
        return json_response(error_payload(proxy, exc), status=502)
    return web.Response(
        body=result.body,
        content_type="application/json",
        charset="utf-8",
        headers={"ETag": result.etag} if result.etag else {},
    )


async def handle_state(request: web.Request) -> web.StreamResponse:
    proxy = get_proxy(request)
    data: dict = {"cache": proxy.snapshot()}
    try:
        data["origin"] = await proxy.origin_state()
        data["origin_reachable"] = True
    except UpstreamError as exc:
        data["origin"] = {"error": str(exc)}
        data["origin_reachable"] = False
    return json_response(data)


async def handle_set_announcement(request: web.Request) -> web.StreamResponse:
    return await control(request, "announcement")


async def handle_set_delay(request: web.Request) -> web.StreamResponse:
    return await control(request, "delay")


async def handle_set_fail(request: web.Request) -> web.StreamResponse:
    return await control(request, "fail")


async def control(request: web.Request, name: str) -> web.StreamResponse:
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return json_response({"error": "invalid_json"}, status=400)
    if not isinstance(payload, dict):
        return json_response({"error": "invalid_json"}, status=400)
    try:
        result = await get_proxy(request).set_origin(name, payload)
    except ControlError as exc:
        return json_response(exc.payload, status=exc.status)
    except UpstreamError as exc:
        return json_response({"error": "origin_unavailable", "detail": str(exc)}, status=502)
    return json_response(result)


async def _close(app: web.Application) -> None:
    await app[PROXY].close()


def create_app(settings: Settings | None = None) -> web.Application:
    if settings is None:
        settings = Settings.from_env()
    app = web.Application()
    app[PROXY] = AnnouncementProxy(settings)
    app.router.add_get("/", index)
    app.router.add_get("/announcement", handle_read)
    app.router.add_get("/verify", handle_verify)
    app.router.add_get("/api/state", handle_state)
    app.router.add_post("/api/origin/announcement", handle_set_announcement)
    app.router.add_post("/api/origin/delay", handle_set_delay)
    app.router.add_post("/api/origin/fail", handle_set_fail)
    app.router.add_static("/static", STATIC_DIR)
    app.on_cleanup.append(_close)
    return app


def main() -> None:
    settings = Settings.from_env()
    web.run_app(create_app(settings), port=settings.port)


if __name__ == "__main__":
    main()
