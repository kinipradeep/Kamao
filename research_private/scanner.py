"""Market scanner: find stocks that qualify for a trade today, the way Chartink scans do, but computed
here from Zerodha (Kite) daily candles, plus your own Screener / Chartink lists.

1. Universe   every NSE equity in Kite's instrument list, ranked by today's traded value (one quote
              call per 500 symbols); keep the most liquid SCAN_UNIVERSE_SIZE (default 500) priced
              above SCAN_MIN_PRICE with at least SCAN_MIN_VALUE_CR crore traded. Saved for the day.
2. History    daily candles topped up incrementally into the private DB (first run ~2 years each).
3. Setups     technical scans per stock, tagged short-term (days to weeks) or long-term (months).
4. Lists      symbols from your saved Screener / Chartink screens (daily browser capture or pasted
              into the private app) are added as candidates with the screen name as the reason.
Personal research for the account holder only.
"""
from __future__ import annotations
import datetime as dt
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from typing import Callable
import numpy as np
import pandas as pd
from .kite import settings

log = logging.getLogger("scanner")
UNIVERSE_SIZE = int(os.getenv("SCAN_UNIVERSE_SIZE", "500"))
MIN_PRICE = float(os.getenv("SCAN_MIN_PRICE", "20"))
MIN_VALUE_CR = float(os.getenv("SCAN_MIN_VALUE_CR", "5"))          # ₹ crore traded per day
HISTORY_DAYS = 750
UNIVERSE_FILE = settings.PRIVATE_DIR / "scan_universe.json"
MIN_BARS = 230          # 200-day average + its 20-day slope need ~221 sessions
ODD_SERIES = re.compile(r"-(BE|BZ|BL|SM|ST|GB|SG|IV|RR|TB|E\d|N\d|[A-Z]\d)$")


# ------------------------------------------------------------------ universe
class NoQuotes(RuntimeError):
    """Zerodha gave no prices: shown on the page with Zerodha's own reason."""


PLAN_HINT = ("Live quotes and candles need the paid Kite Connect plan on the app they come from (the free "
             "Personal plan has no market data). Kamao uses the kamao.env app (KITE_API_KEY) when it's logged in "
             "today - Home -> 'Log in for market data' - and otherwise your own account's app.")


def build_universe(kite, size: int = UNIVERSE_SIZE) -> list[str]:
    """Most liquid NSE equities today (by ltp x volume). Needs a Kite session."""
    from sqlalchemy import select
    from .kite.store import Instrument, Session, init_db
    from .kite.sync import sync_instruments
    init_db()
    with Session() as s:
        fresh = s.scalar(select(Instrument.updated_on).where(Instrument.exchange == "NSE").limit(1))
    if fresh != dt.date.today():
        sync_instruments(kite, ("NSE",))
    with Session() as s:
        syms = sorted(s.scalars(select(Instrument.tradingsymbol).where(
            Instrument.exchange == "NSE", Instrument.segment == "NSE", Instrument.instrument_type == "EQ")))
    syms = [x for x in syms if not ODD_SERIES.search(x)]      # keep EQ series (BAJAJ-AUTO yes, XYZ-BE / SGB no)
    if not syms:
        raise NoQuotes("Couldn't load Zerodha's NSE instrument list, so there are no stocks to scan. "
                       "Check that you're logged in to Zerodha today.")
    from . import safety
    rows, errors = [], []
    for i in range(0, len(syms), 500):
        keys = [f"NSE:{x}" for x in syms[i:i + 500]]
        try:
            for key, q in kite.quote(keys).items():
                ltp, vol = q.get("last_price") or 0, q.get("volume") or 0
                rows.append((key.split(":", 1)[1], ltp, ltp * vol / 1e7, bool(safety.quote_problems(q))))
        except Exception as e:                                            # one bad chunk shouldn't stop the scan
            log.warning("quote chunk %d failed: %s", i, e)
            errors.append(f"{type(e).__name__}: {e}")
    if not rows:
        raise NoQuotes(f"Zerodha returned no prices for {len(syms)} NSE stocks"
                       f" ({(errors[0] if errors else 'empty answer')[:200]}). {PLAN_HINT}")
    df = pd.DataFrame(rows, columns=["symbol", "ltp", "value_cr", "unsafe"])
    df = df[(df.ltp >= MIN_PRICE) & (df.value_cr >= MIN_VALUE_CR)].sort_values("value_cr", ascending=False)
    df = df[~df.unsafe.astype(bool)]              # locked at a circuit, or in a narrow band: can't be exited reliably
    out = df.symbol.head(size).tolist()
    if out:                                       # never overwrite a good universe with an empty one
        UNIVERSE_FILE.write_text(json.dumps({"date": str(dt.date.today()), "symbols": out}))
    return out


def saved_universe() -> list[str]:
    if UNIVERSE_FILE.exists():
        try:
            return json.loads(UNIVERSE_FILE.read_text())["symbols"]
        except (ValueError, KeyError):
            pass
    return []


