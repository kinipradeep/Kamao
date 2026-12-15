"""Dhan (DhanHQ v2) for trading the owner's Dhan account. Prices and candles still come from Zerodha (Kite):
Dhan's trading API is free, its data API is a paid add-on we don't need.

Login (exchange rules: a person logs in once a day, never automated): Dhan Web -> Profile -> "Access DhanHQ
APIs" -> API key mode, redirect URL = <PRIVATE_PUBLIC_URL>/dhan/callback. Kamao asks Dhan for a consent id
with the API key + secret, sends you to Dhan's login page, Dhan redirects back with tokenId, and Kamao swaps
it for an access token (valid 24 hours), stored encrypted. Kamao never sees or stores your PIN or TOTP.

Orders need the server's static IP whitelisted on Dhan (Profile -> Access DhanHQ APIs -> Static IP), the
same IP Zerodha uses, plus DHAN_ALLOW_ORDERS=1 and trading switched on for the account.

DhanKite gives trading.py and the Autopilot the same calls they use with Kite:
  place_order / cancel_order / order_history      -> /orders
  place_gtt / get_gtt / delete_gtt                -> Forever orders (single, or OCO target + stop)
  margins / order_margins                         -> /fundlimit, /margincalculator
  holdings / positions                            -> /holdings, /positions
  quote / ltp                                     -> delegated to the Zerodha (Kite) data client
"""
from __future__ import annotations
import csv
import datetime as dt
import io
import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import requests
from sqlalchemy import select

from .kite import settings as ks
from .kite.crypto import decrypt, encrypt

log = logging.getLogger("dhan")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
API = os.getenv("DHAN_API_BASE", "https://api.dhan.co/v2").rstrip("/")     # sandbox: https://sandbox.dhan.co/v2
AUTH = os.getenv("DHAN_AUTH_BASE", "https://auth.dhan.co").rstrip("/")
ALLOW_ORDERS = os.getenv("DHAN_ALLOW_ORDERS", "0") == "1"
SCRIP_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
TIMEOUT = 15
ORDER_GAP_S = 0.25                                       # <= 4 orders/second, well under Dhan's 10 and SEBI's 10
IPV4_ONLY = os.getenv("DHAN_IPV4_ONLY", "1") == "1"
IP_HELP = ("Dhan refused the order because it came from an IP address that isn't whitelisted for this account "
           "(DH-905). On Dhan Web > DhanHQ Trading APIs, the static IP must be this server's public IPv4 "
           "(on the server: curl -4 ifconfig.me). Kamao sends Dhan calls over IPv4 only.")


class _IPv4Adapter(requests.adapters.HTTPAdapter):
    """Dhan checks the caller's IP against the whitelisted static IP. A server with IPv6 would otherwise reach
    api.dhan.co over IPv6 and be refused (DH-905), so Dhan calls are pinned to IPv4."""

    _lock = threading.Lock()

    def send(self, request, *a, **kw):
        import socket
        import urllib3.util.connection as uc
        with self._lock:                               # Dhan calls are few and paced; serialising them is fine
            orig = uc.allowed_gai_family
            uc.allowed_gai_family = lambda: socket.AF_INET
            try:
                return super().send(request, *a, **kw)
            finally:
                uc.allowed_gai_family = orig


def _session() -> requests.Session:
    s = requests.Session()
    if IPV4_ONLY:
        s.mount("https://", _IPv4Adapter())
    return s

# Kite -> Dhan vocab
PRODUCT = {"CNC": "CNC", "MIS": "INTRADAY", "NRML": "MARGIN"}
ORDER_TYPE = {"LIMIT": "LIMIT", "MARKET": "MARKET", "SL": "STOP_LOSS", "SL-M": "STOP_LOSS_MARKET"}
SEGMENT = {"NSE": "NSE_EQ", "BSE": "BSE_EQ"}
# Dhan -> Kite order status
STATUS = {"TRADED": "COMPLETE", "REJECTED": "REJECTED", "CANCELLED": "CANCELLED", "EXPIRED": "CANCELLED",
          "PENDING": "OPEN", "TRANSIT": "OPEN", "PART_TRADED": "OPEN", "TRIGGERED": "OPEN", "CONFIRM": "OPEN"}


class DhanError(RuntimeError):
    pass


class NotLoggedIn(RuntimeError):
    pass


class OrdersDisabled(RuntimeError):
    pass


