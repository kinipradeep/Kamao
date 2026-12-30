"""Order placement for a person's OWN Zerodha or Dhan account, with one-tap confirmation.

Flow: build ticket -> preview (risk checks + Kite margin calc, no order sent) -> person taps confirm
within 90 s -> order placed (+ stop-loss: GTT for delivery, SL order for intraday) -> audit log.

Hard rules:
  * You can only trade the account you own (admin can't trade family accounts and vice versa).
  * Short selling is intraday (MIS) only, needs the account's "Allow short selling" switch, a stop-loss above
    the entry (placed at the broker as soon as the order is sent) and stays under the account's max short
    order value; no new shorts after 15:00 or near the upper circuit. Selling delivery (CNC) shares you don't
    hold is refused: a failed delivery goes to the exchange auction with a penalty.
  * Global switch (KITE_ALLOW_ORDERS=1 for Zerodha, DHAN_ALLOW_ORDERS=1 for Dhan) and the account's
    trading_enabled flag must both be on. Dhan orders use Zerodha's quotes for the checks.
  * Orders come from the VM's registered static IP; we stay well under 10 orders/second.
"""
from __future__ import annotations
import datetime as dt
import math
import secrets
import time
from dataclasses import asdict, dataclass, replace
from sqlalchemy import func, select
from .kite import settings as ksettings
from .kite.client import get_client
from .kite.store import DhanAccount, KiteAccount, OrderAudit, PendingStop, Session, TrailWatch

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
CONFIRM_TTL_S = 90
_PENDING: dict[str, dict] = {}


class TradeRefused(Exception):
    pass


BROKERS = {"zerodha": "Zerodha", "dhan": "Dhan"}


def _model(broker: str):
    return DhanAccount if broker == "dhan" else KiteAccount


def orders_allowed(broker: str = "zerodha") -> bool:
    if broker == "dhan":
        from . import dhan
        return dhan.ALLOW_ORDERS
    return ksettings.KITE_ALLOW_ORDERS


def client(broker: str, account_id: int, allow_orders: bool = False):
    if broker == "dhan":
        from . import dhan
        return dhan.get_client(account_id, allow_orders=allow_orders)
    return get_client(account_id, allow_orders=allow_orders)


def _gtt_id(ref, broker: str):
    return str(ref) if broker == "dhan" else int(ref)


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
    trail: bool = False          # trail the stop-loss once it's placed (only ever tightened)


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


def _orders_today(account_id: int, broker: str = "zerodha") -> int:
    start = dt.datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    with Session() as s:
        return s.scalar(select(func.count(OrderAudit.id)).where(
            OrderAudit.account_id == account_id, OrderAudit.broker == broker, OrderAudit.action == "place",
            OrderAudit.at >= start)) or 0


SHORT_CUTOFF = dt.time(15, 0)          # no new intraday shorts after this (the broker squares off ~15:20)
SHORT_CIRCUIT_GAP = 0.03               # refuse shorts within 3% of the upper circuit (squeeze, frozen book)


def sell_context(t: Ticket, kite) -> tuple[bool, int | None]:
    """(is this SELL a new short?, delivery shares held). An intraday SELL is a short unless it closes a long
    intraday position of at least that size; a delivery SELL is never a short (checked against holdings)."""
    if t.side != "SELL":
        return False, None
    if t.product == "MIS":
        try:
            pos = kite.positions()
            net = pos.get("net", []) if isinstance(pos, dict) else pos
            long_qty = sum(int(x.get("quantity") or 0) for x in net if x.get("tradingsymbol") == t.symbol
                           and x.get("product") == "MIS" and int(x.get("quantity") or 0) > 0)
        except Exception:
            long_qty = 0
        return t.qty > long_qty, None
    try:
        held = sum(int(h.get("quantity") or 0) + int(h.get("t1_quantity") or 0)
                   for h in kite.holdings() if h.get("tradingsymbol") == t.symbol)
    except Exception:
        held = None                                   # couldn't check: the broker will still refuse a short sale
    return False, held


