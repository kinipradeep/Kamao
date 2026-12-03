"""Kite Connect postback (order status webhook) receiver.

Zerodha POSTs a JSON body to the app's postback URL whenever an order placed through that app changes
status. It carries checksum = SHA-256(order_id + order_timestamp + api_secret), so we accept it only if
the checksum matches the API secret of an account that belongs to the Zerodha user in the payload.
Nothing else from the body is trusted; we only record it against that account."""
from __future__ import annotations
import hashlib
import hmac
from sqlalchemy import select
from . import settings
from .crypto import decrypt
from .store import KiteAccount, KiteSession, OrderUpdate, Session, init_db

MAX_BYTES = 64 * 1024


def checksum(order_id: str, order_timestamp: str, api_secret: str) -> str:
    return hashlib.sha256((order_id + order_timestamp + api_secret).encode()).hexdigest()


def _candidates(kite_user_id: str) -> list[tuple[int | None, str]]:
    """(account_id, api_secret) for every app that belongs to this Zerodha user."""
    out = []
    with Session() as s:
        for a in s.scalars(select(KiteAccount).where(KiteAccount.kite_user_id == kite_user_id)):
            out.append((a.id, decrypt(a.api_secret_enc)))
        if settings.KITE_API_SECRET and s.scalar(select(KiteSession.id).where(
                KiteSession.account_id.is_(None), KiteSession.user_id == kite_user_id).limit(1)):
            out.append((None, settings.KITE_API_SECRET))
    return out


def _s(v, n: int) -> str:
    return str(v if v is not None else "")[:n]


def _num(v, kind):
    try:
        return kind(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def record(data: dict) -> bool:
    """Verify and store one postback. Returns False if it can't be attributed (bad or missing checksum)."""
    if not isinstance(data, dict):
        return False
    order_id, ts, user = _s(data.get("order_id"), 64), _s(data.get("order_timestamp"), 32), _s(data.get("user_id"), 32)
    given = _s(data.get("checksum"), 128).lower()
    if not (order_id and ts and user and given):
        return False
    init_db()
    for acct_id, secret in _candidates(user):
        if secret and hmac.compare_digest(checksum(order_id, ts, secret), given):
            break
    else:
        return False
    status = _s(data.get("status"), 32)
    filled = _num(data.get("filled_quantity"), int)
    with Session() as s:
        dup = s.scalar(select(OrderUpdate.id).where(OrderUpdate.order_id == order_id, OrderUpdate.status == status,
                                                    OrderUpdate.order_timestamp == ts,
                                                    OrderUpdate.filled_quantity.is_(None) if filled is None
                                                    else OrderUpdate.filled_quantity == filled).limit(1))
        if dup:
            return True                                    # Zerodha retries; keep one row per state
        s.add(OrderUpdate(account_id=acct_id, kite_user_id=user, order_id=order_id, order_timestamp=ts, status=status,
                          tradingsymbol=_s(data.get("tradingsymbol"), 64) or None,
                          transaction_type=_s(data.get("transaction_type"), 8) or None,
                          quantity=_num(data.get("quantity"), int), filled_quantity=filled,
                          average_price=_num(data.get("average_price"), float),
                          status_message=_s(data.get("status_message"), 255) or None,
                          payload={k: v for k, v in data.items() if k != "checksum"}))
        s.commit()
    return True
