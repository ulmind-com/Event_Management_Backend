from app.services.expiry_worker import ExpiryWorker
from app.services.notification_scheduler import NotificationSchedulerWorker
from fastapi import FastAPI, Request, BackgroundTasks, Header
from typing import Optional
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from app.core.config import settings
from app.core.http_cache import PublicCacheControlMiddleware, SafeGZipMiddleware
from app.core.rate_limiter import GlobalRateLimitMiddleware
from app.api.api import api_router
import asyncio
import logging
import os
import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

main_logger = logging.getLogger("eventora.main")

if settings.SENTRY_DSN:
    _is_dev = settings.SENTRY_ENVIRONMENT.lower() in ("dev", "development", "local")
    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.SENTRY_ENVIRONMENT,
        release=os.getenv("RENDER_GIT_COMMIT") or os.getenv("SENTRY_RELEASE"),
        data_collection={"user_info": True},
        traces_sample_rate=1.0 if _is_dev else float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.02")),
        profile_session_sample_rate=1.0 if _is_dev else float(os.getenv("SENTRY_PROFILES_SAMPLE_RATE", "0.0")),
        profile_lifecycle="trace",
        integrations=[
            StarletteIntegration(),
            FastApiIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
    )

# Rate limiter
limiter = Limiter(key_func=get_remote_address)

app = FastAPI(
    title=settings.PROJECT_NAME,
    description="Upgrade Talents India - Talent Management Platform API",
    version="2.0.0",
    docs_url="/docs" if settings.ENABLE_DOCS else None,
    redoc_url="/redoc" if settings.ENABLE_DOCS else None,
    openapi_url="/openapi.json" if settings.ENABLE_DOCS else None,
)

# Rate limit error handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

@app.exception_handler(Exception)
async def global_all_exception_handler(request: Request, exc: Exception):
    import traceback
    main_logger.error(f"Global unhandled error on {request.url}: {exc}\n{traceback.format_exc()}")
    if settings.SENTRY_DSN:
        sentry_sdk.capture_exception(exc)
    origin = request.headers.get("origin") or "*"
    response = JSONResponse(
        status_code=500,
        content={"detail": f"Server processing error: {str(exc)}"}
    )
    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Credentials"] = "true"
    response.headers["Access-Control-Allow-Methods"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "*"
    return response

# Layered API Architecture (outer -> inner execution order):
#   CORSMiddleware -> SafeGZipMiddleware
#     -> Layer 1: PublicCacheControlMiddleware (Stale-While-Revalidate + ETag/304 Cache)
#     -> Layer 2: GlobalRateLimitMiddleware (Sliding-Window IP Rate Limiter)
#     -> Layer 3: FastAPI API Gateway (Routers -> Bounded FastCache -> MongoDB)
app.add_middleware(GlobalRateLimitMiddleware)
app.add_middleware(PublicCacheControlMiddleware)
app.add_middleware(SafeGZipMiddleware, minimum_size=500)

# CORS Policy (Allowed for ALL Origins)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=".*", # This allows all origins even with credentials
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag", "X-Cache", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Tier", "Retry-After"],
)

app.include_router(api_router, prefix="/api")

from app.core.telemetry import setup_grafana_telemetry
setup_grafana_telemetry(
    app=app,
    otlp_endpoint=settings.GRAFANA_OTLP_ENDPOINT,
    otlp_auth_header=settings.GRAFANA_OTLP_AUTH_HEADER,
    service_name="uti-backend",
    environment=settings.SENTRY_ENVIRONMENT,
)

@app.get("/", tags=["root"])
def root():
    return {"message": "Upgrade Talents India API is running", "status": "ok"}

@app.get("/health", tags=["root"])
@app.get("/api/health", tags=["root"])
def health():
    return {"status": "ok"}

@app.post("/razorpay/webhook", status_code=200, tags=["razorpay-webhook"])
async def root_razorpay_webhook(
    request: Request,
    bg_tasks: BackgroundTasks,
    x_razorpay_signature: Optional[str] = Header(None)
):
    """
    Direct root Razorpay webhook endpoint: https://<domain>/razorpay/webhook
    """
    from app.api.routes.payments import handle_razorpay_booking_webhook
    return await handle_razorpay_booking_webhook(
        request=request,
        bg_tasks=bg_tasks,
        x_razorpay_signature=x_razorpay_signature
    )

@app.get("/razorpay/webhook", status_code=200, tags=["razorpay-webhook"])
async def root_razorpay_webhook_status():
    """
    Health check / ping endpoint for Razorpay webhook URL.
    """
    from app.api.routes.payments import razorpay_webhook_status
    return await razorpay_webhook_status()


_startup_warm_task: Optional[asyncio.Task] = None


async def _background_startup_warm_and_indexes():
    """Run remote cert fetches & MongoDB index ensures outside the blocking startup path."""
    try:
        from app.services.firebase_auth_service import init_firebase_admin, _get_google_public_certs
        init_firebase_admin()
        await _get_google_public_certs()
    except Exception as e:
        main_logger.warning(f"Startup Firebase/cert prewarm skipped: {e}")

    try:
        from app.core.db_indexes import init_core_database_indexes
        await init_core_database_indexes()
    except Exception as e:
        main_logger.warning(f"Startup core DB index init skipped: {e}")

    try:
        from app.core.notification_indexes import init_notification_indexes
        await init_notification_indexes()
    except Exception as e:
        main_logger.warning(f"Startup notification index init skipped: {e}")

    try:
        from app.core.kyc_indexes import init_kyc_indexes
        await init_kyc_indexes()
    except Exception as e:
        main_logger.warning(f"Startup KYC index init skipped: {e}")


@app.on_event("startup")
async def startup_event():
    global _startup_warm_task
    # Do not block Uvicorn readiness on remote HTTPS calls or index locks
    _startup_warm_task = asyncio.create_task(_background_startup_warm_and_indexes())

    # Start background coin expiry worker (runs periodically, fully idempotent)
    if settings.EXPIRY_WORKER_ENABLED:
        ExpiryWorker.start(
            interval_seconds=max(300, int(os.getenv("EXPIRY_WORKER_INTERVAL_SECONDS", "3600"))),
            initial_delay_seconds=settings.EXPIRY_WORKER_INITIAL_DELAY_SECONDS,
        )
    # Start background notification scheduler worker
    if settings.NOTIFICATION_SCHEDULER_ENABLED:
        NotificationSchedulerWorker.start(
            interval_seconds=max(60, settings.NOTIFICATION_SCHEDULER_INTERVAL_SECONDS),
            initial_delay_seconds=settings.NOTIFICATION_SCHEDULER_INITIAL_DELAY_SECONDS,
        )
    # Start automated payment reconciliation and crash recovery worker (default every 15 minutes)
    if settings.PAYMENT_RECONCILE_ENABLED:
        from app.services.payment_reconciliation import PaymentReconciliationService
        PaymentReconciliationService.start_worker(
            interval_seconds=max(120, int(os.getenv("PAYMENT_RECONCILE_INTERVAL_SECONDS", "900"))),
            initial_delay_seconds=settings.PAYMENT_RECONCILE_INITIAL_DELAY_SECONDS,
        )


@app.on_event("shutdown")
async def shutdown_event():
    if _startup_warm_task and not _startup_warm_task.done():
        _startup_warm_task.cancel()
    await ExpiryWorker.stop()
    await NotificationSchedulerWorker.stop()
    from app.services.payment_reconciliation import PaymentReconciliationService
    await PaymentReconciliationService.stop_worker()

