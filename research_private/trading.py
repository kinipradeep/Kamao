"""Order placement for a person's OWN Zerodha account, with one-tap confirmation.

Flow: build ticket -> preview (risk checks + Kite margin calc, no order sent) -> person taps confirm
within 90 s -> order placed (+ stop-loss: GTT for delivery, SL order for intraday) -> audit log.

Hard rules:
  * You can only trade the account you own (admin can't trade family accounts and vice versa).
  * Global switch KITE_ALLOW_ORDERS=1 and the account's trading_enabled flag must both be on.
  * Orders come from the VM's registered static IP; we stay well under 10 orders/second.
"""
from __future__ import annotations
import datetime as dt
import math
import secrets
import time
from dataclasses import asdict, dataclass
from sqlalchemy import func, select
from .kite import settings as ksettings
from .kite.client import get_client
from .kite.store import KiteAccount, OrderAudit, Session

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
CONFIRM_TTL_S = 90
_PENDING: dict[str, dict] = {}


class TradeRefused(Exception):
    pass


@dataclass
class Ticket:
    symbol: str
    side: str                    # BUY | SELL
    qty: int
    order_type: str = "LIMIT"    # LIMIT | MARKET
    price: float | None = None
    product: str = "CNC"         # CNC (delivery) | MIS (intraday)
    exchange: str = "NSE"
    stop_loss: float | None = None
    target: float | None = None
    source: str = "manual"


def market_open(now: dt.datetime | None = None) -> bool:
    n = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    return n.weekday() < 5 and dt.time(9, 15) <= n.time() <= dt.time(15, 30)


def size_position(equity: float, risk_pct: float, entry: float, stop: float, max_value: float) -> int:
    """Shares such that hitting the stop loses about risk_pct of equity, capped by max order value."""
    per_share = abs(entry - stop)
    if per_share <= 0 or entry <= 0:
        return 0
    qty = math.floor(equity * risk_pct / 100 / per_share)
    return max(0, min(qty, math.floor(max_value / entry)))


def _orders_today(account_id: int) -> int:
    start = dt.datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    with Session() as s:
        return s.scalar(select(func.count(OrderAudit.id)).where(
            OrderAudit.account_id == account_id, OrderAudit.action == "place", OrderAudit.at >= start)) or 0


def risk_problems(t: Ticket, acct: KiteAccount, quote: dict, equity: float, now: dt.datetime | None = None) -> list[str]:
    p = []
    ltp = quote.get("last_price") or 0
    px = t.price if t.order_type == "LIMIT" else ltp
    if t.side not in ("BUY", "SELL"):
        p.append("Side must be BUY or SELL")
    if t.qty <= 0:
        p.append("Quantity must be positive")
    if t.order_type not in ("LIMIT", "MARKET"):
        p.append("Order type must be LIMIT or MARKET")
    if t.order_type == "LIMIT" and not t.price:
        p.append("Limit orders need a price")
    if t.product not in ("CNC", "MIS"):
        p.append("Product must be CNC (delivery) or MIS (intraday)")
    if t.product == "MIS" and not acct.allow_intraday:
        p.append("Intraday (MIS) is switched off for this account")
    if t.product == "MIS" and not t.stop_loss:
        p.append("Intraday orders need a stop-loss")
    value = (px or 0) * t.qty
    if value > acct.max_order_value:
        p.append(f"Order value ₹{value:,.0f} is above this account's limit ₹{acct.max_order_value:,.0f}")
    if equity > 0 and t.side == "BUY" and value > equity * acct.max_position_pct / 100:
        p.append(f"Position would be {value / equity * 100:.1f}% of the account (limit {acct.max_position_pct:.0f}%)")
    lo, hi = quote.get("lower_circuit_limit"), quote.get("upper_circuit_limit")
    if px and lo and hi and not (lo <= px <= hi):
        p.append(f"Price {px} is outside today's circuit band {lo}–{hi}")
    if t.stop_loss and px:
        if (t.side == "BUY" and t.stop_loss >= px) or (t.side == "SELL" and t.stop_loss <= px):
            p.append("Stop-loss is on the wrong side of the entry price")
    if t.order_type == "MARKET" and not market_open(now):
        p.append("Market orders only during market hours (09:15–15:30 IST); use a limit order for after-market")
    if _orders_today(acct.id) >= acct.max_orders_per_day:
        p.append(f"Daily order limit reached ({acct.max_orders_per_day})")
    return p


def _audit(user_id, account_id, action, request, result=None, source=None):
    with Session() as s:
        s.add(OrderAudit(user_id=user_id, account_id=account_id, action=action, request=request,
                         result=result, source=source))
        s.commit()


def _account_for(user_id: int) -> KiteAccount:
    with Session() as s:
        acct = s.scalar(select(KiteAccount).where(KiteAccount.owner_id == user_id))
    if not acct:
        raise TradeRefused("No Zerodha account is linked to you")
    return acct


