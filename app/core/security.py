from datetime import datetime, timedelta, timezone
import warnings
import bcrypt
import jwt
from app.core.config import settings

# Suppress PyJWT warning for existing deployments where SECRET_KEY may be < 32 bytes
if hasattr(jwt, "InsecureKeyLengthWarning"):
    warnings.filterwarnings("ignore", category=jwt.InsecureKeyLengthWarning)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))
    except Exception:
        return False

def get_password_hash(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')

MAX_TOKEN_LIFETIME = timedelta(days=3650)


def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta is not None:
        effective_delta = min(max(expires_delta, timedelta(minutes=1)), MAX_TOKEN_LIFETIME)
        expire = now + effective_delta
    else:
        try:
            raw_minutes = int(settings.ACCESS_TOKEN_EXPIRE_MINUTES)
            clamped_minutes = max(1, min(raw_minutes, 5_256_000))
            expire = now + timedelta(minutes=clamped_minutes)
        except (ValueError, TypeError, OverflowError):
            expire = now + MAX_TOKEN_LIFETIME
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    return encoded_jwt

def decode_token(token: str) -> dict | None:
    """Decode and validate a JWT token. Returns payload dict or None."""
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None
