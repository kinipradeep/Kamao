"""Screener builder: Chartink-style conditions on daily indicators, saved in the app, run with every scan.

A screen is a list of conditions that must ALL hold, each  <left> <op> <mult> x <right>, e.g.
  close > 1.0 x sma50 · vol_ratio >= 2 · rsi14 crosses_above 50 · dist_52wh >= -0.05
<right> is another field or a number. Fields are computed by lab.frame (no look-ahead), so the same screen
can be shown on today's data, fed into the Recommendations scan, and backtested in the lab.
"""
from __future__ import annotations
import datetime as dt
import re
import pandas as pd
from sqlalchemy import select

FIELDS = {
    "close": "Close", "open": "Open", "high": "High", "low": "Low", "volume": "Volume",
    "sma5": "5-day average", "sma20": "20-day average", "sma50": "50-day average", "sma150": "150-day average",
    "sma200": "200-day average", "ema20": "20-day EMA", "rsi2": "RSI (2)", "rsi14": "RSI (14)",
    "atr_pct": "Daily range % (ATR)", "vol_ratio": "Volume vs 20-day average (x)", "prior_high20": "Previous 20-day high",
    "low10": "10-day low", "hi52": "52-week high", "lo52": "52-week low", "ret_1m": "1-month return",
    "ret_3m": "3-month return", "ret_6m": "6-month return", "chg_pct": "Change today %", "gap_pct": "Gap at open %",
    "close_in_range": "Close position in day's range (0-1)", "value_cr": "Traded value ₹ Cr/day (20-day avg)",
    "sma200_slope": "200-day average slope (20 days)", "dist_52wh": "Distance from 52-week high",
    "rs_3m": "3-month return vs NIFTY", "rs_6m": "6-month return vs NIFTY",
}
OPS = {">": "greater than", ">=": "at least", "<": "less than", "<=": "at most",
       "crosses_above": "crosses above", "crosses_below": "crosses below"}
PRESETS = {
    "Volume breakout": [{"left": "close", "op": ">", "right": "prior_high20"}, {"left": "vol_ratio", "op": ">=", "right": 2},
                        {"left": "close", "op": ">", "right": "sma50"}],
    "Near 52-week high": [{"left": "dist_52wh", "op": ">=", "right": -0.03}, {"left": "rs_3m", "op": ">", "right": 0},
                          {"left": "value_cr", "op": ">=", "right": 10}],
    "Pullback to 20 EMA": [{"left": "sma50", "op": ">", "right": "sma200"}, {"left": "low", "op": "<=", "right": "ema20", "mult": 1.01},
                           {"left": "close", "op": ">", "right": "ema20"}, {"left": "rsi14", "op": "<=", "right": 60}],
    "Oversold in uptrend": [{"left": "close", "op": ">", "right": "sma200"}, {"left": "rsi2", "op": "<", "right": 10}],
    "Golden cross": [{"left": "sma50", "op": "crosses_above", "right": "sma200"}],
    "RSI momentum turn": [{"left": "rsi14", "op": "crosses_above", "right": 50}, {"left": "close", "op": ">", "right": "sma200"}],
}


class ScreenError(ValueError):
    pass


def validate(conditions: list[dict]) -> list[dict]:
    if not conditions or len(conditions) > 12:
        raise ScreenError("Use 1 to 12 conditions")
    out = []
    for c in conditions:
        left, op, right = c.get("left"), c.get("op"), c.get("right")
        if left not in FIELDS or op not in OPS:
            raise ScreenError(f"Unknown field or condition: {left} {op}")
        if isinstance(right, str) and right not in FIELDS:
            try:
                right = float(right)
            except ValueError as e:
                raise ScreenError(f"'{right}' is neither a field nor a number") from e
        if not isinstance(right, (int, float, str)):
            raise ScreenError("Each condition needs a value or a field on the right")
        try:
            mult = float(c.get("mult", 1) or 1)
        except (TypeError, ValueError) as e:
            raise ScreenError("Multiplier must be a number") from e
        if not 0 < mult <= 100:
            raise ScreenError("Multiplier must be between 0 and 100")
        out.append({"left": left, "op": op, "right": right, "mult": mult})
    return out