def preview(user_id: int, t: Ticket, kite=None, now: dt.datetime | None = None) -> dict:
    """Checks + margin estimate. Sends no order. Returns a one-time confirm token if clean."""
    acct = _account_for(user_id)
    if not ksettings.KITE_ALLOW_ORDERS:
        raise TradeRefused("Trading is switched off on this server (KITE_ALLOW_ORDERS=0)")
    if not acct.trading_enabled:
        raise TradeRefused("Trading isn't enabled for this account yet (admin setting)")
    kite = kite or get_client(acct.id)
    key = f"{t.exchange}:{t.symbol}"
    quote = kite.quote([key]).get(key, {})
    if not quote:
        raise TradeRefused(f"No quote for {key}")
    equity = float(kite.margins().get("equity", {}).get("net", 0) or 0)
    problems = risk_problems(t, acct, quote, equity, now)
    margin = None
    try:
        m = kite.order_margins([{"exchange": t.exchange, "tradingsymbol": t.symbol, "transaction_type": t.side,
                                 "variety": "regular", "product": t.product, "order_type": t.order_type,
                                 "quantity": t.qty, "price": t.price or 0}])
        margin = m[0].get("total") if m else None
        if margin and t.side == "BUY" and margin > equity:
            problems.append(f"Needs ₹{margin:,.0f} margin; available ₹{equity:,.0f}")
    except Exception as e:                            # margin API is advisory
        problems.append(f"Couldn't verify margin: {e}")
    out = {"ticket": asdict(t), "ltp": quote.get("last_price"), "equity": equity, "margin": margin,
           "problems": problems, "variety": "regular" if market_open(now) else "amo"}
    _audit(user_id, acct.id, "preview", asdict(t), {"problems": problems, "margin": margin}, t.source)
    if not problems:
        token = secrets.token_urlsafe(24)
        _PENDING[token] = {"user_id": user_id, "account_id": acct.id, "ticket": t, "variety": out["variety"],
                           "exp": time.time() + CONFIRM_TTL_S}
        out["confirm_token"] = token
    return out


def confirm(user_id: int, token: str, kite=None) -> dict:
    """Place the previewed order. Token is single-use, bound to the same person, valid 90 s."""
    pend = _PENDING.pop(token, None)
    if not pend or pend["user_id"] != user_id or pend["exp"] < time.time():
        raise TradeRefused("This confirmation expired or isn't yours — preview the order again")
    t: Ticket = pend["ticket"]
    acct_id = pend["account_id"]
    with Session() as s:                              # re-check: an emergency stop may have happened since preview
        live = s.get(KiteAccount, acct_id)
    if not ksettings.KITE_ALLOW_ORDERS or not live or not live.trading_enabled:
        _audit(user_id, acct_id, "refused", {"symbol": t.symbol, "qty": t.qty}, {"error": "trading switched off"},
               t.source)
        raise TradeRefused("Trading was switched off after your preview; nothing was sent")
    kite = kite or get_client(acct_id, allow_orders=True)
    params = dict(variety=pend["variety"], exchange=t.exchange, tradingsymbol=t.symbol, transaction_type=t.side,
                  quantity=t.qty, product=t.product, order_type=t.order_type, validity="DAY",
                  tag="kamao")
    if t.order_type == "LIMIT":
        params["price"] = t.price
    else:
        params["market_protection"] = -1           # exchange rule: market orders need protection (auto)
    try:
        order_id = kite.place_order(**params)
    except Exception as e:
        _audit(user_id, acct_id, "error", params, {"error": str(e)}, t.source)
        raise TradeRefused(f"Zerodha rejected the order: {e}") from e
    _audit(user_id, acct_id, "place", params, {"order_id": order_id}, t.source)
    result = {"order_id": order_id, "stop": None}
    if t.stop_loss and t.side == "BUY":
        result["stop"] = _protect(user_id, acct_id, kite, t)
    if t.source.startswith("idea:"):
        from . import bot
        try:
            bot.mark_taken(int(t.source.split(":", 1)[1]), user_id, t.qty,
                           str((result["stop"] or {}).get("gtt") or "") or None)
        except ValueError:
            pass
    return result


