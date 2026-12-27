import asyncio
import time
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app.core.cache import FastCache
from app.core.http_cache import (
    PublicCacheControlMiddleware,
    SafeGZipMiddleware,
    _swr_store,
    clear_swr_cache,
)
from app.core.rate_limiter import GlobalRateLimitMiddleware


def _build_layered_app(*, read_limit: int = 3, write_limit: int = 2, auth_limit: int = 2):
    state = {"hits": 0, "version": 1, "rl_mw": None}
    app = FastAPI()

    # Exact production order: Layer 1 (SWR Cache) -> Layer 2 (Rate Limiter) -> Layer 3 (API Gateway)
    app.add_middleware(
        GlobalRateLimitMiddleware,
        enabled=True,
        window_seconds=60,
        read_limit=read_limit,
        write_limit=write_limit,
        auth_limit=auth_limit,
    )
    app.add_middleware(PublicCacheControlMiddleware)
    app.add_middleware(SafeGZipMiddleware, minimum_size=500)
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=".*",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["ETag", "X-Cache", "X-RateLimit-Limit", "X-RateLimit-Remaining", "Retry-After"],
    )

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/v1/homepage")
    async def homepage():
        state["hits"] += 1
        return {"version": state["version"], "hits": state["hits"]}

    @app.get("/api/v1/competitions/{comp_id}/leaderboard")
    async def leaderboard(comp_id: str):
        state["hits"] += 1
        return {"comp_id": comp_id, "version": state["version"]}

    @app.post("/api/v1/items")
    async def create_item():
        return {"created": True}

    @app.post("/api/auth/login")
    async def login():
        return {"ok": True}

    return app, state


def test_layer1_cache_hit_skips_layer2_and_origin():
    clear_swr_cache()
    app, state = _build_layered_app(read_limit=2)
    client = TestClient(app)

    # First request: MISS -> goes through Layer 2 -> hits origin
    r1 = client.get("/api/v1/homepage")
    assert r1.status_code == 200
    assert r1.headers["x-cache"] == "MISS"
    assert r1.headers["x-ratelimit-remaining"] == "1"
    assert state["hits"] == 1

    # Next 5 requests: served from Layer 1 HIT — NEVER consume rate limit or hit origin!
    for _ in range(5):
        rn = client.get("/api/v1/homepage")
        assert rn.status_code == 200
        assert rn.headers["x-cache"] == "HIT"
        assert rn.json()["version"] == 1
    assert state["hits"] == 1


def test_layer1_swr_serves_stale_then_swaps_fresh_data():
    clear_swr_cache()
    app, state = _build_layered_app(read_limit=5)

    async def run():
        import httpx

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r1 = await ac.get("/api/v1/homepage")
            assert r1.status_code == 200
            assert r1.headers["x-cache"] == "MISS"
            assert r1.json()["version"] == 1

            # Age entry past fresh_ttl (15s) while staying inside stale_ttl (60s)
            _swr_store["/api/v1/homepage"].stored_at = time.monotonic() - 20.0
            state["version"] = 2

            # Request returns OLD data instantly (STALE) and triggers background refresh
            r2 = await ac.get("/api/v1/homepage")
            assert r2.status_code == 200
            assert r2.headers["x-cache"] == "STALE"
            assert r2.json()["version"] == 1

            # Yield briefly so background refresh task swaps in v2
            await asyncio.sleep(0.15)

            # Next request gets FRESH v2 data seamlessly from Layer 1 cache!
            r3 = await ac.get("/api/v1/homepage")
            assert r3.status_code == 200
            assert r3.headers["x-cache"] == "HIT"
            assert r3.json()["version"] == 2

    asyncio.run(run())


def test_fastcache_delete_invalidates_layer1_swr_entry():
    clear_swr_cache()
    app, state = _build_layered_app(read_limit=5)
    client = TestClient(app)

    cid = "6b2d241ec669eef4a56d0b5f"
    r1 = client.get(f"/api/v1/competitions/{cid}/leaderboard")
    assert r1.status_code == 200
    assert r1.headers["x-cache"] == "MISS"
    assert r1.json()["version"] == 1

    # Confirm cached
    r2 = client.get(f"/api/v1/competitions/{cid}/leaderboard")
    assert r2.headers["x-cache"] == "HIT"

    # Mutate version & invalidate via FastCache.delete (exact path used by vote/publish routes)
    state["version"] = 2
    FastCache.delete(f"pub_lb_{cid}")

    r3 = client.get(f"/api/v1/competitions/{cid}/leaderboard")
    assert r3.status_code == 200
    assert r3.headers["x-cache"] == "MISS"
    assert r3.json()["version"] == 2


def test_layer2_rate_limiter_enforces_429_and_exempts_health():
    clear_swr_cache()
    app, _ = _build_layered_app(read_limit=2, write_limit=2, auth_limit=2)
    client = TestClient(app)

    # Read tier (uncached via Authorization header): 2 allowed, 3rd -> 429
    hdr = {"Authorization": "Bearer tok"}
    assert client.get("/api/v1/homepage", headers=hdr).status_code == 200
    assert client.get("/api/v1/homepage", headers=hdr).status_code == 200
    r_rl = client.get("/api/v1/homepage", headers=hdr)
    assert r_rl.status_code == 429
    assert int(r_rl.headers["retry-after"]) >= 1
    assert r_rl.headers["x-ratelimit-remaining"] == "0"
    assert r_rl.headers["x-ratelimit-tier"] == "read"

    # Auth tier: 2 allowed, 3rd -> 429
    assert client.post("/api/auth/login").status_code == 200
    assert client.post("/api/auth/login").status_code == 200
    r_auth = client.post("/api/auth/login")
    assert r_auth.status_code == 429
    assert r_auth.headers["x-ratelimit-tier"] == "auth"

    # Write tier: 2 allowed, 3rd -> 429
    assert client.post("/api/v1/items").status_code == 200
    assert client.post("/api/v1/items").status_code == 200
    r_write = client.post("/api/v1/items")
    assert r_write.status_code == 429
    assert r_write.headers["x-ratelimit-tier"] == "write"

    # /health is always exempt
    for _ in range(10):
        assert client.get("/health").status_code == 200