def refresh_history(kite, symbols: list[str]) -> int:
    """Incremental daily candles for every symbol (Kite allows 3 history calls/second)."""
    from .kite.sync import sync_history
    start = dt.date.today() - dt.timedelta(days=HISTORY_DAYS)
    n = 0
    for i, sym in enumerate(symbols, 1):
        try:
            n += sync_history(kite, sym, "day", start=start)
        except Exception as e:
            log.warning("history %s: %s", sym, e)
        if i % 50 == 0:
            log.info("history %d/%d", i, len(symbols))
    return n


def load_prices(symbols: list[str]) -> dict[str, pd.DataFrame]:
    from .kite.sync import candles
    out = {}
    for sym in symbols:
        try:
            df = candles(sym, "day")
        except KeyError:
            continue
        if len(df) >= MIN_BARS:
            out[sym] = df
    return out


# ------------------------------------------------------------------ indicators
def _rsi(c: pd.Series, n: int) -> float:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    return float(100 - 100 / (1 + up / dn)) if dn > 0 else 100.0


def indicators(px: pd.DataFrame, bench: pd.DataFrame | None = None) -> dict | None:
    """Everything the setups and the AI review need, from one stock's daily candles."""
    d = px.sort_values("date").reset_index(drop=True)
    if len(d) < MIN_BARS:
        return None
    o, h, l, c, v = d.open, d.high, d.low, d.close, d.volume.astype(float)
    last = float(c.iloc[-1])
    sma = lambda n: float(c.rolling(n).mean().iloc[-1])
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[-1])
    ema20 = float(c.ewm(span=20, adjust=False).mean().iloc[-1])
    sma200_series = c.rolling(200).mean()
    yr = d.tail(250)
    ret = lambda n: float(last / c.iloc[-1 - n] - 1) if len(c) > n else 0.0
    rs = {}
    if bench is not None and len(bench) > 130:
        b = bench.sort_values("date").close.reset_index(drop=True)
        rs = {n: ret(n) - float(b.iloc[-1] / b.iloc[-1 - n] - 1) for n in (63, 126)}
    rng = (h - l)
    body = (c - o)
    prev_body = body.iloc[-2]
    engulf = bool(prev_body < 0 and body.iloc[-1] > 0 and c.iloc[-1] >= o.iloc[-2] and o.iloc[-1] <= c.iloc[-2])
    lower_wick = min(o.iloc[-1], c.iloc[-1]) - l.iloc[-1]
    hammer = bool(rng.iloc[-1] > 0 and lower_wick >= 2 * abs(body.iloc[-1]) and
                  (h.iloc[-1] - max(o.iloc[-1], c.iloc[-1])) <= 0.3 * rng.iloc[-1])
    return {
        "close": last, "open": float(o.iloc[-1]), "high": float(h.iloc[-1]), "low": float(l.iloc[-1]),
        "date": str(pd.Timestamp(d.date.iloc[-1]).date()),
        "sma20": sma(20), "sma50": sma(50), "sma150": sma(150), "sma200": sma(200), "ema20": ema20,
        "sma200_slope": float(sma200_series.iloc[-1] / sma200_series.iloc[-21] - 1),
        "rsi14": _rsi(c, 14), "rsi2": _rsi(c, 2), "atr": atr, "atr_pct": atr / last * 100,
        "vol_ratio": float(v.iloc[-1] / max(v.iloc[-21:-1].mean(), 1)),
        "value_cr": float((c * v).tail(20).mean() / 1e7),
        "prior_high20": float(h.iloc[-21:-1].max()), "high55": float(h.iloc[-56:-1].max()),
        "low10": float(l.tail(10).min()), "low20": float(l.tail(20).min()),
        "hi52": float(yr.high.max()), "lo52": float(yr.low.min()),
        "ret_1m": ret(21), "ret_3m": ret(63), "ret_6m": ret(126),
        "rs_3m": rs.get(63, ret(63)), "rs_6m": rs.get(126, ret(126)),
        "nr7": bool(rng.iloc[-1] == rng.tail(7).min()), "inside_bar": bool(h.iloc[-1] < h.iloc[-2] and l.iloc[-1] > l.iloc[-2]),
        "bullish_engulfing": engulf, "hammer": hammer,
        "gap_pct": float(o.iloc[-1] / c.iloc[-2] - 1) * 100,
    }


# ------------------------------------------------------------------ setups
@dataclass(frozen=True)
class Setup:
    key: str
    label: str
    horizon: str                         # "short" (days-weeks) | "long" (months)
    test: Callable[[dict], bool]
    why: str


def _near(a, b, pct):
    return abs(a / b - 1) <= pct


