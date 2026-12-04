"""Daily Kite login, per account. Exchange rules require a manual login once a day, so we never
automate the credentials/TOTP step. Flow: open login URL -> log in on Zerodha -> Kite redirects to
our private callback with request_token -> exchange it for an access token, encrypt, store.
Kite access tokens expire at 6:00 AM IST the next morning.

account_id=None means the default app configured in .env (KITE_API_KEY / KITE_API_SECRET)."""
from __future__ import annotations
import datetime as dt
from sqlalchemy import select
from . import settings
from .crypto import decrypt, encrypt
from .store import KiteAccount, KiteSession, Session, init_db

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def expiry_for(login_at: dt.datetime) -> dt.datetime:
    """Next 06:00 IST after login."""
    local = login_at.astimezone(IST)
    six = local.replace(hour=6, minute=0, second=0, microsecond=0)
    return six if local < six else six + dt.timedelta(days=1)


def credentials(account_id: int | None) -> tuple[str, str]:
    if account_id is None:
        return settings.KITE_API_KEY, settings.KITE_API_SECRET
    init_db()
    with Session() as s:
        a = s.get(KiteAccount, account_id)
    if not a:
        raise KeyError(f"Kite account {account_id} not found")
    return a.api_key, decrypt(a.api_secret_enc)


def client_for(account_id: int | None = None):
    from .client import raw_client
    return raw_client(credentials(account_id)[0])


def login_url(account_id: int | None = None, client=None) -> str:
    return (client or client_for(account_id)).login_url()


def complete_login(request_token: str, account_id: int | None = None, client=None,
                   now: dt.datetime | None = None) -> dict:
    k = client or client_for(account_id)
    sess = k.generate_session(request_token, api_secret=credentials(account_id)[1])
    now = now or dt.datetime.now(dt.timezone.utc)
    init_db()
    with Session() as s:
        if account_id is not None:
            acct = s.get(KiteAccount, account_id)
            if acct.kite_user_id and sess.get("user_id") and acct.kite_user_id != sess["user_id"]:
                raise PermissionError("This Zerodha login belongs to a different account than the one linked")
            acct.kite_user_id = sess.get("user_id")
        # store UTC: SQLite drops tz info, and naive values are read back as UTC
        s.add(KiteSession(account_id=account_id, user_id=sess.get("user_id", ""),
                          login_time=now.astimezone(dt.timezone.utc),
                          expires_at=expiry_for(now).astimezone(dt.timezone.utc),
                          token_encrypted=encrypt(sess["access_token"])))
        s.commit()
    return {"user_id": sess.get("user_id"), "expires_at": expiry_for(now)}


def data_account(account_id: int | None = None, now: dt.datetime | None = None) -> int | None:
    """Which login market-data jobs use when no account is named (scans, recommendations, lab, Autopilot
    quotes): the default app from .env.private if it has a session today, otherwise the admin's own linked
    Zerodha account. A named account is always used as is."""
    if account_id is not None or _latest_row(None, now) is not None:
        return account_id
    from .store import PrivateUser
    init_db()
    with Session() as s:
        admin = s.scalar(select(PrivateUser).where(PrivateUser.role == "admin").order_by(PrivateUser.id).limit(1))
        acct = s.scalar(select(KiteAccount).where(KiteAccount.owner_id == admin.id)) if admin else None
    if acct is not None and _latest_row(acct.id, now) is not None:
        return acct.id
    return None


def latest_session(account_id: int | None = None, now: dt.datetime | None = None) -> KiteSession | None:
    return _latest_row(data_account(account_id, now), now)


def _latest_row(account_id: int | None = None, now: dt.datetime | None = None) -> KiteSession | None:
    now = now or dt.datetime.now(dt.timezone.utc)
    init_db()
    with Session() as s:
        q = select(KiteSession).where(KiteSession.account_id.is_(None) if account_id is None
                                      else KiteSession.account_id == account_id)
        row = s.scalar(q.order_by(KiteSession.login_time.desc()).limit(1))
    if not row:
        return None
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=dt.timezone.utc)
    return row if exp > now else None


def current_token(account_id: int | None = None, now: dt.datetime | None = None) -> str | None:
    row = latest_session(account_id, now)
    return decrypt(row.token_encrypted) if row else None


def data_app(now: dt.datetime | None = None) -> dict:
    """The Kite app in kamao.env (KITE_API_KEY): the one market-data jobs prefer. Needs its own daily login when
    the admin's linked account uses a different app (e.g. a free Personal app for orders, a paid app for data)."""
    key = settings.KITE_API_KEY or ""
    row = _latest_row(None, now)
    info = {"configured": bool(key), "key_tail": key[-4:] if key else "", "logged_in": row is not None}
    if row is not None:
        info.update(user_id=row.user_id, expires_at=row.expires_at.replace(tzinfo=row.expires_at.tzinfo or dt.timezone.utc)
                    .astimezone(IST).strftime("%d %b %H:%M IST"))
    return info


def status(account_id: int | None = None, now: dt.datetime | None = None) -> dict:
    row = latest_session(account_id, now)
    if not row:
        return {"logged_in": False}
    return {"logged_in": True, "user_id": row.user_id,
            "expires_at": row.expires_at.replace(tzinfo=row.expires_at.tzinfo or dt.timezone.utc)
            .astimezone(IST).strftime("%d %b %H:%M IST")}


def logout(account_id: int | None = None, client=None):
    """Invalidate the token at Zerodha and drop it locally (exactly this account's; no fallback)."""
    row = _latest_row(account_id)
    token = decrypt(row.token_encrypted) if row else None
    if token:
        k = client or client_for(account_id)
        k.set_access_token(token)
        try:
            k.invalidate_access_token(token)
        except Exception as e:                       # token may already be expired at Zerodha
            import logging
            logging.getLogger("kite.auth").info("invalidate failed: %s", e)
    with Session() as s:
        q = s.query(KiteSession)
        q = q.filter(KiteSession.account_id.is_(None)) if account_id is None else \
            q.filter(KiteSession.account_id == account_id)
        q.delete()
        s.commit()
