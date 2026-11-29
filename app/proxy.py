import asyncio
import time
from dataclasses import dataclass

import aiohttp

from .config import Settings


class UpstreamError(Exception):
    """Origin could not provide an announcement."""


class ControlError(Exception):
    """Origin rejected (or failed to accept) a control-plane update."""

    def __init__(self, status: int, payload: dict):
        super().__init__(payload.get("error", f"origin returned HTTP {status}"))
        self.status = status
        self.payload = payload


@dataclass
class CacheEntry:
    body: bytes
    etag: str | None
    content_type: str
    checked_at: float


class AnnouncementProxy:
    """Single-process cache in front of the origin announcement endpoint.

    Freshness model (all ages measured from the last confirmed origin reply):
      * age < soft_ttl          -> fresh, served without contacting origin
      * soft_ttl <= age < hard  -> serve stale immediately, revalidate in background
      * age >= hard, or no copy -> caller must wait for an origin revalidation
    Verification always waits for the origin, using If-None-Match when a copy
    exists. Concurrent revalidations are shared (single-flight).
    """

    def __init__(self, settings: Settings, clock=time.monotonic):
        settings.validate()
        self.settings = settings
        self.clock = clock
        self.origin_url = settings.origin_url.rstrip("/")
        self.entry: CacheEntry | None = None
        self.origin_hits = 0
        self.not_modified_hits = 0
        self._lock: asyncio.Lock | None = None
        self._inflight: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None

    # -- runtime ---------------------------------------------------------

    def _runtime(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()

    async def close(self) -> None:
        task = self._inflight
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def age(self) -> float | None:
        if self.entry is None:
            return None
        return self.clock() - self.entry.checked_at

    def is_fresh(self) -> bool:
        age = self.age()
        return age is not None and age < self.settings.soft_ttl

    def is_usable_stale(self) -> bool:
        age = self.age()
        return (
            age is not None
            and self.settings.soft_ttl <= age < self.settings.hard_ttl
        )

    # -- origin ----------------------------------------------------------

    async def _request_origin(self, etag: str | None) -> tuple[int, bytes, str | None, str]:
        self._runtime()
        assert self._session is not None
        headers = {"If-None-Match": etag} if etag else {}
        timeout = aiohttp.ClientTimeout(total=self.settings.upstream_timeout)
        self.origin_hits += 1
        try:
            async with self._session.get(
                f"{self.origin_url}/announcement", headers=headers, timeout=timeout
            ) as resp:
                if resp.status == 304:
                    self.not_modified_hits += 1
                    return 304, b"", None, ""
                body = await resp.read()
                if resp.status != 200:
                    raise UpstreamError(f"origin returned HTTP {resp.status}")
                return (
                    200,
                    body,
                    resp.headers.get("ETag"),
                    resp.headers.get("Content-Type", "text/plain; charset=utf-8"),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise UpstreamError(f"origin unreachable: {exc.__class__.__name__}") from exc

    async def _do_revalidate(self) -> str:
        """Run one origin round-trip. Leaves checked_at untouched on failure."""
        etag = self.entry.etag if self.entry else None
        status, body, new_etag, ctype = await self._request_origin(etag)
        now = self.clock()
        if status == 304:
            if self.entry is None:
                raise UpstreamError("origin returned 304 but no cached copy exists")
            self.entry.checked_at = now
            return "not-modified"
        self.entry = CacheEntry(
            body=body,
            etag=new_etag,
            content_type=ctype,
            checked_at=now,
        )
        return "updated"

    async def _ensure_revalidation(self, skip_if_fresh: bool = False) -> asyncio.Task | None:
        """Return the in-flight revalidation, starting one if none is running.

        With skip_if_fresh, a revalidation that finished while we were waiting
        for the lock is reused instead of hitting the origin again.
        """
        self._runtime()
        assert self._lock is not None
        async with self._lock:
            if skip_if_fresh and self.is_fresh():
                return None
            if self._inflight is None or self._inflight.done():
                task = asyncio.create_task(self._do_revalidate())
                task.add_done_callback(self._consume_exception)
                self._inflight = task
            return self._inflight

    @staticmethod
    def _consume_exception(task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()

    # -- operations ------------------------------------------------------

    async def read(self) -> tuple[bytes, str, str, bool]:
        """Trial read. Returns (body, content_type, result, stale)."""
        if self.is_fresh():
            assert self.entry is not None
            return self.entry.body, self.entry.content_type, "cache", False

        if self.is_usable_stale():
            # Snapshot the copy before kicking off the refresh; the refresh may
            # replace self.entry while we are not waiting for it.
            entry = self.entry
            assert entry is not None
            await self._ensure_revalidation()
            return entry.body, entry.content_type, "stale", True

        task = await self._ensure_revalidation(skip_if_fresh=True)
        if task is None:
            # A revalidation completed while we waited for the lock.
            assert self.entry is not None
            return self.entry.body, self.entry.content_type, "cache", False
        await task
        assert self.entry is not None
        return self.entry.body, self.entry.content_type, "origin", False

    async def verify(self) -> tuple[bytes, str, str]:
        """Verification always waits for an origin reply (shared if in flight)."""
        task = await self._ensure_revalidation()
        assert task is not None
        outcome = await task
        assert self.entry is not None
        return self.entry.body, self.entry.content_type, outcome

    # -- introspection ---------------------------------------------------

    def snapshot(self) -> dict:
        age = self.age()
        return {
            "present": self.entry is not None,
            "age_seconds": None if age is None else round(age, 3),
            "fresh": self.is_fresh(),
            "usable_stale": self.is_usable_stale(),
            "hard_expired": age is not None and age >= self.settings.hard_ttl,
            "etag": self.entry.etag if self.entry else None,
            "revalidating": self._inflight is not None and not self._inflight.done(),
            "soft_ttl": self.settings.soft_ttl,
            "hard_ttl": self.settings.hard_ttl,
            "origin_hits": self.origin_hits,
            "not_modified": self.not_modified_hits,
        }

    # -- origin control plane -------------------------------------------

    async def _origin_request(self, method: str, path: str, payload: dict | None = None):
        self._runtime()
        assert self._session is not None
        timeout = aiohttp.ClientTimeout(total=3)
        try:
            async with self._session.request(
                method,
                f"{self.origin_url}{path}",
                json=payload,
                timeout=timeout,
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise ControlError(
                        resp.status,
                        body if isinstance(body, dict) else {"error": "origin_error"},
                    )
                return body
        except ControlError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise UpstreamError(str(exc)) from exc
        except ValueError as exc:
            raise UpstreamError("origin returned invalid JSON") from exc

    async def origin_state(self) -> dict:
        return await self._origin_request("GET", "/admin/state")

    async def set_origin(self, path: str, payload: dict) -> dict:
        return await self._origin_request("POST", f"/admin/{path}", payload)