def _protect(user_id, acct_id, kite, t: Ticket):
    """Stop-loss after entry: GTT (single or OCO with target) for delivery, SL order for intraday."""
    try:
        if t.product == "CNC":
            ltp = t.price or kite.ltp([f"{t.exchange}:{t.symbol}"])[f"{t.exchange}:{t.symbol}"]["last_price"]
            legs = [{"transaction_type": "SELL", "quantity": t.qty, "order_type": "LIMIT", "product": "CNC",
                     "price": round(t.stop_loss * 0.995, 1)}]
            triggers = [t.stop_loss]
            gtt_type = "single"
            if t.target:
                legs.append({"transaction_type": "SELL", "quantity": t.qty, "order_type": "LIMIT",
                             "product": "CNC", "price": t.target})
                triggers, gtt_type = [t.stop_loss, t.target], "two-leg"
            gid = kite.place_gtt(trigger_type=gtt_type, tradingsymbol=t.symbol, exchange=t.exchange,
                                 trigger_values=triggers, last_price=ltp, orders=legs)
            _audit(user_id, acct_id, "gtt", {"triggers": triggers}, {"gtt": gid}, t.source)
            return {"gtt": gid}
        oid = kite.place_order(variety="regular", exchange=t.exchange, tradingsymbol=t.symbol,
                               transaction_type="SELL", quantity=t.qty, product="MIS", order_type="SL",
                               trigger_price=t.stop_loss, price=round(t.stop_loss * 0.995, 1), validity="DAY",
                               tag="kamao-sl")
        _audit(user_id, acct_id, "place", {"stop_loss": t.stop_loss}, {"order_id": oid}, t.source)
        return {"sl_order": oid}
    except Exception as e:
        _audit(user_id, acct_id, "error", {"stop_loss": t.stop_loss}, {"error": str(e)}, t.source)
        return {"error": f"Entry placed but stop-loss failed: {e} — set it manually in Kite"}


# ------------------------------------------------------------------ Autopilot (owner-enabled, capped)
def auto_place(account_id: int, owner_id: int, t: Ticket, kite, now: dt.datetime | None = None) -> str:
    """Autopilot entry order on the admin's own account. Same checks as a manual order (server switch,
    account switch, risk limits, circuit band, daily order count), market hours only, no confirm step:
    the owner switched the Autopilot's live mode on explicitly and it is capped by its own pot and limits."""
    with Session() as s:
        acct = s.get(KiteAccount, account_id)
    if not ksettings.KITE_ALLOW_ORDERS or not acct or not acct.trading_enabled:
        raise TradeRefused("Trading is switched off (server or account)")
    if not market_open(now):
        raise TradeRefused("Autopilot only trades during market hours")
    key = f"{t.exchange}:{t.symbol}"
    quote = kite.quote([key]).get(key, {})
    if not quote:
        raise TradeRefused(f"No quote for {key}")
    equity = float(kite.margins().get("equity", {}).get("net", 0) or 0)
    problems = risk_problems(t, acct, quote, equity, now)
    if problems:
        _audit(owner_id, account_id, "refused", asdict(t), {"problems": problems}, t.source)
        raise TradeRefused("; ".join(problems))
    params = dict(variety="regular", exchange=t.exchange, tradingsymbol=t.symbol, transaction_type=t.side,
                  quantity=t.qty, product=t.product, order_type=t.order_type, validity="DAY", tag="kamao-auto")
    if t.order_type == "LIMIT":
        params["price"] = t.price
    else:
        params["market_protection"] = -1
    try:
        order_id = kite.place_order(**params)
    except Exception as e:
        _audit(owner_id, account_id, "error", params, {"error": str(e)}, t.source)
        raise TradeRefused(f"Zerodha rejected the order: {e}") from e
    _audit(owner_id, account_id, "place", params, {"order_id": order_id}, t.source)
    return str(order_id)


def auto_protect(account_id: int, owner_id: int, kite, t: Ticket) -> dict:
    """Exchange-side stop after the entry fills: GTT (with target) for delivery, SL order for intraday."""
    return _protect(owner_id, account_id, kite, t)


def auto_exit(account_id: int, owner_id: int, kite, symbol: str, qty: int, product: str, stop_ref: str | None,
              price: float | None = None, source: str = "autopilot") -> str:
    """Close an Autopilot position: remove its stop (GTT or SL order) first, then sell. Exits are always
    allowed (even after a kill switch) so positions are never left without management."""
    if stop_ref:
        try:
            if product == "CNC":
                kite.delete_gtt(int(stop_ref))
            else:
                kite.cancel_order(variety="regular", order_id=stop_ref)
        except Exception as e:                        # already triggered / gone: carry on with the sell
            _audit(owner_id, account_id, "error", {"cancel_stop": stop_ref}, {"error": str(e)}, source)
    params = dict(variety="regular", exchange="NSE", tradingsymbol=symbol, transaction_type="SELL", quantity=qty,
                  product=product, validity="DAY", tag="kamao-auto")
    if price:
        params.update(order_type="LIMIT", price=round(price, 1))
    else:
        params.update(order_type="MARKET", market_protection=-1)
    try:
        oid = kite.place_order(**params)
    except Exception as e:
        _audit(owner_id, account_id, "error", params, {"error": str(e)}, source)
        raise TradeRefused(f"Exit order rejected: {e}") from e
    _audit(owner_id, account_id, "place", params, {"order_id": oid}, source)
    return str(oid)
