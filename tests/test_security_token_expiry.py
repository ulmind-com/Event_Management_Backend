from datetime import timedelta
from app.core.config import _parse_expire_minutes, settings
from app.core.security import create_access_token, decode_token


def test_parse_expire_minutes_clamps_huge_and_invalid_values(monkeypatch):
    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", "999999999999999")
    assert _parse_expire_minutes("ACCESS_TOKEN_EXPIRE_MINUTES", 30) == 5_256_000

    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", "-5")
    assert _parse_expire_minutes("ACCESS_TOKEN_EXPIRE_MINUTES", 30) == 1

    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", "invalid")
    assert _parse_expire_minutes("ACCESS_TOKEN_EXPIRE_MINUTES", 30) == 30


def test_create_access_token_never_overflows_on_huge_minutes(monkeypatch):
    monkeypatch.setattr(settings, "ACCESS_TOKEN_EXPIRE_MINUTES", 10**12)
    tok = create_access_token({"sub": "ankitapathak6777899@gmail.com", "type": "user"})
    payload = decode_token(tok)
    assert payload is not None
    assert payload["sub"] == "ankitapathak6777899@gmail.com"

    tok2 = create_access_token({"sub": "user@test.com"}, expires_delta=timedelta(days=5_000_000))
    payload2 = decode_token(tok2)
    assert payload2 is not None
    assert payload2["sub"] == "user@test.com"
