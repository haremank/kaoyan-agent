"""Read-only JSON byte cache (orjson + bounded LRU/TTL + ETag + stat fingerprint).

Designed for low-memory high-read-QPS endpoints:
- Stores immutable pre-serialized UTF-8 JSON bytes + short SHA-1 ETag so cache
  hits skip dict copying, JSON serialization, and AnyIO threadpool hops.
- Auto-invalidates when backing SQLite file (st_ino, st_mtime_ns, st_size) changes
  (atomic blue/green swap safe).
- Stat results are cached briefly (default 1.0s) to avoid syscall storms under
  high concurrency.
- Automatically bypassed under pytest unless KAUYAN_READ_CACHE=1 is explicit.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import Request, Response

try:
    import orjson as _orjson
except Exception:  # pragma: no cover
    _orjson = None  # type: ignore[assignment]


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, set):
        return sorted(obj)
    return str(obj)


def dumps_json(payload: Any) -> bytes:
    """Fast UTF-8 JSON serialization using orjson when installed."""
    if _orjson is not None:
        return _orjson.dumps(payload, default=_json_default)
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), default=_json_default
    ).encode("utf-8")


def make_etag(blob: bytes) -> str:
    """Weak-safe quoted ETag derived from serialized bytes."""
    return '"' + hashlib.sha1(blob).hexdigest()[:16] + '"'


def cache_enabled() -> bool:
    """Return True when in-process read response cache should be active."""
    raw = os.environ.get("KAUYAN_READ_CACHE")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    # Under pytest, avoid cross-test cache pollution unless explicitly opted in.
    return not bool(os.environ.get("PYTEST_CURRENT_TEST"))


_STAT_LOCK = threading.Lock()
_STAT_CACHE: dict[str, tuple[float, tuple[int, int, int]]] = {}
_STAT_TTL_S = 1.0


def file_fp(path: Path | str | None) -> tuple[int, int, int]:
    """Return (st_ino, st_mtime_ns, st_size) cached briefly for hot read paths."""
    if path is None:
        return (0, 0, 0)
    key = str(path)
    use_cache = cache_enabled()
    now = time.monotonic()
    if use_cache:
        hit = _STAT_CACHE.get(key)
        if hit is not None and (now - hit[0]) < _STAT_TTL_S:
            return hit[1]
    try:
        st = os.stat(key)
        fp = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        fp = (0, 0, 0)
    if use_cache:
        with _STAT_LOCK:
            if len(_STAT_CACHE) > 256:
                _STAT_CACHE.clear()
            _STAT_CACHE[key] = (now, fp)
    return fp


class ByteLRUCache:
    """Thread-safe bounded LRU + TTL cache for (json_bytes, etag).

    Bounded on two axes (KAOYAN-AUDIT-OPT-20261227-01 S1-b): entry count AND
    total bytes. Previously only the entry count was capped, so a few hundred
    KB-sized paginated JSON responses could grow one worker's cache into the
    hundreds of MB under a 1600M cgroup. A single item larger than
    `max_item_bytes` is not cached at all (still returned to the caller)."""

    def __init__(self, max_entries: int = 4096, ttl_s: float = 300.0,
                 max_bytes: int = 64 << 20, max_item_bytes: int = 256 << 10) -> None:
        self._max = max(16, int(max_entries))
        self._ttl = float(ttl_s)
        self._max_bytes = max(0, int(max_bytes))
        self._max_item = max(0, int(max_item_bytes))
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, tuple[float, bytes, str]] = OrderedDict()
        self._bytes = 0

    def get(self, key: Any) -> tuple[bytes, str] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            exp, blob, etag = entry
            if now >= exp:
                self._data.pop(key, None)
                self._bytes -= len(blob)
                return None
            self._data.move_to_end(key)
            return blob, etag

    def set(self, key: Any, payload: Any) -> tuple[bytes, str]:
        blob = payload if isinstance(payload, bytes) else dumps_json(payload)
        etag = make_etag(blob)
        exp = time.monotonic() + self._ttl
        with self._lock:
            prev = self._data.pop(key, None)
            if prev is not None:
                self._bytes -= len(prev[1])
            if len(blob) > self._max_item:
                # oversize: evict nothing, cache nothing, just hand it back
                self._evict_locked()
                return blob, etag
            self._data[key] = (exp, blob, etag)
            self._bytes += len(blob)
            self._evict_locked()
        return blob, etag

    def _evict_locked(self) -> None:
        while self._data and (len(self._data) > self._max or self._bytes > self._max_bytes):
            _, (_, old_blob, _) = self._data.popitem(last=False)
            self._bytes -= len(old_blob)

    @property
    def bytes_used(self) -> int:
        with self._lock:
            return self._bytes

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._bytes = 0


def json_cached_response(
    request: Request | None,
    blob: bytes,
    etag: str | None = None,
    cache_control: str = "public, max-age=60, stale-while-revalidate=300",
) -> Response:
    """Return zero-copy JSON Response (or 304 Not Modified on ETag match)."""
    headers = {"Cache-Control": cache_control}
    if etag:
        headers["ETag"] = etag
        if request is not None:
            inm = request.headers.get("if-none-match")
            if _etag_matches(inm, etag):
                return Response(status_code=304, headers=headers)
    return Response(content=blob, media_type="application/json", headers=headers)


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.2: `If-None-Match: *` matches any current representation;
    otherwise compare against the comma-separated entity-tag list, weak `W/`
    prefix allowed for comparison. The old substring test (`etag in inm`) could
    never match `*` and mis-handled lists."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    for raw in if_none_match.split(","):
        tag = raw.strip()
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag == etag:
            return True
    return False


# Shared module-level caches (size tunable via env; bounded for low-RAM hosts).
def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, str(default)).strip())
    except (ValueError, AttributeError):
        v = default
    return max(lo, min(hi, v))


FACETS_CACHE = ByteLRUCache(
    max_entries=16,
    ttl_s=float(_env_int("KAUYAN_FACETS_TTL_S", 300, 10, 3600)),
)
AUTOCOMPLETE_CACHE = ByteLRUCache(
    max_entries=_env_int("KAUYAN_AUTOCOMPLETE_CACHE_MAX", 2048, 64, 20000),
    ttl_s=float(_env_int("KAUYAN_AUTOCOMPLETE_TTL_S", 300, 10, 3600)),
)
QUERY_CACHE = ByteLRUCache(
    max_entries=_env_int("KAUYAN_QUERY_CACHE_MAX", 4096, 64, 30000),
    ttl_s=float(_env_int("KAUYAN_QUERY_TTL_S", 180, 10, 3600)),
)
class AsyncSingleFlight:
    """Event-loop local in-flight request coalescer (prevents cache stampedes).

    When N coroutines miss cache for the same key concurrently, only the leader
    runs `factory()`; the other N-1 await the leader's Future. Exceptions are
    propagated to all waiters and never stuck in `_inflight`.

    `factory()` is bounded by `timeout_s` (KAOYAN-AUDIT-OPT-20261227-01 S1-b):
    a factory that hangs forever used to pin its key in `_inflight` for the
    life of the process, so every later request for that key also hung. On
    timeout all waiters get `asyncio.TimeoutError` and the key is released.

    Keyed by `(id(loop), key)`. `id()` reuse after a loop is garbage-collected
    is only observable if `_inflight` still holds an entry for the dead loop,
    which cannot happen: every entry is removed when its runner settles.
    """

    DEFAULT_TIMEOUT_S = 30.0

    def __init__(self, timeout_s: float | None = None) -> None:
        self._inflight: dict[tuple[int, Any], asyncio.Future] = {}
        # F-01：保存后台 Task 强引用，防事件循环弱引用在 GC 时销毁挂起任务导致热点键死锁
        self._tasks: set[asyncio.Task] = set()
        if timeout_s is not None:
            tv = float(timeout_s)
            if tv <= 0:
                raise ValueError("timeout_s must be positive")
            self._timeout_s = tv
        else:
            self._timeout_s = self.DEFAULT_TIMEOUT_S

    def stats(self) -> dict[str, int]:
        """只读观测快照（供 /api/metrics 与 2h Soak 排查悬挂键泄漏）。"""
        return {"inflight_keys": len(self._inflight), "tasks": len(self._tasks)}

    async def do(self, key: Any, factory: Callable[[], Awaitable[Any]]) -> Any:
        loop = asyncio.get_running_loop()
        fkey = (id(loop), key)
        fut = self._inflight.get(fkey)
        if fut is not None:
            return await asyncio.shield(fut)
        fut = loop.create_future()
        self._inflight[fkey] = fut

        async def _runner():
            try:
                res = await asyncio.wait_for(factory(), self._timeout_s)
            except Exception as exc:
                self._inflight.pop(fkey, None)
                if not fut.done():
                    fut.set_exception(exc)
                    fut.exception()
            except BaseException as exc:
                self._inflight.pop(fkey, None)
                if not fut.done():
                    fut.set_exception(exc)
                    fut.exception()
                if not isinstance(exc, asyncio.CancelledError):
                    raise
            else:
                self._inflight.pop(fkey, None)
                if not fut.done():
                    fut.set_result(res)

        task = loop.create_task(_runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await asyncio.shield(fut)


FLIGHT = AsyncSingleFlight()


SEARCH_CACHE = ByteLRUCache(
    max_entries=_env_int("KAUYAN_SEARCH_CACHE_MAX", 2048, 64, 20000),
    ttl_s=float(_env_int("KAUYAN_SEARCH_TTL_S", 180, 10, 3600)),
)
DETAIL_CACHE = ByteLRUCache(
    max_entries=_env_int("KAUYAN_DETAIL_CACHE_MAX", 2048, 64, 20000),
    ttl_s=float(_env_int("KAUYAN_DETAIL_TTL_S", 180, 10, 3600)),
)
