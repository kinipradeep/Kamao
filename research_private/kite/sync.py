"""Data sync from Kite into the private DB: instruments, incremental candles, quotes, portfolio."""
from __future__ import annotations
import datetime as dt
import logging
import pandas as pd
from sqlalchemy import func, select
from .store import Candle, Instrument, Session, Snapshot, init_db

log = logging.getLogger("kite.sync")
# Max days per historical request, per Kite docs.
MAX_DAYS = {"minute": 60, "3minute": 100, "5minute": 100, "10minute": 100, "15minute": 200,
            "30minute": 200, "60minute": 400, "day": 2000}
DEFAULT_START = {"day": 3650, "60minute": 730, "15minute": 365, "5minute": 180, "minute": 60}


def sync_instruments(kite, exchanges=("NSE", "BSE")) -> int:
    """Kite recommends caching the instrument dump daily rather than calling it per request."""
    init_db()
    today, n = dt.date.today(), 0
    with Session() as s:
        for ex in exchanges:
            for r in kite.instruments(ex):
                is_equity = r.get("segment") == ex and r.get("instrument_type") == "EQ"
                if not (is_equity or r.get("segment") == "INDICES"):
                    continue                     # skip F&O, currency, etc. (equities + indices only)
                row = s.get(Instrument, r["instrument_token"]) or Instrument(instrument_token=r["instrument_token"])
                row.exchange, row.tradingsymbol, row.name = r["exchange"], r["tradingsymbol"], r.get("name")
                row.segment, row.instrument_type = r["segment"], r.get("instrument_type") or "IDX"
                row.lot_size, row.tick_size = r.get("lot_size"), r.get("tick_size")
                row.expiry = r.get("expiry") or None
                row.updated_on = today
                s.add(row)
                n += 1
        s.commit()
    return n


def token_for(symbol: str, exchange: str = "NSE") -> int:
    with Session() as s:
        t = s.scalar(select(Instrument.instrument_token).where(Instrument.tradingsymbol == symbol,
                                                              Instrument.exchange == exchange))
        if t is None and exchange == "NSE":       # indices live under segment INDICES on NSE
            t = s.scalar(select(Instrument.instrument_token).where(Instrument.tradingsymbol == symbol,
                                                                  Instrument.segment == "INDICES"))
    if t is None:
        raise KeyError(f"{exchange}:{symbol} not in instruments — run `sync-instruments` first")
    return int(t)


def sync_history(kite, symbol: str, interval: str = "day", exchange: str = "NSE",
                 start: dt.date | None = None, today: dt.date | None = None) -> int:
    """Incremental: resumes from the last stored candle, chunked to Kite's per-request limits."""
    init_db()
    tok = token_for(symbol, exchange)
    today = today or dt.date.today()
    with Session() as s:
        last = s.scalar(select(func.max(Candle.ts)).where(Candle.instrument_token == tok, Candle.interval == interval))
    frm = (last.date() if last else (start or today - dt.timedelta(days=DEFAULT_START.get(interval, 365))))
    step, n = dt.timedelta(days=MAX_DAYS[interval] - 1), 0
    while frm <= today:
        to = min(frm + step, today)
        rows = kite.historical_data(tok, frm, to, interval)
        with Session() as s:
            for r in rows:
                ts = pd.Timestamp(r["date"]).tz_localize(None).to_pydatetime() if pd.Timestamp(r["date"]).tzinfo \
                    else pd.Timestamp(r["date"]).to_pydatetime()
                c = s.scalar(select(Candle).where(Candle.instrument_token == tok, Candle.interval == interval,
                                                  Candle.ts == ts))
                if c is None:
                    c = Candle(instrument_token=tok, interval=interval, ts=ts)
                    n += 1
                c.open, c.high, c.low, c.close = r["open"], r["high"], r["low"], r["close"]
                c.volume, c.oi = r.get("volume", 0), r.get("oi")
                s.add(c)
            s.commit()
        frm = to + dt.timedelta(days=1)
    return n


def candles(symbol: str, interval: str = "day", exchange: str = "NSE") -> pd.DataFrame:
    tok = token_for(symbol, exchange)
    with Session() as s:
        rows = s.execute(select(Candle.ts, Candle.open, Candle.high, Candle.low, Candle.close, Candle.volume)
                         .where(Candle.instrument_token == tok, Candle.interval == interval)
                         .order_by(Candle.ts)).all()
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])


def quotes(kite, symbols: list[str], exchange: str = "NSE") -> pd.DataFrame:
    out = []
    keys = [f"{exchange}:{s}" for s in symbols]
    for i in range(0, len(keys), 500):
        for key, q in kite.quote(keys[i:i + 500]).items():
            prev = q.get("ohlc", {}).get("close") or None
            out.append({"symbol": key.split(":", 1)[1], "ltp": q["last_price"], "prev_close": prev,
                        "chg_pct": (q["last_price"] / prev - 1) * 100 if prev else None,
                        "volume": q.get("volume"), "upper_circuit": q.get("upper_circuit_limit"),
                        "lower_circuit": q.get("lower_circuit_limit")})
    return pd.DataFrame(out)


def _clean(obj):
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    if isinstance(obj, (dt.date, dt.datetime)):
        return obj.isoformat()
    return obj


def snapshot_portfolio(kite, account_id: int | None = None) -> dict:
    init_db()
    data = {"holdings": kite.holdings(), "positions": kite.positions(), "margins": kite.margins()}
    with Session() as s:
        for kind, d in data.items():
            s.add(Snapshot(kind=kind, account_id=account_id, data=_clean(d)))
        s.commit()
    return {k: len(v) if isinstance(v, list) else len(v.get("net", v)) for k, v in data.items()}


def latest_snapshot(kind: str, account_id: int | None = None):
    init_db()
    acct = Snapshot.account_id.is_(None) if account_id is None else Snapshot.account_id == account_id
    with Session() as s:
        row = s.scalar(select(Snapshot).where(Snapshot.kind == kind, acct).order_by(Snapshot.taken_at.desc()).limit(1))
    return (row.data, row.taken_at) if row else (None, None)


def holdings_frame(account_id: int | None = None) -> pd.DataFrame:
    data, _ = latest_snapshot("holdings", account_id)
    if not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    df["qty"] = df["quantity"] + df.get("t1_quantity", 0)
    df["invested"] = df["qty"] * df["average_price"]
    df["value"] = df["qty"] * df["last_price"]
    df["pnl"] = df["value"] - df["invested"]
    df["pnl_pct"] = df["pnl"] / df["invested"].where(df["invested"] > 0) * 100
    df["weight_pct"] = df["value"] / df["value"].sum() * 100
    return df[["tradingsymbol", "exchange", "isin", "qty", "average_price", "last_price", "invested", "value",
               "pnl", "pnl_pct", "day_change_percentage", "weight_pct"]].sort_values("value", ascending=False)
