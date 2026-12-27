"""
Layer 2 Global Rate Limiter Middleware (Sliding-Window, Pure ASGI)
==================================================================
Sits right behind Layer 1 (SWR HTTP Cache) and in front of Layer 3 (FastAPI API Gateway + MongoDB):
- Fresh/stale cache hits served by Layer 1 never waste rate-limit budget or touch MongoDB.
- Protects origin CPU, RAM, and egress from abusive bots, scrapers, and floods.
- Uses bounded in-memory sliding-window buckets per real client IP (CF-Connecting-IP / X-Forwarded-For).
"""

import os
import time
import json
from collections import deque
from typing import Deque, Dict, Iterable, Optional, Tuple
from starlette.types import ASGIApp, Receive, Scope, Send

_RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").lower() in ("true", "1", "yes")
_WINDOW_SECONDS = max(10, int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60")))
_READ_LIMIT = max(10, int(os.getenv("RATE_LIMIT_READ_PER_MIN", "180")))
_WRITE_LIMIT = max(5, int(os.getenv("RATE_LIMIT_WRITE_PER_MIN", "60")))
_AUTH_LIMIT = max(5, int(os.getenv("RATE_LIMIT_AUTH_PER_MIN", "30")))
_MAX_TRACKED_KEYS = max(256, int(os.getenv("RATE_LIMIT_MAX_KEYS", "4096")))

_EXEMPT_PATHS = frozenset({
    "/",
    "/health",
    "/api/health",
    "/razorpay/webhook",
    "/api/razorpay/webhook",
    "/favicon.ico",
    "/robots.txt",
})

_AUTH_PREFIXES = (
    "/api/auth/",
    "/api/admin/auth/",
    "/api/judge/auth/",
    "/api/volunteer/auth/",
)


def _get_header(headers: Iterable[Tuple[bytes, bytes]], name: bytes) -> Optional[str]:
    target = name.lower()
    for k, v in headers:
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def _extract_client_ip(scope: Scope) -> str:
    headers = scope.get("headers", ())
    cf_ip = _get_header(headers, b"cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()[:64]
    xff = _get_header(headers, b"x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()[:64]
    real_ip = _get_header(headers, b"x-real-ip")
    if real_ip:
        return real_ip.strip()[:64]
    client = scope.get("client")
    if client and isinstance(client, (list, tuple)) and client[0]:
        return str(client[0])[:64]
    return "unknown"


class GlobalRateLimitMiddleware:
    """Sliding-window per-IP rate limiter protecting the API Gateway."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        enabled: Optional[bool] = None,
        window_seconds: Optional[int] = None,
        read_limit: Optional[int] = None,
        write_limit: Optional[int] = None,
        auth_limit: Optional[int] = None,
    ) -> None:
        self.app = app
        self.enabled = _RATE_LIMIT_ENABLED if enabled is None else enabled
        self.window = _WINDOW_SECONDS if window_seconds is None else window_seconds
        self.read_limit = _READ_LIMIT if read_limit is None else read_limit
        self.write_limit = _WRITE_LIMIT if write_limit is None else write_limit
        self.auth_limit = _AUTH_LIMIT if auth_limit is None else auth_limit
        self._buckets: Dict[str, Deque[float]] = {}
        self._last_prune = 0.0

    def reset(self) -> None:
        self._buckets.clear()
        self._last_prune = 0.0

    def _prune(self, now: float) -> None:
        if now - self._last_prune < self.window and len(self._buckets) < _MAX_TRACKED_KEYS:
            return
        cutoff = now - self.window
        dead_keys = []
        for k, dq in self._buckets.items():
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                dead_keys.append(k)
        for k in dead_keys:
            self._buckets.pop(k, None)
        if len(self._buckets) >= _MAX_TRACKED_KEYS:
            # Drop oldest-active keys first so memory stays strictly bounded
            drop_n = max(1, len(self._buckets) // 5)
            victims = sorted(
                self._buckets.items(),
                key=lambda kv: kv[1][-1] if kv[1] else 0.0,
            )[:drop_n]
            for k, _ in victims:
                self._buckets.pop(k, None)
        self._last_prune = now

    def _classify(self, method: str, path: str) -> Tuple[str, int]:
        if any(path.startswith(p) for p in _AUTH_PREFIXES):
            return "auth", self.auth_limit
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            return "write", self.write_limit
        return "read", self.read_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Allow unspoofable internal Layer 1 SWR background revalidation calls
        if scope.get("_uti_swr_refresh"):
            await self.app(scope, receive, send)
            return

        method = (scope.get("method") or "GET").upper()
        path = scope.get("path") or "/"
        if method == "OPTIONS" or path in _EXEMPT_PATHS or path.startswith("/api/realtime/stream"):
            await self.app(scope, receive, send)
            return

        ip = _extract_client_ip(scope)
        tier, limit = self._classify(method, path)
        key = f"{tier}:{ip}"

        now = time.monotonic()
        self._prune(now)
        cutoff = now - self.window

        dq = self._buckets.get(key)
        if dq is None:
            dq = deque()
            self._buckets[key] = dq
        while dq and dq[0] <= cutoff:
            dq.popleft()

        if len(dq) >= limit:
            retry_after = max(1, int(self.window - (now - dq[0])) + 1)
            body = json.dumps({
                "detail": "Too many requests. Please slow down and try again shortly.",
                "tier": tier,
                "retry_after_seconds": retry_after,
            }).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("latin-1")),
                    (b"retry-after", str(retry_after).encode("latin-1")),
                    (b"x-ratelimit-limit", str(limit).encode("latin-1")),
                    (b"x-ratelimit-remaining", b"0"),
                    (b"x-ratelimit-tier", tier.encode("latin-1")),
                ],
            })
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return

        dq.append(now)
        remaining = max(0, limit - len(dq))

        async def send_with_rl_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() not in (b"x-ratelimit-limit", b"x-ratelimit-remaining", b"x-ratelimit-tier")
                ]
                headers.append((b"x-ratelimit-limit", str(limit).encode("latin-1")))
                headers.append((b"x-ratelimit-remaining", str(remaining).encode("latin-1")))
                headers.append((b"x-ratelimit-tier", tier.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_rl_headers)