# ------------------------------------------------------------------ security ids
_SCRIP: dict[tuple[str, str], str] = {}
_SCRIP_LOCK = threading.Lock()


def _scrip_file() -> Path:
    return ks.PRIVATE_DIR / "dhan_scrip_master.csv"


def parse_scrip_master(text: str) -> dict[tuple[str, str], str]:
    """{(exchange, trading symbol): security id} for cash-market equities. Accepts the compact (SEM_*) and the
    detailed CSV layouts."""
    rows = csv.DictReader(io.StringIO(text))
    out = {}
    for r in rows:
        exch = (r.get("SEM_EXM_EXCH_ID") or r.get("EXCH_ID") or "").strip().upper()
        seg = (r.get("SEM_SEGMENT") or r.get("SEGMENT") or "").strip().upper()
        sym = (r.get("SEM_TRADING_SYMBOL") or r.get("SYMBOL_NAME") or r.get("UNDERLYING_SYMBOL") or "").strip().upper()
        sid = (r.get("SEM_SMST_SECURITY_ID") or r.get("SECURITY_ID") or "").strip()
        inst = (r.get("SEM_INSTRUMENT_NAME") or r.get("INSTRUMENT") or "").strip().upper()
        if exch in ("NSE", "BSE") and seg == "E" and sym and sid and inst in ("EQUITY", ""):
            out.setdefault((exch, sym), sid)
    return out


def security_id(symbol: str, exchange: str = "NSE") -> str:
    """Dhan security id for an NSE/BSE symbol (scrip master cached on disk, refreshed daily)."""
    with _SCRIP_LOCK:
        if not _SCRIP:
            f = _scrip_file()
            fresh = f.exists() and time.time() - f.stat().st_mtime < 20 * 3600
            if not fresh:
                try:
                    r = requests.get(SCRIP_URL, timeout=60)
                    r.raise_for_status()
                    f.write_bytes(r.content)
                except Exception as e:
                    if not f.exists():
                        raise DhanError(f"Couldn't download Dhan's instrument list: {e}") from e
                    log.warning("using old Dhan scrip master: %s", e)
            _SCRIP.update(parse_scrip_master(f.read_text(encoding="utf-8", errors="replace")))
    sid = _SCRIP.get((exchange.upper(), symbol.upper()))
    if not sid:
        raise DhanError(f"{exchange}:{symbol} isn't in Dhan's instrument list")
    return sid


# ------------------------------------------------------------------ HTTP
class DhanHTTP:
    def __init__(self, client_id: str, access_token: str, session=None):
        self.client_id = client_id
        self.s = session or _session()
        self.s.headers.update({"access-token": access_token, "client-id": client_id,
                               "Content-Type": "application/json", "Accept": "application/json"})
        self._last_order = 0.0
        self._lock = threading.Lock()

    def call(self, method: str, path: str, body: dict | None = None, order: bool = False):
        if order:                                       # pace order calls
            with self._lock:
                wait = ORDER_GAP_S - (time.monotonic() - self._last_order)
                if wait > 0:
                    time.sleep(wait)
                self._last_order = time.monotonic()
        if body is not None:
            body = {"dhanClientId": self.client_id, **body}
        r = self.s.request(method, API + path, json=body, timeout=TIMEOUT)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {"errorMessage": r.text[:200]}
        if r.status_code == 401 or (isinstance(data, dict) and data.get("errorCode") in ("DH-901", "DH-902")):
            raise NotLoggedIn("Dhan session expired - log in to Dhan again")
        if r.status_code >= 300:
            msg = data.get("errorMessage") or data.get("remarks") or r.text[:200] if isinstance(data, dict) else r.text[:200]
            code = data.get("errorCode", r.status_code) if isinstance(data, dict) else r.status_code
            if code == "DH-905" and "ip" in str(msg).lower():
                raise DhanError(f"Dhan {code}: {msg}. {IP_HELP}")
            raise DhanError(f"Dhan {code}: {msg}")
        return data


def _one(data):
    return data[0] if isinstance(data, list) and data else data


