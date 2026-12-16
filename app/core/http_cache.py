"""
Bandwidth & Egress Optimization Middleware (GZip + ETag + Public Cache-Control)
=============================================================================
Reduces origin outbound bandwidth (Render egress) and database pressure:
1. SafeGZipMiddleware: Compresses non-streaming HTTP responses >= 500 bytes
   while bypassing SSE (/api/realtime/stream) and WebSockets.
2. PublicCacheControlMiddleware: Attaches Cache-Control and ETag headers to
   anonymous public GET/HEAD JSON responses and serves 304 Not Modified
   (0-byte body) on matching If-None-Match requests.
"""

import hashlib
from typing import Iterable, List, Optional, Tuple
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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

_MAX_ETAG_BUFFER_BYTES = 2 * 1024 * 1024  # 2 MB safety cap


def _get_header(headers: Iterable[Tuple[bytes, bytes]], name: bytes) -> Optional[str]:
    target = name.lower()
    for k, v in headers:
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def _has_header(headers: Iterable[Tuple[bytes, bytes]], name: bytes) -> bool:
    return _get_header(headers, name) is not None


def _resolve_public_cache_policy(path: str) -> Optional[str]:
    """Return Cache-Control value for safe anonymous public GET routes, else None."""
    # Never cache user-specific or redirect endpoints
    if "/users/me" in path or "/share/" in path or path.endswith("/share"):
        return None
    if "/booked-seats" in path or "/booked-by" in path or "/tickets" in path:
        return None

    is_public_v1 = path.startswith("/api/v1/") or path.startswith("/api/public/")
    is_public_act = any(path == p or path.startswith(p + "/") for p in _PUBLIC_ACTIVITIES_PREFIXES)

    if not (is_public_v1 or is_public_act):
        return None

    if any(marker in path for marker in _LIVE_FAST_MARKERS):
        return "public, max-age=3, s-maxage=5, stale-while-revalidate=10"

    return "public, max-age=15, s-maxage=30, stale-while-revalidate=60"


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if if_none_match.strip() == "*":
        return True
    candidates = [tag.strip() for tag in if_none_match.split(",") if tag.strip()]
    bare_etag = etag.removeprefix("W/")
    return any(c == etag or c.removeprefix("W/") == bare_etag for c in candidates)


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
    """Adds Cache-Control + ETag and handles 304 Not Modified on public JSON GETs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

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
        cache_control = _resolve_public_cache_policy(path)
        if not cache_control:
            await self.app(scope, receive, send)
            return

        if_none_match = _get_header(req_headers, b"if-none-match")

        start_message: Optional[Message] = None
        body_chunks: List[bytes] = []
        buffered_bytes = 0
        passthrough = False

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

                # Safety guard: bypass buffering for unexpectedly huge payloads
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
                etag = f'"{hashlib.blake2b(full_body, digest_size=12).hexdigest()}"'

                headers = [
                    (k, v)
                    for k, v in start_message["headers"]
                    if k.lower() not in (b"cache-control", b"etag", b"content-length")
                ]
                headers.append((b"cache-control", cache_control.encode("latin-1")))
                headers.append((b"etag", etag.encode("latin-1")))

                if if_none_match and _etag_matches(if_none_match, etag):
                    headers = [
                        (k, v)
                        for k, v in headers
                        if k.lower() not in (b"content-type", b"content-encoding")
                    ]
                    headers.append((b"content-length", b"0"))
                    await send({"type": "http.response.start", "status": 304, "headers": headers})
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return

                headers.append((b"content-length", str(len(full_body)).encode("latin-1")))
                await send({"type": "http.response.start", "status": 200, "headers": headers})
                await send({
                    "type": "http.response.body",
                    "body": b"" if method == "HEAD" else full_body,
                    "more_body": False,
                })
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)