def live_quote(kite, key: str) -> dict:
    """Today's quote. Market data needs a paid Kite Connect app: if the account's own app can't give prices
    (free Personal plan: PermissionException), the kamao.env data app is used instead."""
    errors = []
    try:
        q = kite.quote([key]).get(key, {})
        if q:
            return q
    except Exception as e:
        errors.append(f"{type(e).__name__}: {e}")
    try:
        data = get_client()                            # the data app (kamao.env) or the admin's own login
        if data is not kite:
            q = data.quote([key]).get(key, {})
            if q:
                return q
    except Exception as e:
        errors.append(f"{type(e).__name__}: {e}")
    raise TradeRefused(f"No live price for {key} from Zerodha ({'; '.join(errors)[:200] or 'empty reply'}). "
                       "Prices need a paid Kite Connect app logged in today: Home → Log in for market data")


def risk_problems(t: Ticket, acct: KiteAccount, quote: dict, equity: float, now: dt.datetime | None = None,
                  short: bool = False, held: int | None = None) -> list[str]:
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
    if t.product == "MIS" and not t.stop_loss and (t.side == "BUY" or short):
        p.append("Intraday orders need a stop-loss")
    if t.product == "MIS" and not market_open(now):
        p.append("Intraday (MIS) orders only during market hours (09:15–15:30 IST)")
    value = (px or 0) * t.qty
    if value > acct.max_order_value:
        p.append(f"Order value ₹{value:,.0f} is above this account's limit ₹{acct.max_order_value:,.0f}")
    if t.side == "SELL" and t.product == "CNC" and held is not None and held < t.qty:
        p.append(f"You hold {held} shares of {t.symbol}; selling {t.qty} in delivery would be a short sale, which "
                 "isn't allowed overnight (exchange auction and penalty). Use intraday (MIS) to short")
    if short:
        if not getattr(acct, "allow_short", False):
            p.append("Short selling is switched off for this account (admin setting)")
        if value > getattr(acct, "max_short_value", 0.0):
            p.append(f"Short value ₹{value:,.0f} is above this account's short limit "
                     f"₹{getattr(acct, 'max_short_value', 0.0):,.0f}")
        n = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
        if n.time() >= SHORT_CUTOFF:
            p.append("No new intraday shorts after 15:00 (too close to the broker's square-off)")
        hi_c = quote.get("upper_circuit_limit")
        if hi_c and ltp and ltp >= hi_c * (1 - SHORT_CIRCUIT_GAP):
            p.append(f"Within {SHORT_CIRCUIT_GAP:.0%} of the upper circuit ({hi_c}): a squeeze could freeze the stock")
    if equity > 0 and (t.side == "BUY" or short) and value > equity * acct.max_position_pct / 100:
        p.append(f"Position would be {value / equity * 100:.1f}% of the account (limit {acct.max_position_pct:.0f}%)")
    lo, hi = quote.get("lower_circuit_limit"), quote.get("upper_circuit_limit")
    if px and lo and hi and not (lo <= px <= hi):
        p.append(f"Price {px} is outside today's circuit band {lo}–{hi}")
    if t.stop_loss and px:
        if (t.side == "BUY" and t.stop_loss >= px) or (t.side == "SELL" and t.stop_loss <= px):
            p.append("Stop-loss is on the wrong side of the entry price")
    if t.order_type == "MARKET" and not market_open(now):
        p.append("Market orders only during market hours (09:15–15:30 IST); use a limit order for after-market")
    if _orders_today(acct.id, "dhan" if isinstance(acct, DhanAccount) else "zerodha") >= acct.max_orders_per_day:
        p.append(f"Daily order limit reached ({acct.max_orders_per_day})")
    return p


def _audit(user_id, account_id, action, request, result=None, source=None, broker="zerodha"):
    with Session() as s:
        s.add(OrderAudit(user_id=user_id, account_id=account_id, action=action, request=request,
                         result=result, source=source, broker=broker))
        s.commit()


def _account_for(user_id: int, broker: str = "zerodha"):
    M = _model(broker)
    with Session() as s:
        acct = s.scalar(select(M).where(M.owner_id == user_id))
    if not acct:
        raise TradeRefused(f"No {BROKERS[broker]} account is linked to you")
    return acct


