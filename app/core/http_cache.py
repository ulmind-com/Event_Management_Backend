"""
Layer 1 Bandwidth & Egress Optimization Middleware (GZip + SWR Cache + ETag/304)
================================================================================
Architecture order:
  Layer 1: PublicCacheControlMiddleware (Stale-While-Revalidate + ETag/304 response cache)
  Layer 2: GlobalRateLimitMiddleware (Sliding-window IP rate limiter)
  Layer 3: FastAPI API Gateway (Routers -> Bounded FastCache -> MongoDB)

Behavior:
- On HIT (age <= fresh_ttl): returns cached JSON instantaneously (<1ms, X-Cache: HIT).
- On STALE (fresh_ttl < age <= fresh_ttl + stale_ttl): returns previous cached data
  immediately (X-Cache: STALE) while triggering ONE deduplicated background refresh
  that swaps in the latest data for subsequent requests — zero UI wait, minimal DB load!
- On matching If-None-Match: returns 304 Not Modified (0-byte body) on HIT, STALE, or MISS.
- Automatically invalidates relevant cached responses when FastCache.delete() runs.
"""

import asyncio
import hashlib
import logging
import os
import time
from typing import Dict, Iterable, List, Optional, Set, Tuple
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("eventora.http_cache")

_LIVE_FAST_MARKERS = (
    "/live/",
    "/events/live",
    "/live-stage",
    "/current-performer",
    "/leaderboard",
    "/results",
    "/final-participants",
    "/attendance-list",
)

_PUBLIC_ACTIVITIES_PREFIXES = (
    "/api/activities/events",
    "/api/activities/competitions",
    "/api/activities/courses",
    "/api/activities/merchandise",
)

_BYPASS_MARKERS = (
    "/users/me",
    "/share/",
    "/booked-seats",
    "/booked-by",
    "/tickets",
    "/my-votes",
    "/my-registration",
    "/eligibility",
)

_MAX_ETAG_BUFFER_BYTES = 2 * 1024 * 1024  # 2 MB safety cap for ETag hashing
_MAX_SWR_BODY_BYTES = max(65536, int(os.getenv("SWR_MAX_BODY_BYTES", str(512 * 1024))))
_MAX_SWR_ENTRIES = max(64, int(os.getenv("SWR_MAX_ENTRIES", "256")))


class _SWREntry:
    __slots__ = ("body", "etag", "headers", "cache_control", "stored_at", "fresh_ttl", "stale_ttl")

    def __init__(
        self,
        body: bytes,
        etag: str,
        headers: List[Tuple[bytes, bytes]],
        cache_control: str,
        stored_at: float,
        fresh_ttl: float,
        stale_ttl: float,
    ) -> None:
        self.body = body
        self.etag = etag
        self.headers = headers
        self.cache_control = cache_control
        self.stored_at = stored_at
        self.fresh_ttl = fresh_ttl
        self.stale_ttl = stale_ttl


# Module-level bounded SWR store shared across invalidation hooks
_swr_store: Dict[str, _SWREntry] = {}
_swr_refreshing: Set[str] = set()
_swr_generation = 0


def invalidate_swr_for_fastcache_prefix(prefix: str) -> int:
    """Best-effort invalidation of Layer 1 SWR responses when FastCache.delete(prefix) fires."""
    global _swr_generation
    if not _swr_store or not prefix:
        return 0

    p = prefix.strip()
    tokens: List[str] = []
    if p.startswith("pub_lb_"):
        cid = p[len("pub_lb_"):]
        if cid:
            tokens.extend([cid, "/leaderboard", "/results"])
    elif p.startswith("pub_gallery_"):
        cid = p[len("pub_gallery_"):]
        if cid:
            tokens.append(cid)
    elif p.startswith("pub_rounds_"):
        cid = p[len("pub_rounds_"):]
        if cid:
            tokens.append(cid)
    elif p.startswith("pub_live_stage_"):
        cid = p[len("pub_live_stage_"):]
        if cid:
            tokens.append(cid)
    elif "homepage" in p:
        tokens.append("/homepage")
    elif "competition" in p:
        tokens.extend(["/competitions", "/homepage"])
    elif "event" in p:
        tokens.extend(["/events", "/homepage"])
    elif "banner" in p or "sponsor" in p or "cms" in p or "setting" in p:
        tokens.append("/api/")
    else:
        tokens.append(p)

    # For specific competition/event IDs, remove only keys matching that ID
    id_only = p.startswith(("pub_lb_", "pub_gallery_", "pub_rounds_", "pub_live_stage_")) and len(p.split("_")[-1]) >= 8
    target_id = p.split("_")[-1] if id_only else None

    removed = 0
    to_del = []
    for key in _swr_store:
        if target_id:
            if target_id in key:
                to_del.append(key)
        elif any(t in key for t in tokens):
            to_del.append(key)

    for key in to_del:
        _swr_store.pop(key, None)
        removed += 1

    if removed:
        _swr_generation += 1
    return removed