# ------------------------------------------------------------------ Kite-shaped client
class DhanKite:
    """What trading.py and the Autopilot call, mapped to DhanHQ v2. Quotes come from `data` (a Kite client)."""

    broker = "dhan"

    def __init__(self, http: DhanHTTP, data=None, allow_orders: bool = False):
        self.http, self.data, self.allow_orders = http, data, allow_orders

    # ---- prices: Zerodha
    def quote(self, keys):
        if self.data is None:
            raise DhanError("Prices come from Zerodha: log in to Zerodha today as well")
        return self.data.quote(keys)

    def ltp(self, keys):
        if self.data is None:
            raise DhanError("Prices come from Zerodha: log in to Zerodha today as well")
        return self.data.ltp(keys)

    # ---- orders
    def _guard(self, what: str):
        if not self.allow_orders:
            raise OrdersDisabled(f"{what} blocked: Dhan orders are off (DHAN_ALLOW_ORDERS=1 and static IP needed)")

    def place_order(self, variety="regular", exchange="NSE", tradingsymbol="", transaction_type="BUY", quantity=0,
                    product="CNC", order_type="LIMIT", price=None, trigger_price=None, validity="DAY", tag=None,
                    market_protection=None, **_):
        self._guard("place_order")
        body = {"transactionType": transaction_type.upper(), "exchangeSegment": SEGMENT[exchange.upper()],
                "productType": PRODUCT[product.upper()], "orderType": ORDER_TYPE[order_type.upper()],
                "validity": validity.upper(), "securityId": security_id(tradingsymbol, exchange),
                "quantity": int(quantity), "disclosedQuantity": 0, "price": float(price or 0),
                "triggerPrice": float(trigger_price or 0), "afterMarketOrder": variety == "amo"}
        if variety == "amo":
            body["amoTime"] = "OPEN"
        if tag:
            body["correlationId"] = str(tag)[:25]
        res = self.http.call("POST", "/orders", body, order=True)
        oid = (res or {}).get("orderId")
        if not oid:
            raise DhanError(f"Dhan didn't return an order id: {res}")
        return str(oid)

    def cancel_order(self, variety="regular", order_id=None, **_):
        self._guard("cancel_order")
        return self.http.call("DELETE", f"/orders/{order_id}", order=True)

    def modify_order(self, variety="regular", order_id=None, order_type="SL", quantity=0, price=None,
                     trigger_price=None, validity="DAY", **_):
        """Move a pending order (used to trail a stop-loss). Dhan: PUT /orders/{id}."""
        self._guard("modify_order")
        body = {"orderId": str(order_id), "orderType": ORDER_TYPE[order_type.upper()], "legName": "ENTRY_LEG",
                "quantity": int(quantity), "price": float(price or 0), "disclosedQuantity": 0,
                "triggerPrice": float(trigger_price or 0), "validity": validity.upper()}
        return self.http.call("PUT", f"/orders/{order_id}", body, order=True)

    def order_history(self, order_id):
        """Kite shape: a list whose last element has status / average_price / filled_quantity / status_message."""
        o = _one(self.http.call("GET", f"/orders/{order_id}")) or {}
        return [{"order_id": str(order_id), "status": STATUS.get((o.get("orderStatus") or "").upper(),
                                                                (o.get("orderStatus") or "").upper()),
                 "average_price": o.get("averageTradedPrice") or o.get("price"),
                 "filled_quantity": o.get("filledQty"), "status_message": o.get("omsErrorDescription")}]

    def orders(self):
        return self.http.call("GET", "/orders") or []

    # ---- GTT = Forever orders
    def place_gtt(self, trigger_type="single", tradingsymbol="", exchange="NSE", trigger_values=(), last_price=None,
                  orders=()):
        """Kite GTT -> Dhan Forever order. single: one SELL stop. two-leg (Kite order: [stop, target]) -> OCO with
        the target as the main leg and the stop as the second leg."""
        self._guard("place_gtt")
        legs = list(orders)
        sid = security_id(tradingsymbol, exchange)
        first = legs[-1] if trigger_type == "two-leg" else legs[0]
        trig = trigger_values[-1] if trigger_type == "two-leg" else trigger_values[0]
        body = {"orderFlag": "OCO" if trigger_type == "two-leg" else "SINGLE",
                "transactionType": first["transaction_type"].upper(), "exchangeSegment": SEGMENT[exchange.upper()],
                "productType": PRODUCT[first.get("product", "CNC").upper()], "orderType": "LIMIT", "validity": "DAY",
                "securityId": sid, "quantity": int(first["quantity"]), "disclosedQuantity": 0,
                "price": float(first["price"]), "triggerPrice": float(trig), "correlationId": "kamao-stop"}
        if trigger_type == "two-leg":
            stop = legs[0]
            body.update(price1=float(stop["price"]), triggerPrice1=float(trigger_values[0]), quantity1=int(stop["quantity"]))
        res = self.http.call("POST", "/forever/orders", body, order=True)
        oid = (res or {}).get("orderId")
        if not oid:
            raise DhanError(f"Dhan didn't return a forever-order id: {res}")
        return str(oid)

    def get_gtt(self, trigger_id):
        """Kite shape {"status": active | triggered | cancelled | ...}."""
        for o in self.http.call("GET", "/forever/orders") or []:
            if str(o.get("orderId")) == str(trigger_id):
                st = (o.get("orderStatus") or "").upper()
                return {"id": str(trigger_id), "status": {"TRADED": "triggered", "TRIGGERED": "triggered",
                                                          "CANCELLED": "cancelled", "EXPIRED": "expired",
                                                          "REJECTED": "rejected"}.get(st, "active")}
        # gone from the active list: it fired (the exit trade shows in the trade book) or was removed
        return {"id": str(trigger_id), "status": "triggered"}

    def modify_gtt(self, trigger_id=None, trigger_type="single", tradingsymbol="", exchange="NSE", trigger_values=(),
                   last_price=None, orders=()):
        """Move the stop of a Forever order (trailing). Only the stop leg changes: in an OCO that's the second leg
        (STOP_LOSS_LEG); a single Forever order is all stop (TARGET_LEG is Dhan's name for its only leg)."""
        self._guard("modify_gtt")
        stop = list(orders)[0]
        body = {"orderId": str(trigger_id), "orderFlag": "OCO" if trigger_type == "two-leg" else "SINGLE",
                "orderType": "LIMIT", "legName": "STOP_LOSS_LEG" if trigger_type == "two-leg" else "TARGET_LEG",
                "quantity": int(stop["quantity"]), "price": float(stop["price"]), "disclosedQuantity": 0,
                "triggerPrice": float(trigger_values[0]), "validity": "DAY"}
        return self.http.call("PUT", f"/forever/orders/{trigger_id}", body, order=True)

    def delete_gtt(self, trigger_id):
        self._guard("delete_gtt")
        return self.http.call("DELETE", f"/forever/orders/{trigger_id}", order=True)

    # ---- funds / portfolio
    def margins(self, segment=None):
        f = self.http.call("GET", "/fundlimit") or {}
        avail = float(f.get("availabelBalance", f.get("availableBalance", 0)) or 0)   # Dhan's spelling
        eq = {"net": avail, "available": {"live_balance": avail}, "utilised": {"debits": f.get("utilizedAmount")}}
        return eq if segment == "equity" else {"equity": eq}

    def order_margins(self, orders):
        out = []
        for o in orders:
            body = {"exchangeSegment": SEGMENT[o["exchange"].upper()], "transactionType": o["transaction_type"].upper(),
                    "quantity": int(o["quantity"]), "productType": PRODUCT[o["product"].upper()],
                    "securityId": security_id(o["tradingsymbol"], o["exchange"]), "price": float(o.get("price") or 0),
                    "triggerPrice": 0}
            m = self.http.call("POST", "/margincalculator", body) or {}
            out.append({"total": float(m.get("totalMargin") or 0)})
        return out

    def holdings(self):
        return [{"tradingsymbol": h.get("tradingSymbol"), "exchange": h.get("exchange"), "isin": h.get("isin"),
                 "quantity": int(h.get("totalQty") or 0), "average_price": float(h.get("avgCostPrice") or 0),
                 "last_price": float(h.get("lastTradedPrice") or 0)} for h in self.http.call("GET", "/holdings") or []]

    def positions(self):
        """Kite shape: {"net": [{tradingsymbol, product, quantity}]} (quantity < 0 is a short)."""
        inv = {v: k for k, v in PRODUCT.items()}
        net = [{"tradingsymbol": x.get("tradingSymbol"), "exchange": "NSE" if "NSE" in str(x.get("exchangeSegment")) else "BSE",
                "product": inv.get(x.get("productType"), x.get("productType")), "quantity": int(x.get("netQty") or 0),
                "average_price": float(x.get("buyAvg") or x.get("sellAvg") or 0)}
               for x in self.http.call("GET", "/positions") or []]
        return {"net": net, "day": net}


