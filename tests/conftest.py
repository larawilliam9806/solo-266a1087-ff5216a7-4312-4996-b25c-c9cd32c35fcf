import aiohttp
import pytest
import pytest_asyncio

from app.config import Settings
from app.main import create_app
from app.origin import create_app as create_origin_app

pytest_plugins = ("pytest_asyncio",)


async def _start(app):
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


@pytest_asyncio.fixture
async def origin():
    runner, url = await _start(create_origin_app())
    yield url
    await runner.cleanup()


@pytest_asyncio.fixture
async def proxy_url(origin):
    settings = Settings(
        origin_url=origin,
        soft_ttl=0.3,
        hard_ttl=1.0,
        upstream_timeout=3.0,
        port=0,
    )
    runner, url = await _start(create_app(settings))
    yield url
    await runner.cleanup()


@pytest_asyncio.fixture
async def client():
    async with aiohttp.ClientSession() as session:
        yield session


def test_config_rejects_bad_ttls():
    with pytest.raises(ValueError):
        Settings(soft_ttl=10, hard_ttl=10).validate()
    with pytest.raises(ValueError):
        Settings(soft_ttl=-1, hard_ttl=10).validate()
    with pytest.raises(ValueError):
        Settings(upstream_timeout=0).validate()
