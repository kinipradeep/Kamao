"""Security primitives: passwords, throttling, TOTP MFA, recovery codes, URL/SSRF guards."""
from __future__ import annotations
import base64
import datetime as dt
import hashlib
import hmac
import io
import ipaddress
import secrets
import socket
from urllib.parse import urlparse
import bcrypt
import pyotp
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, select
from . import settings
from .db import AuthAttempt, Session

# ------------------------------------------------------------------ passwords
_DUMMY_HASH = bcrypt.hashpw(b"timing-equaliser", bcrypt.gensalt()).decode()
MAX_PASSWORD_BYTES = 72          # bcrypt's hard limit; bcrypt>=5 raises beyond it


def password_problem(pw: str) -> str | None:
    if len(pw) < 10:
        return "Use at least 10 characters for your password."
    if len(pw.encode()) > MAX_PASSWORD_BYTES:
        return "Use at most 72 bytes (about 64 characters) for your password."
    return None


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(pw: str, hashed: str | None) -> bool:
    """Constant-ish time whether or not the user exists (always runs one bcrypt check)."""
    pwb = pw.encode()
    too_long = len(pwb) > MAX_PASSWORD_BYTES
    ok = bcrypt.checkpw(pwb[:MAX_PASSWORD_BYTES], (hashed if hashed and not too_long else _DUMMY_HASH).encode())
    return ok and hashed is not None and not too_long


# ------------------------------------------------------------------ throttling (shared across workers via DB)
def throttle_hit(key: str, limit: int, window_s: int) -> bool:
    """Record an attempt; return True if the key is over its limit."""
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(seconds=window_s)
    with Session() as s:
        s.execute(delete(AuthAttempt).where(AuthAttempt.at < now - dt.timedelta(days=1)))
        n = s.scalar(select(func.count(AuthAttempt.id)).where(AuthAttempt.key == key, AuthAttempt.at >= since)) or 0
        s.add(AuthAttempt(key=key, at=now))
        s.commit()
    return n >= limit


def throttle_clear(key: str):
    with Session() as s:
        s.execute(delete(AuthAttempt).where(AuthAttempt.key == key))
        s.commit()


def same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a), str(b))


# ------------------------------------------------------------------ TOTP MFA
def _fernet() -> Fernet:
    if settings.MFA_KEY:
        return Fernet(settings.MFA_KEY.encode())
    # dev fallback: derive from SECRET_KEY (prod refuses to start without MFA_KEY)
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("mfa:" + settings.SECRET_KEY).encode()).digest()))


def new_totp_secret() -> str:
    return pyotp.random_base32()


def encrypt_secret(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def decrypt_secret(token: str | None) -> str | None:
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return None


def provisioning_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=settings.SITE_NAME)


def qr_svg_data_uri(text: str) -> str:
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=5, border=2)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def verify_totp(secret: str, code: str, last_step: int | None) -> int | None:
    """Return the matched time-step if valid and not replayed, else None (±1 step drift)."""
    code = "".join(ch for ch in code if ch.isdigit())
    if len(code) != 6:
        return None
    totp = pyotp.TOTP(secret)
    now_step = int(dt.datetime.now(dt.timezone.utc).timestamp()) // 30
    for step in (now_step - 1, now_step, now_step + 1):
        if hmac.compare_digest(totp.generate_otp(step), code):
            if last_step is not None and step <= last_step:
                return None                      # replay of an already-used code
            return step
    return None


def new_recovery_codes(n: int = 10) -> tuple[list[str], list[str]]:
    codes = ["-".join(secrets.token_hex(3) for _ in range(3)) for _ in range(n)]     # e.g. 3fa2c1-9b0e44-...
    return codes, [_hash_code(c) for c in codes]


def _hash_code(code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), code.strip().lower().encode(), hashlib.sha256).hexdigest()


def use_recovery_code(code: str, hashes: list[str]) -> list[str] | None:
    """If code matches, return the remaining hashes (code consumed); else None."""
    h = _hash_code(code)
    for stored in hashes or []:
        if hmac.compare_digest(stored, h):
            return [x for x in hashes if x != stored]
    return None


# ------------------------------------------------------------------ URL safety
def safe_url(url: str | None) -> str | None:
    """Only http(s) links are rendered (blocks javascript:, data:, etc. from scraped data)."""
    if not url:
        return None
    p = urlparse(url.strip())
    return url.strip() if p.scheme in ("http", "https") and p.netloc else None


def safe_next(path: str | None, default: str = "/") -> str:
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return default


def is_public_host(host: str) -> bool:
    """SSRF guard: resolve and refuse private, loopback, link-local (cloud metadata), reserved."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast \
                or ip.is_unspecified:
            return False
    return True
