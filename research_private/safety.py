"""One safety check for every stock Kamao suggests or buys (owner decision, 30 Dec 2026, after several
recommended stocks locked at their lower circuits, where no stop-loss can sell).

A long is left out, whatever its score, when its daily candles show any of these:
  * a close at the lower circuit in the last 10 sessions
  * a fall of 15% or more over 5 sessions, or 9% or more in one day in the last 10
  * 20% or more under its 3-month high
  * two or more closes at the upper circuit in the last 10 sessions (locked runs tend to unwind locked)
  * 35% or more above its 50-day average
  * a typical day's trading under Rs 5 crore (median of 20 days, so one busy day can't hide a thin stock)
or its live quote shows a circuit band of about 5% or less, a price within 2% of the lower circuit, or a price
at the upper circuit. A split or bonus that the stored candles don't reflect also looks like a fall: the stock is
left out until its history is right, which is the safe side.
The lab applies the same columns, so a strategy is only passed on the trades it would really take.
"""
from __future__ import annotations
import os
import pandas as pd

RULES = "safe-1"                 # lab results saved under older entry rules don't unlock real money
RECENT = 10
MIN_VALUE_CR = float(os.getenv("SCAN_MIN_VALUE_CR", "5"))
NARROW_BAND = 0.055
REASONS = {
    "lower_circuit": "closed at its lower circuit in the last 10 sessions",
    "sharp_fall": "fell 15% in a week, or 9% in a day, recently",
    "broken": "20% or more under its 3-month high",
    "circuit_run": "two or more upper-circuit closes in the last 10 sessions",
    "stretched": "35% or more above its 50-day average",
    "thin": f"usually trades under ₹{MIN_VALUE_CR:g} crore a day",
}


def columns(d: pd.DataFrame) -> pd.DataFrame:
    """One True/False column per reason, for every day, using only data known at that day's close."""
    c, h, l = d.close.astype(float), d.high.astype(float), d.low.astype(float)
    chg = c.pct_change(fill_method=None)
    at = lambda sign: pd.concat([(chg - sign * b).abs() <= 0.0025 for b in (0.05, 0.10, 0.20)], axis=1).any(axis=1)
    low_lock = at(-1) & (c <= l * 1.0005)
    up_lock = at(1) & (c >= h * 0.9995)
    recent = lambda s: s.astype(float).rolling(RECENT, min_periods=1).sum()
    return pd.DataFrame({
        "lower_circuit": recent(low_lock) >= 1,
        "sharp_fall": (recent(chg <= -0.09) >= 1) | (c / c.shift(5) - 1 <= -0.15),
        "broken": c <= c.rolling(63, min_periods=1).max() * 0.80,
        "circuit_run": recent(up_lock) >= 2,
        "stretched": c >= c.rolling(50).mean() * 1.35,
        "thin": (c * d.volume.astype(float)).rolling(20, min_periods=1).median() / 1e7 < MIN_VALUE_CR,
    }, index=d.index)


def unsafe(d: pd.DataFrame) -> pd.Series:
    return columns(d).any(axis=1)


def problems(px: pd.DataFrame | None, quote: dict | None = None) -> list[str]:
    """Why this stock must not be bought now ([] = no objection). No candles means no answer, so it's left out."""
    if px is None or not len(px):
        return ["no price history to check"]
    last = columns(px.sort_values("date").tail(90)).iloc[-1]
    return [REASONS[k] for k in REASONS if bool(last[k])] + quote_problems(quote)


def _num(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None                 # also False for NaN


def quote_problems(q: dict | None) -> list[str]:
    """From a Kite quote, or intraday.live_quotes' flat row."""
    q = q or {}
    ltp = _num(q.get("last_price") or q.get("ltp"))
    lo = _num(q.get("lower_circuit_limit") or q.get("lower_circuit"))
    hi = _num(q.get("upper_circuit_limit") or q.get("upper_circuit"))
    out = []
    if lo and hi and (hi - lo) / (hi + lo) <= NARROW_BAND:
        out.append("in a circuit band of about 5% or less: it can lock and trap you")
    elif ltp and lo and ltp <= lo * 1.02:
        out.append("within 2% of today's lower circuit")
    if ltp and hi and ltp >= hi * 0.995:
        out.append("at the upper circuit: there may be no sellers")
    return out


def locked_down(low: float, high: float, close: float, prev_close: float) -> bool:
    """The stock never traded above its low all day and fell: a sell order would not have filled."""
    return high <= low * 1.0005 and close < prev_close * 0.985