def preview(user_id: int, t: Ticket, kite=None, now: dt.datetime | None = None, broker: str = "zerodha") -> dict:
    """Checks + margin estimate. Sends no order. Returns a one-time confirm token if clean."""
    acct = _account_for(user_id, broker)
    if not orders_allowed(broker):
        raise TradeRefused(f"{BROKERS[broker]} trading is switched off on this server "
                           f"({'DHAN' if broker == 'dhan' else 'KITE'}_ALLOW_ORDERS=0)")
    if not acct.trading_enabled:
        raise TradeRefused("Trading isn't enabled for this account yet (admin setting)")
    try:
        kite = kite or client(broker, acct.id)
    except Exception as e:                            # not logged in to the broker today
        raise TradeRefused(f"{e}") from e
    key = f"{t.exchange}:{t.symbol}"
    quote = live_quote(kite, key)
    try:
        equity = float(kite.margins().get("equity", {}).get("net", 0) or 0)
    except Exception as e:
        raise TradeRefused(f"{BROKERS[broker]} didn't return your funds ({type(e).__name__}: {str(e)[:150]}); "
                           "log in again from Home") from e
    short, held = sell_context(t, kite)
    problems = risk_problems(t, acct, quote, equity, now, short, held)
    margin = None
    try:
        m = kite.order_margins([{"exchange": t.exchange, "tradingsymbol": t.symbol, "transaction_type": t.side,
                                 "variety": "regular", "product": t.product, "order_type": t.order_type,
                                 "quantity": t.qty, "price": t.price or 0}])
        margin = m[0].get("total") if m else None
        if margin and (t.side == "BUY" or short) and margin > equity:
            problems.append(f"Needs ₹{margin:,.0f} margin; available ₹{equity:,.0f}")
    except Exception as e:                            # margin API is advisory
        problems.append(f"Couldn't verify margin: {e}")
    out = {"ticket": asdict(t), "ltp": quote.get("last_price"), "equity": equity, "margin": margin,
           "problems": problems, "variety": "regular" if market_open(now) else "amo", "broker": broker,
           "short": short}
    if short and out["variety"] == "amo":
        problems.append("Shorts only during market hours (the stop-loss must go in straight after the sale)")
    _audit(user_id, acct.id, "preview", asdict(t), {"problems": problems, "margin": margin}, t.source, broker)
    if not problems:
        token = secrets.token_urlsafe(24)
        _PENDING[token] = {"user_id": user_id, "account_id": acct.id, "ticket": t, "variety": out["variety"],
                           "exp": time.time() + CONFIRM_TTL_S, "broker": broker, "short": short}
        out["confirm_token"] = token
    return out


def confirm(user_id: int, token: str, kite=None) -> dict:
    """Place the previewed order. Token is single-use, bound to the same person, valid 90 s."""
    pend = _PENDING.pop(token, None)
    if not pend or pend["user_id"] != user_id or pend["exp"] < time.time():
        raise TradeRefused("This confirmation expired or isn't yours — preview the order again")
    t: Ticket = pend["ticket"]
    acct_id = pend["account_id"]
    broker = pend.get("broker", "zerodha")
    with Session() as s:                              # re-check: an emergency stop may have happened since preview
        live = s.get(_model(broker), acct_id)
    if not orders_allowed(broker) or not live or not live.trading_enabled:
        _audit(user_id, acct_id, "refused", {"symbol": t.symbol, "qty": t.qty}, {"error": "trading switched off"},
               t.source, broker)
        raise TradeRefused("Trading was switched off after your preview; nothing was sent")
    kite = kite or client(broker, acct_id, allow_orders=True)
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
        _audit(user_id, acct_id, "error", params, {"error": str(e)}, t.source, broker)
        raise TradeRefused(f"{BROKERS[broker]} rejected the order: {e}") from e
    _audit(user_id, acct_id, "place", params, {"order_id": order_id}, t.source, broker)
    result = {"order_id": order_id, "stop": None, "broker": broker}
    if t.stop_loss and (t.side == "BUY" or pend.get("short")):
        # the stop goes in only once the entry has filled: before that it could sell shares you don't hold
        state, filled = ("OPEN", 0) if pend["variety"] == "amo" else _await_fill(kite, order_id)
        if state == "COMPLETE":
            result["stop"] = _protect(user_id, acct_id, kite, replace(t, qty=filled or t.qty), broker)
            _watch(user_id, acct_id, broker, replace(t, qty=filled or t.qty), result["stop"])
        elif state in ("REJECTED", "CANCELLED"):
            result["stop"] = {"error": f"The order was {state.lower()}, so no stop-loss was placed"}
        else:
            with Session() as s:
                s.add(PendingStop(user_id=user_id, account_id=acct_id, broker=broker, order_id=str(order_id),
                                  ticket=asdict(t), trail=t.trail))
                s.commit()
            result["stop"] = {"pending": True}
    if t.source.startswith("idea:") and broker == "zerodha":
        from . import bot
        try:
            bot.mark_taken(int(t.source.split(":", 1)[1]), user_id, t.qty,
                           str((result["stop"] or {}).get("gtt") or "") or None)
        except ValueError:
            pass
    return result