# ------------------------------------------------------------------ login + sessions
def _account(account_id: int):
    from .kite.store import DhanAccount, Session, init_db
    init_db()
    with Session() as s:
        a = s.get(DhanAccount, account_id)
    if not a:
        raise KeyError(f"Dhan account {account_id} not found")
    return a


def account_for(owner_id: int):
    from .kite.store import DhanAccount, Session, init_db
    init_db()
    with Session() as s:
        return s.scalar(select(DhanAccount).where(DhanAccount.owner_id == owner_id))


def login_url(account_id: int, session=None) -> str:
    """Step 1: consent id from Dhan (API key + secret), then Dhan's own login page for the person."""
    a = _account(account_id)
    r = (session or _session()).post(f"{AUTH}/app/generate-consent", params={"client_id": a.client_id},
                                   headers={"app_id": a.api_key, "app_secret": decrypt(a.api_secret_enc) or ""},
                                   timeout=TIMEOUT)
    data = r.json() if r.content else {}
    cid = data.get("consentAppId")
    if r.status_code >= 300 or not cid:
        raise DhanError(f"Dhan refused the login request: {data.get('errorMessage') or data or r.status_code}")
    return f"{AUTH}/login/consentApp-login?" + urlencode({"consentAppId": cid})


def complete_login(account_id: int, token_id: str, session=None, now: dt.datetime | None = None) -> dict:
    """Step 3: swap Dhan's tokenId for an access token; store it encrypted."""
    from .kite.store import DhanSession, Session
    a = _account(account_id)
    r = (session or _session()).get(f"{AUTH}/app/consumeApp-consent", params={"tokenId": token_id},
                                  headers={"app_id": a.api_key, "app_secret": decrypt(a.api_secret_enc) or ""},
                                  timeout=TIMEOUT)
    data = r.json() if r.content else {}
    token = data.get("accessToken")
    if r.status_code >= 300 or not token:
        raise DhanError(f"Dhan login failed: {data.get('errorMessage') or data or r.status_code}")
    who = str(data.get("dhanClientId") or "")
    if who and who != a.client_id:
        raise PermissionError("This Dhan login belongs to a different client id than the one linked")
    now = now or dt.datetime.now(dt.timezone.utc)
    exp = None
    try:
        exp = dt.datetime.fromisoformat(str(data.get("expiryTime")).replace("Z", "+00:00"))
        exp = exp if exp.tzinfo else exp.replace(tzinfo=IST)
    except ValueError:
        pass
    exp = exp or now + dt.timedelta(hours=24)
    with Session() as s:
        s.add(DhanSession(account_id=account_id, login_time=now.astimezone(dt.timezone.utc),
                          expires_at=min(exp, now + dt.timedelta(hours=24)).astimezone(dt.timezone.utc),
                          token_encrypted=encrypt(token)))
        s.commit()
    return {"client_id": a.client_id, "expires_at": exp}


