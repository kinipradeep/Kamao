"""Trailing stops: the stop only ever moves in the trade's favour, never away.

  * at +1R (profit equal to the amount first risked) -> breakeven plus costs, so the trade can't lose
  * past +1.5R -> follows the price:
      intraday (MIS)  under the last completed 15-minute bar's low or VWAP, whichever is higher (shorts: above
                      the bar's high or VWAP, whichever is lower)
      delivery (CNC)  under the 10-day low or 2.5 ATR below the best price, whichever is higher (shorts don't
                      exist in delivery)
    without that data, 1R behind the best price
The same function runs in the lab (bar by bar, only on information up to the previous bar) and live, so a
style trails real money only if the lab showed trailing beat its fixed exits after charges.
"""
from __future__ import annotations

def _cost(product: str) -> float:
    """Round-trip charges as a share of price (costs.py, ~₹10k position, your brokerage setting included)."""
    from .costs import cost_pct
    return cost_pct(product if product in ("MIS", "BTST") else "CNC")
MIN_STEP = 0.001                           # don't move the broker's stop for less than 0.1% of the price


def level(side: str, entry: float, init_stop: float, best: float, cur_stop: float, product: str = "MIS",
          bar_low: float | None = None, bar_high: float | None = None, vwap: float | None = None,
          low10: float | None = None, atr: float | None = None) -> float:
    """The stop to use now (never looser than cur_stop). side: BUY (long) or SELL (short)."""
    r = abs(entry - init_stop)
    if r <= 0:
        return cur_stop
    cost = _cost(product)
    if side == "SELL":
        gain = entry - best
        new = cur_stop
        if gain >= r:
            new = min(new, entry * (1 - cost))
        if gain >= 1.5 * r:
            parts = [x for x in (bar_high, vwap) if x]
            struct = min(parts) if parts else best + r
            new = min(new, struct)
        return new
    gain = best - entry
    new = cur_stop
    if gain >= r:
        new = max(new, entry * (1 + cost))
    if gain >= 1.5 * r:
        if product == "MIS":
            parts = [x for x in (bar_low, vwap) if x]
        else:
            parts = [x for x in (low10, best - 2.5 * atr if atr else None) if x]
        struct = max(parts) if parts else best - r
        new = max(new, struct)
    return new


def worth_moving(side: str, cur_stop: float, new_stop: float, ltp: float) -> bool:
    """Tighter by at least 0.1% and still on the right side of the price (else the stop would fire at once)."""
    if side == "SELL":
        return new_stop < cur_stop * (1 - MIN_STEP) and new_stop > ltp * (1 + MIN_STEP)
    return new_stop > cur_stop * (1 + MIN_STEP) and new_stop < ltp * (1 - MIN_STEP)


def move_at_broker(kite, product: str, stop_ref: str, side: str, qty: int, symbol: str, new_stop: float,
                   ltp: float, target: float | None = None, broker: str = "zerodha") -> None:
    """Change the exchange-side stop in place (no moment without a stop). Raises if the broker refuses."""
    exit_side = "BUY" if side == "SELL" else "SELL"
    if product == "MIS":
        px = round(new_stop * (1.005 if exit_side == "BUY" else 0.995), 1)
        kite.modify_order(variety="regular", order_id=stop_ref, order_type="SL", quantity=qty,
                          trigger_price=round(new_stop, 2), price=px)
        return
    legs = [{"transaction_type": "SELL", "quantity": qty, "order_type": "LIMIT", "product": "CNC",
             "price": round(new_stop * 0.995, 1)}]
    triggers = [round(new_stop, 2)]
    kind = "single"
    if target:
        legs.append({"transaction_type": "SELL", "quantity": qty, "order_type": "LIMIT", "product": "CNC",
                     "price": target})
        triggers, kind = [round(new_stop, 2), target], "two-leg"
    gid = str(stop_ref) if broker == "dhan" else int(stop_ref)
    kite.modify_gtt(trigger_id=gid, trigger_type=kind, tradingsymbol=symbol, exchange="NSE",
                    trigger_values=triggers, last_price=ltp, orders=legs)


# ------------------------------------------------------------------ live context (prices Kamao already has)
_CTX: dict = {}


def context(data, symbol: str, product: str, now) -> dict:
    """What level() needs beyond the price: intraday -> VWAP and the last completed 15-minute bar (cached per
    15-minute bucket); delivery -> 10-day low and ATR from the stored daily candles. Missing pieces are left out
    (level() then trails 1R behind the best price)."""
    import datetime as dt
    import pandas as pd
    ist = now.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30)))
    key = (symbol, product, ist.date(), ist.hour, ist.minute // 15 if product == "MIS" else 0)
    if key in _CTX:
        return _CTX[key]
    out: dict = {}
    try:
        from .kite.sync import candles, sync_history
        if product == "MIS":
            if data is not None:
                q = data.quote([f"NSE:{symbol}"]).get(f"NSE:{symbol}", {})
                if q.get("average_price"):
                    out["vwap"] = float(q["average_price"])
                sync_history(data, symbol, "15minute", start=ist.date())
            b = candles(symbol, "15minute")
            b = b.assign(date=pd.to_datetime(b.date))
            if b.date.dt.tz is not None:
                b["date"] = b.date.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            done = b[(b.date.dt.date == ist.date()) & (b.date + pd.Timedelta(minutes=15) <= ist.replace(tzinfo=None))]
            if len(done):
                out.update(bar_low=float(done.low.iat[-1]), bar_high=float(done.high.iat[-1]))
        else:
            d = candles(symbol, "day").sort_values("date")
            d = d[pd.to_datetime(d.date).dt.date < ist.date()]
            if len(d) >= 15:
                tr = pd.concat([d.high - d.low, (d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs()], axis=1)
                out.update(low10=float(d.low.tail(10).min()), atr=float(tr.max(axis=1).tail(14).mean()))
    except Exception:
        pass
    if len(_CTX) > 500:
        _CTX.clear()
    _CTX[key] = out
    return out