FILL_WAIT_S = 6.0


def _order_state(kite, order_id) -> tuple[str, int]:
    """(status, filled quantity) from the broker's order history; ("UNKNOWN", 0) if it can't be read."""
    try:
        hist = kite.order_history(order_id)
    except Exception:
        return "UNKNOWN", 0
    last = hist[-1] if hist else {}
    return (last.get("status") or "UNKNOWN").upper(), int(last.get("filled_quantity") or 0)


def _await_fill(kite, order_id, wait_s: float = FILL_WAIT_S) -> tuple[str, int]:
    end = time.monotonic() + wait_s
    while True:
        state, filled = _order_state(kite, order_id)
        if state in ("COMPLETE", "REJECTED", "CANCELLED") or time.monotonic() >= end:
            return state, filled
        time.sleep(0.5)


def attach_pending_stops(now: dt.datetime | None = None, clients: dict | None = None) -> list[dict]:
    """Every minute: place the stop for manual orders that have filled since; drop those that were rejected,
    cancelled, or (intraday) are past 15:20, or (delivery) are older than 3 days."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    out = []
    with Session() as s:
        rows = s.scalars(select(PendingStop).where(PendingStop.status == "waiting")).all()
        for row in rows:
            t = Ticket(**row.ticket)
            age = now - row.created_at.astimezone(IST)
            if (t.product == "MIS" and (now.date() > row.created_at.astimezone(IST).date() or now.time() >= dt.time(15, 20))) \
                    or age > dt.timedelta(days=3):
                row.status, row.note = "dropped", "entry didn't fill in time"
                continue
            try:
                k = (clients or {}).get((row.broker, row.account_id)) or client(row.broker, row.account_id, allow_orders=True)
            except Exception as e:                     # not logged in: try again next minute
                row.note = str(e)[:200]
                continue
            state, filled = _order_state(k, row.order_id)
            if state == "COMPLETE":
                res = _protect(row.user_id, row.account_id, k, replace(t, qty=filled or t.qty), row.broker)
                _watch(row.user_id, row.account_id, row.broker, replace(t, qty=filled or t.qty), res)
                row.status, row.note = ("placed", str(res)[:200]) if not res.get("error") else ("waiting", res["error"][:200])
                out.append({"order_id": row.order_id, **res})
            elif state in ("REJECTED", "CANCELLED"):
                row.status, row.note = "dropped", f"order {state.lower()}"
        s.commit()
    return out


def _watch(user_id, acct_id, broker, t: Ticket, stop_res: dict | None) -> None:
    """Start trailing a manual trade's stop, if the person ticked it and the stop is in place."""
    ref = (stop_res or {}).get("gtt") or (stop_res or {}).get("sl_order")
    if not t.trail or not ref or not t.stop_loss or not t.price:
        return
    with Session() as s:
        s.add(TrailWatch(user_id=user_id, account_id=acct_id, broker=broker, symbol=t.symbol, product=t.product,
                         side=t.side, qty=t.qty, entry=float(t.price), init_stop=t.stop_loss, stop=t.stop_loss,
                         target=t.target, best=float(t.price), stop_ref=str(ref),
                         opened_on=dt.datetime.now(IST).date()))
        s.commit()