def _latest(account_id: int, now: dt.datetime | None = None):
    from .kite.store import DhanSession, Session, init_db
    now = now or dt.datetime.now(dt.timezone.utc)
    init_db()
    with Session() as s:
        row = s.scalar(select(DhanSession).where(DhanSession.account_id == account_id)
                       .order_by(DhanSession.login_time.desc()).limit(1))
    if not row:
        return None
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=dt.timezone.utc)
    return row if exp > now else None


def status(account_id: int | None, now: dt.datetime | None = None) -> dict:
    row = _latest(account_id, now) if account_id else None
    if not row:
        return {"logged_in": False}
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=dt.timezone.utc)
    return {"logged_in": True, "expires_at": exp.astimezone(IST).strftime("%d %b %H:%M IST")}


def logout(account_id: int) -> None:
    from .kite.store import DhanSession, Session
    with Session() as s:
        s.query(DhanSession).filter(DhanSession.account_id == account_id).delete()
        s.commit()


def get_client(account_id: int, allow_orders: bool = False, data=None) -> DhanKite:
    """Client for today's Dhan session. Orders need DHAN_ALLOW_ORDERS=1 AND allow_orders from the caller.
    `data` is the Zerodha client used for quotes; fetched from today's Kite session when not given."""
    row = _latest(account_id)
    if not row:
        raise NotLoggedIn("No Dhan session today - open the private app and log in to Dhan")
    a = _account(account_id)
    if data is None:
        try:
            from .kite.client import get_client as kite_client
            data = kite_client()
        except Exception:
            data = None
    return DhanKite(DhanHTTP(a.client_id, decrypt(row.token_encrypted) or ""), data, ALLOW_ORDERS and allow_orders)
