"""Daily login. Exchange rules require a manual login once a day, so we never automate the
credentials/TOTP step. Flow: open login URL -> log in on Zerodha -> Kite redirects to our
private callback with request_token -> we exchange it for an access token, encrypt, store.
Kite access tokens expire at 6:00 AM IST the next morning."""
from __future__ import annotations
import datetime as dt
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from . import settings
from .store import KiteSession, Session, init_db

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _fernet() -> Fernet:
    if not settings.KITE_TOKEN_KEY:
        raise RuntimeError("KITE_TOKEN_KEY is not set (generate one; see .env.example)")
    return Fernet(settings.KITE_TOKEN_KEY.encode())


def expiry_for(login_at: dt.datetime) -> dt.datetime:
    """Next 06:00 IST after login."""
    local = login_at.astimezone(IST)
    six = local.replace(hour=6, minute=0, second=0, microsecond=0)
    return six if local < six else six + dt.timedelta(days=1)


def login_url(client=None) -> str:
    from .client import raw_client
    return (client or raw_client()).login_url()


def complete_login(request_token: str, client=None, now: dt.datetime | None = None) -> dict:
    from .client import raw_client
    k = client or raw_client()
    sess = k.generate_session(request_token, api_secret=settings.KITE_API_SECRET)
    now = now or dt.datetime.now(dt.timezone.utc)
    init_db()
    with Session() as s:
        # store UTC: SQLite drops tz info, and naive values are read back as UTC
        s.add(KiteSession(user_id=sess.get("user_id", ""), login_time=now.astimezone(dt.timezone.utc),
                          expires_at=expiry_for(now).astimezone(dt.timezone.utc),
                          token_encrypted=_fernet().encrypt(sess["access_token"].encode()).decode()))
        s.commit()
    return {"user_id": sess.get("user_id"), "expires_at": expiry_for(now)}


def latest_session(now: dt.datetime | None = None) -> KiteSession | None:
    now = now or dt.datetime.now(dt.timezone.utc)
    init_db()
    with Session() as s:
        row = s.scalar(select(KiteSession).order_by(KiteSession.login_time.desc()).limit(1))
    if not row:
        return None
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=dt.timezone.utc)
    return row if exp > now else None


def current_token(now: dt.datetime | None = None) -> str | None:
    row = latest_session(now)
    if not row:
        return None
    try:
        return _fernet().decrypt(row.token_encrypted.encode()).decode()
    except InvalidToken:
        return None


def status(now: dt.datetime | None = None) -> dict:
    row = latest_session(now)
    if not row:
        return {"logged_in": False}
    return {"logged_in": True, "user_id": row.user_id,
            "expires_at": row.expires_at.astimezone(IST).strftime("%d %b %H:%M IST")}


def logout(client=None):
    """Invalidate the token at Zerodha and drop it locally."""
    from .client import raw_client
    token = current_token()
    if token:
        k = client or raw_client()
        k.set_access_token(token)
        try:
            k.invalidate_access_token(token)
        except Exception:
            pass
    with Session() as s:
        s.query(KiteSession).delete()
        s.commit()
