
import os
from dotenv import load_dotenv

load_dotenv()

def _parse_expire_minutes(env_name: str, default: int, max_minutes: int = 5_256_000) -> int:
    """Parse token TTL env var cleanly and clamp to at most 10 years to avoid datetime OverflowError."""
    raw = (os.getenv(env_name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return max(1, min(val, max_minutes))
    except (ValueError, OverflowError):
        return default


class Settings:
    # MongoDB
    MONGODB_URI = os.getenv("MONGODB_URI")

    # Cloudinary
    CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME")
    CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY")
    CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET")

    # Email (Resend)
    RESEND_API_KEY = os.getenv("RESEND_API_KEY")
    MAIL_ADDRESS = os.getenv("MAIL_ADDRESS")

    # JWT (Minimum 32 bytes required for HMAC-SHA256 per RFC 7518)
    SECRET_KEY = os.getenv(
        "SECRET_KEY",
        "uti_prod_secret_key_6901085843_eventora_secure_random_jwt_hash_2026_xyz"
    )
    ALGORITHM = os.getenv("ALGORITHM", "HS256")
    ACCESS_TOKEN_EXPIRE_MINUTES = _parse_expire_minutes("ACCESS_TOKEN_EXPIRE_MINUTES", 30)
    ADMIN_TOKEN_EXPIRE_MINUTES = _parse_expire_minutes("ADMIN_TOKEN_EXPIRE_MINUTES", 60)

    # Super Admin (from .env only — never hardcode)
    SUPER_ADMIN_EMAIL = os.getenv("SUPER_ADMIN_EMAIL")
    SUPER_ADMIN_PASSWORD = os.getenv("SUPER_ADMIN_PASSWORD")

    # CORS
    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "*")

    # WebAuthn — fingerprint / passkey sign-in for the admin panel and the
    # public website. WEBAUTHN_ORIGINS is a comma-separated allowlist of exact
    # origins either front end is served from; the rp_id is derived per request
    # from the Origin host, so one backend serves production and localhost
    # without redeploys. A passkey is bound to the rp_id it was created under,
    # so the admin panel and the website keep separate passkeys by construction.
    WEBAUTHN_RP_NAME = os.getenv("WEBAUTHN_RP_NAME", "Upgrade Talents India Admin")
    WEBAUTHN_USER_RP_NAME = os.getenv("WEBAUTHN_USER_RP_NAME", "Upgrade Talents India")
    WEBAUTHN_ORIGINS = os.getenv(
        "WEBAUTHN_ORIGINS",
        "https://upgrade-talents-admin.vercel.app,"
        "https://upgrade-talents-india-frontend.vercel.app,"
        "http://localhost:3001,http://localhost:3000",
    )

    # Razorpay & Payment Gateway Configuration (from .env only - never hardcode)
    RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
    RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
    PAYMENT_GATEWAY_PROVIDER = os.getenv("PAYMENT_GATEWAY_PROVIDER", "RAZORPAY")
    PAYMENT_PROVIDER = os.getenv("PAYMENT_PROVIDER", "RAZORPAY")
    MERCHANDISE_PAYMENT_PROVIDER = os.getenv("MERCHANDISE_PAYMENT_PROVIDER", "RAZORPAY")
    PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET")
    RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET") or os.getenv("PAYMENT_WEBHOOK_SECRET")

    # Project
    FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "event-management-4fe6f")
    PROJECT_NAME = "Upgrade Talents India API"

    # Notification System Configuration
    NOTIFICATIONS_ENABLED = os.getenv("NOTIFICATIONS_ENABLED", "true").lower() in ("true", "1", "yes")
    NOTIFICATION_WEBSOCKET_ENABLED = os.getenv("NOTIFICATION_WEBSOCKET_ENABLED", "true").lower() in ("true", "1", "yes")
    NOTIFICATION_SCHEDULER_ENABLED = os.getenv("NOTIFICATION_SCHEDULER_ENABLED", "true").lower() in ("true", "1", "yes")
    NOTIFICATION_MAX_RETRIES = int(os.getenv("NOTIFICATION_MAX_RETRIES", "3"))
    NOTIFICATION_BATCH_SIZE = int(os.getenv("NOTIFICATION_BATCH_SIZE", "100"))
    NOTIFICATION_SCHEDULER_INTERVAL_SECONDS = int(os.getenv("NOTIFICATION_SCHEDULER_INTERVAL_SECONDS", "300"))

    # Push Providers (FCM / APNs)
    PUSH_PROVIDER = os.getenv("PUSH_PROVIDER", "FCM")
    FCM_CREDENTIALS_PATH = os.getenv("FCM_CREDENTIALS_PATH", "firebase_service_account.json")

    # Web Push
    WEB_PUSH_ENABLED = os.getenv("WEB_PUSH_ENABLED", "false").lower() in ("true", "1", "yes")
    WEB_PUSH_VAPID_PUBLIC_KEY = os.getenv("WEB_PUSH_VAPID_PUBLIC_KEY", "")
    WEB_PUSH_VAPID_PRIVATE_KEY = os.getenv("WEB_PUSH_VAPID_PRIVATE_KEY", "")
    WEB_PUSH_SUBJECT = os.getenv("WEB_PUSH_SUBJECT", "mailto:noreply@upgradetalentsindia.in")

    # Aadhaar KYC Hashing
    AADHAAR_HASH_SALT = os.getenv("AADHAAR_HASH_SALT", "eventora_kyc_salt_v1_production")
    TESSERACT_CMD = os.getenv("TESSERACT_CMD", "")

    # Sentry Error, Tracing, Logs & Profiling (disabled unless explicitly configured via env)
    SENTRY_DSN = os.getenv("SENTRY_DSN", "")
    SENTRY_ENVIRONMENT = os.getenv("SENTRY_ENVIRONMENT", os.getenv("ENVIRONMENT", "production"))

    # Grafana Cloud OpenTelemetry (OTLP/HTTP -> Render APM Dashboard)
    GRAFANA_OTLP_ENDPOINT = os.getenv("GRAFANA_OTLP_ENDPOINT", "")
    GRAFANA_OTLP_AUTH_HEADER = os.getenv("GRAFANA_OTLP_AUTH_HEADER", "")

    # Background worker toggles & startup delays (prevents DB/API spikes on restart)
    EXPIRY_WORKER_ENABLED = os.getenv("EXPIRY_WORKER_ENABLED", "true").lower() in ("true", "1", "yes")
    EXPIRY_WORKER_INITIAL_DELAY_SECONDS = max(0, int(os.getenv("EXPIRY_WORKER_INITIAL_DELAY_SECONDS", "120")))
    NOTIFICATION_SCHEDULER_INITIAL_DELAY_SECONDS = max(0, int(os.getenv("NOTIFICATION_SCHEDULER_INITIAL_DELAY_SECONDS", "60")))
    PAYMENT_RECONCILE_ENABLED = os.getenv("PAYMENT_RECONCILE_ENABLED", "true").lower() in ("true", "1", "yes")
    PAYMENT_RECONCILE_INITIAL_DELAY_SECONDS = max(0, int(os.getenv("PAYMENT_RECONCILE_INITIAL_DELAY_SECONDS", "180")))

    # OpenAPI / Swagger UI (disabled in production by default to stop 1.1 MB bot crawls)
    _DEFAULT_ENABLE_DOCS = "false" if (
        os.getenv("ENVIRONMENT", "").lower() in ("production", "prod")
        or os.getenv("RENDER", "") != ""
    ) else "true"
    ENABLE_DOCS = os.getenv("ENABLE_DOCS", _DEFAULT_ENABLE_DOCS).lower() in ("true", "1", "yes")

settings = Settings()

