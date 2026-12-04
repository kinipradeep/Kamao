"""Kite client wrapper: per-endpoint rate limits, read-only guard, session loading."""
from __future__ import annotations
import threading
import time
from . import settings

# Kite Connect rate limits (requests/second): historical 3, quote/ltp/ohlc 1, everything else 10.
LIMITS = {"historical_data": 3, "quote": 1, "ltp": 1, "ohlc": 1,
          "place_order": 4, "modify_order": 4, "cancel_order": 4, "place_gtt": 4}   # well under 10 OPS
DEFAULT_LIMIT = 10
ORDER_METHODS = {"place_order", "modify_order", "cancel_order", "exit_order", "place_gtt", "modify_gtt",
                 "delete_gtt", "place_mf_order", "cancel_mf_order", "place_mf_sip", "modify_mf_sip",
                 "cancel_mf_sip", "convert_position", "place_autoslice_order"}


class OrdersDisabled(RuntimeError):
    pass


class NotLoggedIn(RuntimeError):
    pass


class _Throttle:
    def __init__(self):
        self.last: dict[str, float] = {}
        self.lock = threading.Lock()

    def wait(self, name: str):
        gap = 1.0 / LIMITS.get(name, DEFAULT_LIMIT) + 0.02
        with self.lock:
            delay = gap - (time.monotonic() - self.last.get(name, 0))
            if delay > 0:
                time.sleep(delay)
            self.last[name] = time.monotonic()


class SafeKite:
    """Wraps KiteConnect (or a fake in tests). Every call is throttled; order calls are
    refused unless KITE_ALLOW_ORDERS=1."""

    def __init__(self, kite, allow_orders: bool | None = None):
        self._kite = kite
        self._throttle = _Throttle()
        self._allow_orders = settings.KITE_ALLOW_ORDERS if allow_orders is None else allow_orders

    def __getattr__(self, name):
        attr = getattr(self._kite, name)
        if not callable(attr):
            return attr
        if name in ORDER_METHODS and not self._allow_orders:
            def refused(*a, **k):
                raise OrdersDisabled(f"{name} blocked: read-only mode (set KITE_ALLOW_ORDERS=1, static IP required)")
            return refused

        def call(*a, **k):
            self._throttle.wait(name)
            for attempt in range(3):
                try:
                    return attr(*a, **k)
                except Exception as e:                     # kiteconnect raises NetworkException etc.
                    if type(e).__name__ in ("NetworkException",) and attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    if type(e).__name__ == "TokenException":
                        raise NotLoggedIn("Kite session expired — log in again") from e
                    raise
        return call


def raw_client(api_key: str | None = None):
    from kiteconnect import KiteConnect
    key = api_key or settings.KITE_API_KEY
    if not key:
        raise RuntimeError("KITE_API_KEY is not set in .env.private")
    return KiteConnect(api_key=key)


def get_client(account_id: int | None = None, allow_orders: bool = False) -> SafeKite:
    """Authenticated client from today's stored session for that account.
    Orders need BOTH the global switch (KITE_ALLOW_ORDERS=1) and allow_orders=True from the caller,
    which the trading module passes only after its risk checks and the person's confirmation."""
    from .auth import client_for, current_token, data_account
    account_id = data_account(account_id)              # no account named: the default app, else the admin's own login
    token = current_token(account_id)
    if not token:
        raise NotLoggedIn("No valid Kite session today — open the private app and log in to Zerodha")
    k = client_for(account_id)
    k.set_access_token(token)
    return SafeKite(k, allow_orders=settings.KITE_ALLOW_ORDERS and allow_orders)