def trail_manual(now: dt.datetime | None = None, clients: dict | None = None) -> list[dict]:
    """Every minute: tighten the stops of manual trades that asked for trailing, at the broker first."""
    from . import trail
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    out = []
    try:
        data = get_client()                            # VWAP and 15-minute bars come from the market-data login
    except Exception:
        data = None
    with Session() as s:
        for w in s.scalars(select(TrailWatch).where(TrailWatch.status == "active")).all():
            if w.product == "MIS" and (now.date() > w.opened_on or now.time() >= dt.time(15, 20)):
                w.status, w.note = "done", "day over"
                continue
            try:
                k = (clients or {}).get((w.broker, w.account_id)) or client(w.broker, w.account_id, allow_orders=True)
            except Exception as e:
                w.note = str(e)[:200]
                continue
            try:                                       # did the stop already fire, or did you cancel it?
                if w.product == "MIS":
                    state, _ = _order_state(k, w.stop_ref)
                    gone = state in ("COMPLETE", "CANCELLED", "REJECTED")
                else:
                    gone = (k.get_gtt(_gtt_id(w.stop_ref, w.broker)).get("status") or "").lower() != "active"
            except Exception:
                gone = False
            if gone:
                w.status, w.note = "done", "stop filled or removed"
                continue
            try:
                ltp = float(live_quote(k, f"NSE:{w.symbol}")["last_price"])
            except TradeRefused:
                continue
            w.best = min(w.best, ltp) if w.side == "SELL" else max(w.best, ltp)
            new = trail.level(w.side, w.entry, w.init_stop, w.best, w.stop, w.product,
                              **trail.context(data if w.product == "MIS" else None, w.symbol, w.product, now))
            if not trail.worth_moving(w.side, w.stop, new, ltp):
                continue
            new = round(new, 2)
            try:
                trail.move_at_broker(k, w.product, w.stop_ref, w.side, w.qty, w.symbol, new, ltp, w.target, w.broker)
            except Exception as e:
                w.note = f"stop not moved: {e}"[:200]
                continue
            _audit(w.user_id, w.account_id, "modify", {"symbol": w.symbol, "stop": w.stop, "new_stop": new},
                   {"stop_ref": w.stop_ref}, "trail", w.broker)
            out.append({"symbol": w.symbol, "stop": w.stop, "new_stop": new})
            w.stop = new
        s.commit()
    return out


def blockers(acct, broker: str = "zerodha", logged_in: bool | None = None) -> list[str]:
    """Plain reasons why this account can only preview orders right now (empty = it can trade)."""
    out = []
    if acct is None:
        return [f"No {BROKERS[broker]} account is linked to you"]
    if not orders_allowed(broker):
        out.append(f"the server's order switch is off: set {'DHAN' if broker == 'dhan' else 'KITE'}_ALLOW_ORDERS=1 "
                   "in /opt/kamao/kamao.env (only once in the file), then run sudo kamao-update")
    if not acct.trading_enabled:
        out.append("trading isn't enabled for this account: admin → Family & limits → tick Trading enabled → Save")
    if logged_in is False:
        out.append(f"not logged in to {BROKERS[broker]} today (Home → log in)")
    return out


def _protect(user_id, acct_id, kite, t: Ticket, broker: str = "zerodha"):
    """Stop-loss after entry: GTT (single or OCO with target) for delivery, SL order for intraday. For an
    intraday short the SL order is a BUY triggered above the entry."""
    try:
        if t.side == "SELL":
            if t.product != "MIS":
                raise ValueError("shorts are intraday only")
            oid = kite.place_order(variety="regular", exchange=t.exchange, tradingsymbol=t.symbol,
                                   transaction_type="BUY", quantity=t.qty, product="MIS", order_type="SL",
                                   trigger_price=t.stop_loss, price=round(t.stop_loss * 1.005, 1), validity="DAY",
                                   tag="kamao-sl")
            _audit(user_id, acct_id, "place", {"stop_loss": t.stop_loss, "cover": True}, {"order_id": oid}, t.source,
                   broker)
            return {"sl_order": oid}
        if t.product == "CNC":
            ltp = t.price or live_quote(kite, f"{t.exchange}:{t.symbol}")["last_price"]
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
            _audit(user_id, acct_id, "gtt", {"triggers": triggers}, {"gtt": gid}, t.source, broker)
            return {"gtt": gid}
        oid = kite.place_order(variety="regular", exchange=t.exchange, tradingsymbol=t.symbol,
                               transaction_type="SELL", quantity=t.qty, product="MIS", order_type="SL",
                               trigger_price=t.stop_loss, price=round(t.stop_loss * 0.995, 1), validity="DAY",
                               tag="kamao-sl")
        _audit(user_id, acct_id, "place", {"stop_loss": t.stop_loss}, {"order_id": oid}, t.source, broker)
        return {"sl_order": oid}
    except Exception as e:
        _audit(user_id, acct_id, "error", {"stop_loss": t.stop_loss}, {"error": str(e)}, t.source, broker)
        return {"error": f"Entry placed but stop-loss failed: {e} — set it manually in {BROKERS[broker]}"}


