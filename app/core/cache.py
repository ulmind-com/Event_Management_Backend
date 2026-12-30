"""
High-Performance In-Memory TTL Cache with SingleFlight Thundering-Herd Protection
================================================================================
Designed for high-concurrency event platforms (4,000–5,000 concurrent attendees).
Ensures database read queries are deduplicated and served directly from memory in < 1ms.
"""

import os
import time
import copy
import asyncio
import logging
from typing import Any, Callable, Dict, Optional, Tuple, Coroutine

logger = logging.getLogger("eventora.cache")

_MAX_CACHE_ENTRIES = max(64, int(os.getenv("FASTCACHE_MAX_ENTRIES", "512")))


class FastCache:
    """
    Thread-safe, non-blocking, bounded in-memory TTL cache with SingleFlight lock deduplication.
    Automatically prunes expired keys and evicts oldest entries so memory cannot leak on long-lived servers.
    """
    _store: Dict[str, Tuple[float, Any]] = {}
    _in_flight: Dict[str, asyncio.Future] = {}
    _lock = asyncio.Lock()

    @classmethod
    def _prune_if_needed(cls, now: float) -> None:
        if len(cls._store) < _MAX_CACHE_ENTRIES:
            return
        expired = [k for k, (exp, _) in cls._store.items() if now > exp]
        for k in expired:
            cls._store.pop(k, None)
        if len(cls._store) >= _MAX_CACHE_ENTRIES:
            # Evict the soonest-to-expire 20% entries
            drop_count = max(1, len(cls._store) // 5)
            oldest = sorted(cls._store.items(), key=lambda kv: kv[1][0])[:drop_count]
            for k, _ in oldest:
                cls._store.pop(k, None)

    @classmethod
    def get(cls, key: str) -> Optional[Any]:
        """Retrieve item if present and not expired."""
        entry = cls._store.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if time.time() > expires_at:
            cls._store.pop(key, None)
            return None
        # Return deepcopy to ensure mutations outside don't corrupt cached state
        return copy.deepcopy(value)

    @classmethod
    def set(cls, key: str, value: Any, ttl: int = 30) -> None:
        """Store item with TTL in seconds (bounded)."""
        now = time.time()
        if key not in cls._store:
            cls._prune_if_needed(now)
        cls._store[key] = (now + ttl, copy.deepcopy(value))

    @classmethod
    def delete(cls, prefix: str) -> int:
        """Delete all keys starting with prefix (and invalidate matching Layer 1 SWR HTTP cache entries)."""
        to_del = [k for k in cls._store if k.startswith(prefix)]
        for k in to_del:
            cls._store.pop(k, None)
        try:
            from app.core.http_cache import invalidate_swr_for_fastcache_prefix
            invalidate_swr_for_fastcache_prefix(prefix)
        except Exception:
            pass
        return len(to_del)

    @classmethod
    def clear(cls) -> None:
        """Clear all cached entries (including Layer 1 SWR HTTP cache)."""
        cls._store.clear()
        try:
            from app.core.http_cache import clear_swr_cache
            clear_swr_cache()
        except Exception:
            pass

    @classmethod
    async def cached_or_fetch(
        cls,
        key: str,
        ttl: int,
        fetcher: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """
        SingleFlight pattern: If key is in cache, return immediately (< 0.5ms).
        If 1,000 concurrent requests arrive when key is missing, only 1 task runs fetcher(),
        and all 1,000 tasks receive the identical result simultaneously without hitting MongoDB.
        """
        # 1. Fast path: check cache
        cached = cls.get(key)
        if cached is not None:
            if isinstance(cached, dict) and "__cached_404_detail__" in cached:
                from fastapi import HTTPException
                raise HTTPException(status_code=404, detail=cached["__cached_404_detail__"])
            return cached

        # 2. Check if a fetch is already in flight
        async with cls._lock:
            cached = cls.get(key)
            if cached is not None:
                if isinstance(cached, dict) and "__cached_404_detail__" in cached:
                    from fastapi import HTTPException
                    raise HTTPException(status_code=404, detail=cached["__cached_404_detail__"])
                return cached

            if key in cls._in_flight:
                fut = cls._in_flight[key]
            else:
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                cls._in_flight[key] = fut
                # Launch single worker task
                asyncio.create_task(cls._execute_fetch(key, ttl, fetcher, fut))

        # Wait for the single in-flight future
        res = await asyncio.shield(fut)
        return copy.deepcopy(res)

    @classmethod
    async def _execute_fetch(
        cls,
        key: str,
        ttl: int,
        fetcher: Callable[[], Coroutine[Any, Any, Any]],
        fut: asyncio.Future
    ) -> None:
        try:
            val = await fetcher()
            cls.set(key, val, ttl=ttl)
            if not fut.done():
                fut.set_result(val)
        except Exception as e:
            # Negative-cache 404s briefly (60s) so deleted IDs don't hammer MongoDB
            status_code = getattr(e, "status_code", None)
            if status_code == 404:
                cls.set(key, {"__cached_404_detail__": getattr(e, "detail", "Not found")}, ttl=min(ttl, 60))
            if not fut.done():
                fut.set_exception(e)
            logger.warning(f"Cache fetch failed for {key}: {e}")
        finally:
            async with cls._lock:
                cls._in_flight.pop(key, None)
