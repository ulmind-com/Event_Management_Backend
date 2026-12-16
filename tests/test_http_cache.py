from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.core.http_cache import PublicCacheControlMiddleware, SafeGZipMiddleware


def _build_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(PublicCacheControlMiddleware)
    test_app.add_middleware(SafeGZipMiddleware, minimum_size=500)
    test_app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=".*",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["ETag"],
    )

    @test_app.get("/api/v1/homepage")
    async def homepage():
        return {"items": ["x" * 800]}

    @test_app.get("/api/v1/live/feed")
    async def live_feed():
        return {"live": True}

    @test_app.get("/api/v1/users/me/home/live-voting")
    async def user_live_voting():
        return {"user": "me"}

    @test_app.get("/api/activities/events/1/booked-seats")
    async def booked_seats():
        return {"seats": ["A1"]}

    @test_app.get("/api/realtime/stream")
    async def sse_stream():
        async def gen():
            yield "event: connected\ndata: {}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    return test_app


def test_public_homepage_cache_etag_304_and_gzip():
    client = TestClient(_build_test_app())
    r1 = client.get(
        "/api/v1/homepage",
        headers={"Origin": "https://upgradetalentsindia.in", "Accept-Encoding": "gzip"},
    )
    assert r1.status_code == 200
    assert r1.headers["cache-control"] == "public, max-age=15, s-maxage=30, stale-while-revalidate=60"
    assert r1.headers["content-encoding"] == "gzip"
    assert "etag" in r1.headers
    assert r1.headers.get("access-control-allow-origin") == "https://upgradetalentsindia.in"

    etag = r1.headers["etag"]
    r2 = client.get(
        "/api/v1/homepage",
        headers={"Origin": "https://upgradetalentsindia.in", "If-None-Match": etag},
    )
    assert r2.status_code == 304
    assert r2.content == b""
    assert r2.headers["etag"] == etag
    assert r2.headers.get("access-control-allow-origin") == "https://upgradetalentsindia.in"


def test_live_route_uses_short_cache_ttl():
    client = TestClient(_build_test_app())
    r = client.get("/api/v1/live/feed")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "public, max-age=3, s-maxage=5, stale-while-revalidate=10"
    assert "etag" in r.headers


def test_private_authenticated_and_booking_routes_bypass_public_cache():
    client = TestClient(_build_test_app())

    r_auth = client.get("/api/v1/homepage", headers={"Authorization": "Bearer secret"})
    assert r_auth.status_code == 200
    assert "etag" not in r_auth.headers
    assert "cache-control" not in r_auth.headers

    r_me = client.get("/api/v1/users/me/home/live-voting")
    assert r_me.status_code == 200
    assert "etag" not in r_me.headers
    assert "cache-control" not in r_me.headers

    r_seats = client.get("/api/activities/events/1/booked-seats")
    assert r_seats.status_code == 200
    assert "etag" not in r_seats.headers
    assert "cache-control" not in r_seats.headers


def test_sse_stream_bypasses_gzip():
    client = TestClient(_build_test_app())
    r = client.get("/api/realtime/stream", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert "content-encoding" not in r.headers
    assert "event: connected" in r.text


def test_main_app_imports_cleanly():
    from app.main import app as main_app
    assert main_app is not None