# ------------------------------------------------------------------ Autopilot (owner-enabled, capped)
def auto_place(account_id: int, owner_id: int, t: Ticket, kite, now: dt.datetime | None = None,
               broker: str = "zerodha") -> str:
    """Autopilot entry order on the admin's own account. Same checks as a manual order (server switch,
    account switch, risk limits, circuit band, daily order count), market hours only, no confirm step:
    the owner switched the Autopilot's live mode on explicitly and it is capped by its own pot and limits."""
    with Session() as s:
        acct = s.get(_model(broker), account_id)
    if not orders_allowed(broker) or not acct or not acct.trading_enabled:
        raise TradeRefused("Trading is switched off (server or account)")
    if not market_open(now):
        raise TradeRefused("Autopilot only trades during market hours")
    key = f"{t.exchange}:{t.symbol}"
    quote = live_quote(kite, key)
    equity = float(kite.margins().get("equity", {}).get("net", 0) or 0)
    short, held = sell_context(t, kite)
    problems = risk_problems(t, acct, quote, equity, now, short, held)
    if t.side == "BUY":
        from .safety import quote_problems
        problems += quote_problems(quote)
    if problems:
        _audit(owner_id, account_id, "refused", asdict(t), {"problems": problems}, t.source, broker)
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
        _audit(owner_id, account_id, "error", params, {"error": str(e)}, t.source, broker)
        raise TradeRefused(f"{BROKERS[broker]} rejected the order: {e}") from e
    _audit(owner_id, account_id, "place", params, {"order_id": order_id}, t.source, broker)
    return str(order_id)


def auto_protect(account_id: int, owner_id: int, kite, t: Ticket, broker: str = "zerodha") -> dict:
    """Exchange-side stop after the entry fills: GTT/Forever order (with target) for delivery, SL order intraday."""
    return _protect(owner_id, account_id, kite, t, broker)


def auto_exit(account_id: int, owner_id: int, kite, symbol: str, qty: int, product: str, stop_ref: str | None,
              price: float | None = None, source: str = "autopilot", broker: str = "zerodha", side: str = "BUY") -> str:
    """Close an Autopilot position: remove its stop (GTT or SL order) first, then sell (a long) or buy back
    (a short, side="SELL"). Exits are always allowed (even after a kill switch) so positions are never left
    without management."""
    if stop_ref:
        try:
            if product == "CNC":
                kite.delete_gtt(_gtt_id(stop_ref, broker))
            else:
                kite.cancel_order(variety="regular", order_id=stop_ref)
        except Exception as e:                        # already triggered / gone: carry on with the sell
            _audit(owner_id, account_id, "error", {"cancel_stop": stop_ref}, {"error": str(e)}, source, broker)
    params = dict(variety="regular", exchange="NSE", tradingsymbol=symbol,
                  transaction_type="BUY" if side == "SELL" else "SELL", quantity=qty,
                  product=product, validity="DAY", tag="kamao-auto")
    if price:
        params.update(order_type="LIMIT", price=round(price, 1))
    else:
        params.update(order_type="MARKET", market_protection=-1)
    try:
        oid = kite.place_order(**params)
    except Exception as e:
        _audit(owner_id, account_id, "error", params, {"error": str(e)}, source, broker)
        raise TradeRefused(f"Exit order rejected: {e}") from e
    _audit(owner_id, account_id, "place", params, {"order_id": oid}, source, broker)
    return str(oid)
