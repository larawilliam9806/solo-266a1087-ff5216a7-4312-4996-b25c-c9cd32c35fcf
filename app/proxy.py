import asyncio
import json
import time
from dataclasses import dataclass

import aiohttp

from .config import Settings
from .delta import PATCH_FORMAT, build_patch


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

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


@dataclass
class Verification:
    """The exact response body chosen for one verification request."""

    body: bytes
    mode: str
    etag: str | None
    outcome: str


def _json_bytes(payload: dict) -> bytes:
    # Compact encoding is what actually goes on the wire, so the full/delta
    # size comparison must use the same serialization.
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def serialize_with_size(payload: dict) -> bytes:
    """Serialize *payload*, adding ``response_bytes`` equal to the final size.

    The value is the number of UTF-8 bytes the client actually receives, so
    the playback page can show the real transfer size of each response.
    """
    candidate = dict(payload)
    candidate["response_bytes"] = 0
    body = _json_bytes(candidate)
    for _ in range(10):
        if len(body) == candidate["response_bytes"]:
            return body
        candidate["response_bytes"] = len(body)
        body = _json_bytes(candidate)
    raise ValueError("response_bytes did not converge")


class AnnouncementProxy:
    """Single-process cache in front of the origin announcement endpoint.

    Freshness model (all ages measured from the last confirmed origin reply):
      * age < soft_ttl          -> fresh, served without contacting origin
      * soft_ttl <= age < hard  -> serve stale immediately, revalidate in background
      * age >= hard, or no copy -> caller must wait for an origin revalidation
    Verification always waits for the origin, using If-None-Match when a copy
    exists. Concurrent revalidations are shared (single-flight).

    The cache keeps the current draft plus the two most recent *different*
    older drafts.  A verification request may name the draft currently shown
    on its screen (``base_etag``); when that draft is still retained, the
    proxy answers with a patch against it instead of the full announcement,
    provided the patch body is strictly smaller than the full response body.
    """

    HISTORY_SIZE = 3  # current draft + two different old drafts

    def __init__(self, settings: Settings, clock=time.monotonic):
        settings.validate()
        self.settings = settings
        self.clock = clock
        self.origin_url = settings.origin_url.rstrip("/")
        self._history: list[CacheEntry] = []
        self.origin_hits = 0
        self.not_modified_hits = 0
        self.delta_responses = 0
        self.full_responses = 0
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

    @property
    def entry(self) -> CacheEntry | None:
        return self._history[0] if self._history else None

    @property
    def history(self) -> list[CacheEntry]:
        """Newest first: current draft followed by retained old drafts."""
        return list(self._history)

    def age(self) -> float | None:
        entry = self.entry
        if entry is None:
            return None
        return self.clock() - entry.checked_at

    def is_fresh(self) -> bool:
        age = self.age()
        return age is not None and age < self.settings.soft_ttl

    def is_usable_stale(self) -> bool:
        age = self.age()
        return (
            age is not None
            and self.settings.soft_ttl <= age < self.settings.hard_ttl
        )

    def find_draft(self, etag: str | None) -> CacheEntry | None:
        """Look up a retained draft by the ETag its screen reported."""
        if not etag:
            return None
        for entry in self._history:
            if entry.etag == etag:
                return entry
        return None

    @staticmethod
    def _same_draft(one: CacheEntry, other: CacheEntry) -> bool:
        if one.etag is not None and other.etag is not None:
            return one.etag == other.etag
        return one.body == other.body

    def _record(self, entry: CacheEntry) -> None:
        history = [old for old in self._history if not self._same_draft(old, entry)]
        history.insert(0, entry)
        del history[self.HISTORY_SIZE :]
        self._history = history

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

    async def _do_revalidate(self) -> tuple[str, CacheEntry]:
        """Run one origin round-trip. Leaves checked_at untouched on failure."""
        etag = self.entry.etag if self.entry else None
        status, body, new_etag, ctype = await self._request_origin(etag)
        now = self.clock()
        if status == 304:
            entry = self.entry
            if entry is None:
                raise UpstreamError("origin returned 304 but no cached copy exists")
            entry.checked_at = now
            return "not-modified", entry
        entry = CacheEntry(
            body=body,
            etag=new_etag,
            content_type=ctype,
            checked_at=now,
        )
        self._record(entry)
        return "updated", entry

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

    async def read_entry(self) -> tuple[CacheEntry, str, bool]:
        """Trial read. Returns (entry, result, stale) where entry is a snapshot."""
        if self.is_fresh():
            assert self.entry is not None
            return self.entry, "cache", False

        if self.is_usable_stale():
            # Snapshot the copy before kicking off the refresh; the refresh may
            # replace self.entry while we are not waiting for it.  This path
            # never queues behind an in-flight flight, so trial reads stay
            # available while a verification is waiting for the origin.
            entry = self.entry
            assert entry is not None
            await self._ensure_revalidation()
            return entry, "stale", True

        task = await self._ensure_revalidation(skip_if_fresh=True)
        if task is None:
            # A revalidation completed while we waited for the lock.
            assert self.entry is not None
            return self.entry, "cache", False
        await task
        assert self.entry is not None
        return self.entry, "origin", False

    async def read(self) -> tuple[bytes, str, str, bool]:
        """Trial read. Returns (body, content_type, result, stale)."""
        entry, result, stale = await self.read_entry()
        return entry.body, entry.content_type, result, stale

    async def verify(self) -> tuple[bytes, str, str]:
        """Verification always waits for an origin reply (shared if in flight)."""
        task = await self._ensure_revalidation()
        assert task is not None
        outcome, entry = await task
        return entry.body, entry.content_type, outcome

    async def verify_incremental(self, base_etag: str | None = None) -> Verification:
        """Verify and choose a full or delta representation for this caller.

        All concurrent callers share one origin round-trip.  Each caller's
        base draft is looked up *after* the shared flight, so pages sitting on
        different drafts each get a patch rooted at the draft they reported.
        """
        task = await self._ensure_revalidation()
        assert task is not None
        outcome, entry = await task

        age = self.clock() - entry.checked_at
        common = {
            "result": outcome,
            "verified": True,
            "stale": False,
            "age_seconds": round(age, 3),
            "etag": entry.etag,
            "content_type": entry.content_type,
        }
        full_body = serialize_with_size(
            {**common, "mode": "full", "announcement": entry.text}
        )

        base = self.find_draft(base_etag)
        if base is not None and base is not entry:
            patch = build_patch(base.text, entry.text)
            if patch is not None:
                delta_body = serialize_with_size(
                    {
                        **common,
                        "mode": "delta",
                        "format": PATCH_FORMAT,
                        "base_etag": base.etag,
                        "patch": patch,
                    }
                )
                if len(delta_body) < len(full_body):
                    self.delta_responses += 1
                    return Verification(delta_body, "delta", entry.etag, outcome)

        self.full_responses += 1
        return Verification(full_body, "full", entry.etag, outcome)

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
            "retained": [
                {"etag": entry.etag, "bytes": len(entry.body)}
                for entry in self._history
            ],
            "retained_old_drafts": max(0, len(self._history) - 1),
            "revalidating": self._inflight is not None and not self._inflight.done(),
            "soft_ttl": self.settings.soft_ttl,
            "hard_ttl": self.settings.hard_ttl,
            "origin_hits": self.origin_hits,
            "not_modified": self.not_modified_hits,
            "delta_responses": self.delta_responses,
            "full_responses": self.full_responses,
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