SETUPS = [
    Setup("breakout_volume", "20-day breakout on volume", "short",
          lambda x: x["close"] > x["prior_high20"] and x["vol_ratio"] >= 1.5 and x["close"] > x["sma50"],
          "closed above its 20-day high on {vol_ratio:.1f}x average volume, above the 50-day average"),
    Setup("pullback_uptrend", "Pullback to 20 EMA in an uptrend", "short",
          lambda x: x["sma50"] > x["sma200"] and x["close"] > x["sma50"] and x["low"] <= x["ema20"] * 1.01
          and x["close"] > x["ema20"] and 40 <= x["rsi14"] <= 60,
          "dipped to its 20-day EMA and held, with the 50-day above the 200-day (RSI {rsi14:.0f})"),
    Setup("momentum_52wh", "Near 52-week high, outperforming", "short",
          lambda x: x["close"] >= 0.95 * x["hi52"] and x["rs_3m"] > 0 and x["close"] > x["sma50"],
          "within 5% of its 52-week high and ahead of NIFTY by {rs_3m:.0%} over 3 months"),
    Setup("oversold_in_uptrend", "Short-term oversold in an uptrend", "short",
          lambda x: x["close"] > x["sma200"] and x["rsi2"] < 10 and x["sma50"] > x["sma200"]
          and x["ret_1m"] > -0.10 and x["close"] >= 0.88 * x["prior_high20"],
          "2-day RSI {rsi2:.0f} (small dip, under 12% from its 20-day high) with the 50-day above the 200-day"),
    Setup("squeeze", "Volatility squeeze (NR7) in an uptrend", "short",
          lambda x: (x["nr7"] or x["inside_bar"]) and x["close"] > x["sma50"] > x["sma200"],
          "narrowest range of 7 days in an uptrend: often precedes a move"),
    Setup("reversal_candle", "Bullish reversal candle at support", "short",
          lambda x: (x["bullish_engulfing"] or x["hammer"]) and x["close"] > x["sma200"]
          and (_near(x["low"], x["sma50"], 0.03) or _near(x["low"], x["low20"], 0.01)),
          "bullish {pattern} near the 50-day average / 20-day low"),
    Setup("stage2_trend", "Stage-2 uptrend (trend template)", "long",
          lambda x: x["close"] > x["sma150"] > x["sma200"] and x["sma200_slope"] > 0 and x["sma50"] > x["sma150"]
          and x["close"] >= 1.3 * x["lo52"] and x["close"] >= 0.75 * x["hi52"],
          "price above rising 150/200-day averages, {from_low:.0%} above its 52-week low"),
    Setup("relative_strength_leader", "Relative-strength leader", "long",
          lambda x: x.get("rs_rank_6m", 0) >= 0.8 and x["close"] > x["sma200"],
          "top {rs_rank_pct:.0f}% of the scanned market by 6-month strength vs NIFTY"),
    Setup("quality_uptrend", "Quality business in an uptrend", "long",
          lambda x: (x.get("fund_score") or 0) >= 70 and x["close"] > x["sma200"],
          "fundamentals score {fund_score:.0f}/100 and above the 200-day average"),
]
SETUP_BY_KEY = {s.key: s for s in SETUPS}


def describe(setup: Setup, x: dict) -> str:
    vals = dict(x)
    vals.update(pattern="engulfing" if x.get("bullish_engulfing") else "hammer",
                from_low=x["close"] / x["lo52"] - 1, rs_rank_pct=(1 - x.get("rs_rank_6m", 0)) * 100 or 1,
                fund_score=x.get("fund_score") or 0)
    try:
        return setup.why.format(**vals)
    except (KeyError, ValueError):
        return setup.label


def scan(prices: dict[str, pd.DataFrame], bench: pd.DataFrame | None, fundamentals: dict[str, float] | None = None,
         lists: dict[str, set[str]] | None = None) -> pd.DataFrame:
    """One row per stock that passes at least one setup or appears in one of your lists."""
    feats = {}
    for sym, px in prices.items():
        try:
            x = indicators(px, bench)
        except Exception as e:
            log.warning("indicators %s: %s", sym, e)
            continue
        if x:
            x["fund_score"] = (fundamentals or {}).get(sym)
            feats[sym] = x
    if not feats:
        return pd.DataFrame()
    rs6 = pd.Series({k: v["rs_6m"] for k, v in feats.items()}).rank(pct=True)
    rs3 = pd.Series({k: v["rs_3m"] for k, v in feats.items()}).rank(pct=True)
    in_list = {}
    for name, syms in (lists or {}).items():
        for sym in syms:
            in_list.setdefault(sym, []).append(name)
    rows = []
    for sym, x in feats.items():
        x["rs_rank_6m"], x["rs_rank_3m"] = float(rs6[sym]), float(rs3[sym])
        hits = [s for s in SETUPS if _safe(s.test, x)]
        lists_hit = in_list.get(sym, [])
        if not hits and not lists_hit:
            continue
        rows.append({"symbol": sym, **x,
                     "short_setups": [s.key for s in hits if s.horizon == "short"],
                     "long_setups": [s.key for s in hits if s.horizon == "long"],
                     "setup_notes": [f"{s.label}: {describe(s, x)}" for s in hits],
                     "lists": lists_hit})
    return pd.DataFrame(rows)


def _safe(fn, x) -> bool:
    try:
        return bool(fn(x))
    except (KeyError, TypeError, ZeroDivisionError, ValueError):
        return False


def nan_to_none(v):
    return None if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))) else v


def clean(x: dict) -> dict:
    return {k: (nan_to_none(float(v)) if isinstance(v, (np.floating, float)) else
                bool(v) if isinstance(v, np.bool_) else v) for k, v in x.items()}