def clear_swr_cache() -> None:
    global _swr_generation
    _swr_store.clear()
    _swr_refreshing.clear()
    _swr_generation += 1


def _prune_swr_if_needed(now: float) -> None:
    if len(_swr_store) < _MAX_SWR_ENTRIES:
        return
    expired = [
        k for k, e in _swr_store.items()
        if (now - e.stored_at) > (e.fresh_ttl + e.stale_ttl)
    ]
    for k in expired:
        _swr_store.pop(k, None)
    if len(_swr_store) >= _MAX_SWR_ENTRIES:
        drop_n = max(1, len(_swr_store) // 5)
        victims = sorted(_swr_store.items(), key=lambda kv: kv[1].stored_at)[:drop_n]
        for k, _ in victims:
            _swr_store.pop(k, None)


def _get_header(headers: Iterable[Tuple[bytes, bytes]], name: bytes) -> Optional[str]:
    target = name.lower()
    for k, v in headers:
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def _has_header(headers: Iterable[Tuple[bytes, bytes]], name: bytes) -> bool:
    return _get_header(headers, name) is not None


def _resolve_public_cache_policy(path: str) -> Optional[Tuple[str, float, float]]:
    """Return (Cache-Control header, fresh_ttl_s, stale_ttl_s) for safe anonymous public GETs."""
    if path.endswith("/share") or any(m in path for m in _BYPASS_MARKERS):
        return None

    is_public_v1 = path.startswith("/api/v1/") or path.startswith("/api/public/")
    is_public_act = any(path == p or path.startswith(p + "/") for p in _PUBLIC_ACTIVITIES_PREFIXES)

    if not (is_public_v1 or is_public_act):
        return None

    if any(marker in path for marker in _LIVE_FAST_MARKERS):
        return ("public, max-age=3, s-maxage=5, stale-while-revalidate=10", 3.0, 10.0)

    if any(marker in path for marker in ("/website-settings", "/important-links", "/banners", "/contact-info")):
        return ("public, max-age=60, s-maxage=120, stale-while-revalidate=600", 60.0, 600.0)

    return ("public, max-age=15, s-maxage=30, stale-while-revalidate=60", 15.0, 60.0)


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if if_none_match.strip() == "*":
        return True
    candidates = [tag.strip() for tag in if_none_match.split(",") if tag.strip()]
    bare_etag = etag.removeprefix("W/")
    return any(c == etag or c.removeprefix("W/") == bare_etag for c in candidates)


async def _empty_receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


class SafeGZipMiddleware:
    """GZip compresses HTTP responses >= minimum_size while bypassing SSE streams."""

    def __init__(self, app: ASGIApp, minimum_size: int = 500) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path.startswith("/api/realtime/stream"):
            await self.app(scope, receive, send)
            return

        accept = _get_header(scope.get("headers", ()), b"accept") or ""
        if "text/event-stream" in accept.lower():
            await self.app(scope, receive, send)
            return

        await self.gzip(scope, receive, send)


class PublicCacheControlMiddleware:
    """
    Layer 1 Stale-While-Revalidate (SWR) HTTP Response Cache + ETag/304 Middleware.
    Serves previous cached data immediately on STALE and swaps in fresh data via
    a single deduplicated background refresh.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _build_cache_key(path: str, raw_qs: bytes) -> str:
        if not raw_qs:
            return path
        qs_str = raw_qs.decode("latin-1")
        parts = sorted(p for p in qs_str.split("&") if p)
        return f"{path}?{'&'.join(parts)}" if parts else path

    @staticmethod
    def _store_entry(
        cache_key: str,
        full_body: bytes,
        raw_headers: List[Tuple[bytes, bytes]],
        cache_control: str,
        fresh_ttl: float,
        stale_ttl: float,
    ) -> _SWREntry:
        etag = f'"{hashlib.blake2b(full_body, digest_size=12).hexdigest()}"'
        base_headers = [
            (k, v)
            for k, v in raw_headers
            if k.lower() not in (b"cache-control", b"etag", b"content-length", b"x-cache")
        ]
        base_headers.append((b"cache-control", cache_control.encode("latin-1")))
        base_headers.append((b"etag", etag.encode("latin-1")))
        entry = _SWREntry(
            body=full_body,
            etag=etag,
            headers=base_headers,
            cache_control=cache_control,
            stored_at=time.monotonic(),
            fresh_ttl=fresh_ttl,
            stale_ttl=stale_ttl,
        )
        if len(full_body) <= _MAX_SWR_BODY_BYTES:
            _prune_swr_if_needed(entry.stored_at)
            _swr_store[cache_key] = entry
        return entry

    async def _send_entry(
        self,
        send: Send,
        entry: _SWREntry,
        method: str,
        if_none_match: Optional[str],
        cache_status: str,
    ) -> None:
        headers = list(entry.headers)
        headers.append((b"x-cache", cache_status.encode("latin-1")))

        if if_none_match and _etag_matches(if_none_match, entry.etag):
            headers = [
                (k, v)
                for k, v in headers
                if k.lower() not in (b"content-type", b"content-encoding")
            ]
            headers.append((b"content-length", b"0"))
            await send({"type": "http.response.start", "status": 304, "headers": headers})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        headers.append((b"content-length", str(len(entry.body)).encode("latin-1")))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({
            "type": "http.response.body",
            "body": b"" if method == "HEAD" else entry.body,
            "more_body": False,
        })

    async def _background_refresh(
        self,
        orig_scope: Scope,
        cache_key: str,
        cache_control: str,
        fresh_ttl: float,
        stale_ttl: float,
        start_gen: int,
    ) -> None:
        try:
            refresh_headers = [
                (k, v)
                for k, v in orig_scope.get("headers", ())
                if k.lower() not in (b"if-none-match", b"accept-encoding")
            ]
            refresh_scope: Scope = {
                **orig_scope,
                "method": "GET",
                "headers": refresh_headers,
                "_uti_swr_refresh": True,
            }
            captured_start: Optional[Message] = None
            chunks: List[bytes] = []
            buffered = 0
            aborted = False

            async def capture_send(msg: Message) -> None:
                nonlocal captured_start, buffered, aborted
                if aborted:
                    return
                if msg["type"] == "http.response.start":
                    status = msg.get("status", 500)
                    hdrs = list(msg.get("headers", []))
                    ctype = (_get_header(hdrs, b"content-type") or "").lower()
                    existing_cc = (_get_header(hdrs, b"cache-control") or "").lower()
                    if (
                        status != 200
                        or "application/json" not in ctype
                        or "no-store" in existing_cc
                        or "private" in existing_cc
                    ):
                        aborted = True
                        return
                    captured_start = {"type": "http.response.start", "status": 200, "headers": hdrs}
                elif msg["type"] == "http.response.body" and captured_start is not None:
                    b = msg.get("body", b"")
                    buffered += len(b)
                    if buffered > _MAX_SWR_BODY_BYTES:
                        aborted = True
                        chunks.clear()
                        return
                    if b:
                        chunks.append(b)

            await self.app(refresh_scope, _empty_receive, capture_send)
            if not aborted and captured_start is not None and start_gen == _swr_generation:
                self._store_entry(
                    cache_key,
                    b"".join(chunks),
                    captured_start["headers"],
                    cache_control,
                    fresh_ttl,
                    stale_ttl,
                )
        except Exception as exc:
            logger.debug(f"SWR background refresh skipped for {cache_key}: {exc}")
        finally:
            _swr_refreshing.discard(cache_key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if method not in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return

        req_headers = scope.get("headers", ())
        if _has_header(req_headers, b"authorization"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        policy = _resolve_public_cache_policy(path)
        if not policy:
            await self.app(scope, receive, send)
            return

        cache_control, fresh_ttl, stale_ttl = policy
        cache_key = self._build_cache_key(path, scope.get("query_string", b""))
        if_none_match = _get_header(req_headers, b"if-none-match")

        # ── Layer 1 Cache Lookup (Fresh HIT or Instant STALE + Background Revalidate) ──
        cached = _swr_store.get(cache_key)
        if cached is not None:
            age = time.monotonic() - cached.stored_at
            if age <= cached.fresh_ttl:
                await self._send_entry(send, cached, method, if_none_match, "HIT")
                return
            if age <= (cached.fresh_ttl + cached.stale_ttl):
                # Serve previous data immediately, swap in fresh data in background (single-flight)
                if cache_key not in _swr_refreshing:
                    _swr_refreshing.add(cache_key)
                    asyncio.create_task(
                        self._background_refresh(
                            scope, cache_key, cache_control, fresh_ttl, stale_ttl, _swr_generation
                        )
                    )
                await self._send_entry(send, cached, method, if_none_match, "STALE")
                return
            # Past stale window — drop expired entry and fall through to origin
            _swr_store.pop(cache_key, None)

        # ── Cache MISS: pass through Layer 2 (Rate Limiter) -> Layer 3 (API Gateway) ──
        start_message: Optional[Message] = None
        body_chunks: List[bytes] = []
        buffered_bytes = 0
        passthrough = False
        req_gen = _swr_generation

        async def send_wrapper(message: Message) -> None:
            nonlocal start_message, buffered_bytes, passthrough

            if passthrough:
                await send(message)
                return

            msg_type = message["type"]
            if msg_type == "http.response.start":
                status = message.get("status", 200)
                raw_headers: List[Tuple[bytes, bytes]] = list(message.get("headers", []))
                content_type = (_get_header(raw_headers, b"content-type") or "").lower()
                existing_cc = (_get_header(raw_headers, b"cache-control") or "").lower()

                if (
                    status != 200
                    or "application/json" not in content_type
                    or "no-store" in existing_cc
                    or "private" in existing_cc
                ):
                    passthrough = True
                    await send(message)
                    return

                start_message = {"type": msg_type, "status": status, "headers": raw_headers}
                return

            if msg_type == "http.response.body":
                if start_message is None:
                    passthrough = True
                    await send(message)
                    return

                chunk = message.get("body", b"")
                more_body = message.get("more_body", False)
                buffered_bytes += len(chunk)

                if buffered_bytes > _MAX_ETAG_BUFFER_BYTES:
                    passthrough = True
                    await send(start_message)
                    for prev in body_chunks:
                        await send({"type": "http.response.body", "body": prev, "more_body": True})
                    body_chunks.clear()
                    await send(message)
                    return

                if chunk:
                    body_chunks.append(chunk)

                if more_body:
                    return

                full_body = b"".join(body_chunks)
                body_chunks.clear()
                if req_gen == _swr_generation and method == "GET":
                    entry = self._store_entry(
                        cache_key, full_body, start_message["headers"], cache_control, fresh_ttl, stale_ttl
                    )
                else:
                    etag = f'"{hashlib.blake2b(full_body, digest_size=12).hexdigest()}"'
                    hdrs = [
                        (k, v)
                        for k, v in start_message["headers"]
                        if k.lower() not in (b"cache-control", b"etag", b"content-length", b"x-cache")
                    ]
                    hdrs.append((b"cache-control", cache_control.encode("latin-1")))
                    hdrs.append((b"etag", etag.encode("latin-1")))
                    entry = _SWREntry(
                        body=full_body,
                        etag=etag,
                        headers=hdrs,
                        cache_control=cache_control,
                        stored_at=time.monotonic(),
                        fresh_ttl=fresh_ttl,
                        stale_ttl=stale_ttl,
                    )

                await self._send_entry(send, entry, method, if_none_match, "MISS")
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)
