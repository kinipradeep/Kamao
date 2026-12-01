"""Encryption at rest for Kite tokens, API secrets and TOTP secrets (Fernet, KITE_TOKEN_KEY)."""
from cryptography.fernet import Fernet, InvalidToken
from . import settings


def _f() -> Fernet:
    if not settings.KITE_TOKEN_KEY:
        raise RuntimeError("KITE_TOKEN_KEY is not set (generate one; see .env.private.example)")
    return Fernet(settings.KITE_TOKEN_KEY.encode())


def encrypt(value: str) -> str:
    return _f().encrypt(value.encode()).decode()


def decrypt(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _f().decrypt(token.encode()).decode()
    except InvalidToken:
        return None