def evaluate(d: pd.DataFrame, conditions: list[dict]) -> pd.Series:
    """Boolean series: True on days when every condition holds (uses lab.frame columns)."""
    mask = pd.Series(True, index=d.index)
    for c in conditions:
        lhs = d[c["left"]]
        rhs = (d[c["right"]] if isinstance(c["right"], str) else pd.Series(float(c["right"]), index=d.index)) * c.get("mult", 1)
        op = c["op"]
        if op == ">":
            m = lhs > rhs
        elif op == ">=":
            m = lhs >= rhs
        elif op == "<":
            m = lhs < rhs
        elif op == "<=":
            m = lhs <= rhs
        elif op == "crosses_above":
            m = (lhs > rhs) & (lhs.shift(1) <= rhs.shift(1))
        else:
            m = (lhs < rhs) & (lhs.shift(1) >= rhs.shift(1))
        mask &= m.fillna(False)
    return mask


def describe(conditions: list[dict]) -> str:
    parts = []
    for c in conditions:
        right = FIELDS.get(c["right"], c["right"]) if isinstance(c["right"], str) else f"{c['right']:g}"
        mult = f"{c.get('mult', 1):g} x " if c.get("mult", 1) != 1 else ""
        parts.append(f"{FIELDS[c['left']]} {OPS[c['op']]} {mult}{right}")
    return " AND ".join(parts)


def matches(conditions: list[dict], frames: dict[str, pd.DataFrame]) -> list[str]:
    """Stocks for which the screen holds on their latest day."""
    out = []
    for sym, d in frames.items():
        if len(d) and bool(evaluate(d.tail(3), conditions).iat[-1]):
            out.append(sym)
    return sorted(out)


# ------------------------------------------------------------------ storage
def save(name: str, conditions: list[dict], active: bool = True) -> "object":
    from .kite.store import Screen, Session, init_db
    name = re.sub(r"[^A-Za-z0-9 _\-]", "", name or "").strip()[:40]
    if not name:
        raise ScreenError("Give the screen a name")
    conds = validate(conditions)
    init_db()
    with Session() as s:
        sc = s.scalar(select(Screen).where(Screen.name == name)) or Screen(name=name)
        sc.conditions, sc.active = conds, active
        s.add(sc)
        s.commit()
        return sc


def all_screens() -> list:
    from .kite.store import Screen, Session, init_db
    init_db()
    with Session() as s:
        return s.scalars(select(Screen).order_by(Screen.name)).all()


def delete(screen_id: int) -> None:
    from .kite.store import Screen, Session
    with Session() as s:
        sc = s.get(Screen, screen_id)
        if sc:
            s.delete(sc)
            s.commit()


def run_active(frames: dict[str, pd.DataFrame]) -> dict[str, set[str]]:
    """Run every active screen on today's data; returns lists for the Recommendations scan."""
    from .kite.store import Screen, Session, init_db
    init_db()
    out = {}
    with Session() as s:
        for sc in s.scalars(select(Screen).where(Screen.active)):
            syms = matches(sc.conditions, frames)
            sc.last_symbols, sc.last_run_at = syms, dt.datetime.now(dt.timezone.utc)
            out[f"Screen {sc.name}"[:24]] = set(syms)
        s.commit()
    return out


def backtest(conditions: list[dict], frames: dict[str, pd.DataFrame]) -> tuple[bool, dict]:
    """Buy the next open after the screen fires; swing exits (stop 10-day low / 1.5 ATR max 8%, 2R, 10 days). Every
    distinct set of conditions tried counts towards the luck test."""
    from . import lab, luck
    conds = validate(conditions)
    ok, m = lab.run_daily("swing_breakout", frames, signal_override=lambda d: evaluate(d, conds))
    return luck.judge(ok, m, luck.record([luck.key("screen", conds)]))
