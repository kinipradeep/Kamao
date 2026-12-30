"""How likely is it that a backtest looks good only because many were tried? (owner decision, 30 Dec 2026)

Test 40 useless strategies and the best one will look excellent. The deflated Sharpe ratio (Bailey & Lopez de Prado, 2014)
raises the bar with the number of tries, and allows for a short record, fat tails and lopsided returns. It gives the
chance that the strategy really beats zero after charges, given how many were tried. Real money needs 95%.
  * Trades on overlapping days aren't separate evidence, so they are averaged by day (day trades), week (BTST) or two
    weeks (swing), and what correlation is left is allowed for. Momentum is judged on its monthly lead over NIFTY.
  * Every distinct strategy ever tested counts, including each screen's conditions. The list only grows; running the same
    test again next week doesn't add to it.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import math
import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, skew

NEEDED = 0.95
MIN_PERIODS = 20
RULES = "luck-1"
PERIOD = {"intraday": "D", "btst": "W", "swing": "2W"}


def periods(trades: list[dict], style: str) -> list[float]:
    """Average net return per period, in order; periods without a trade are left out."""
    if not trades:
        return []
    d = pd.Series([t["net"] for t in trades], index=pd.to_datetime([t["date"] for t in trades]))
    if d.index.tz is not None:
        d.index = d.index.tz_localize(None)
    return [float(x) for x in d.resample(PERIOD[style]).mean().dropna()]


def evidence(r: list[float]) -> dict:
    x = np.asarray(r, float)
    if len(x) < MIN_PERIODS or x.std(ddof=1) <= 1e-12:
        return {"n": int(len(x))}
    y = x - x.mean()
    rho = float(np.clip((y[1:] * y[:-1]).sum() / (y ** 2).sum(), 0.0, 0.9))       # only ever counts against it
    return {"n": int(len(x)), "sr": float(x.mean() / x.std(ddof=1)), "skew": float(skew(x)),
            "kurt": float(kurtosis(x, fisher=False)), "n_eff": float(len(x) * (1 - rho) / (1 + rho))}


def confidence(e: dict, tries: int) -> float | None:
    """The chance (0-1) that the edge is real after `tries` strategies; None when there is too little to judge."""
    n = e.get("n_eff") or 0
    if "sr" not in e or n < MIN_PERIODS / 2:
        return None
    sr, k = e["sr"], max(int(tries), 1)
    g = 0.5772156649
    best = 0.0 if k == 1 else ((1 - g) * norm.ppf(1 - 1 / k) + g * norm.ppf(1 - 1 / (k * math.e))) / math.sqrt(n - 1)
    spread = max(1 - e["skew"] * sr + (e["kurt"] - 1) / 4 * sr ** 2, 0.05)
    return float(norm.cdf((sr - best) * math.sqrt(n - 1) / math.sqrt(spread)))


def key(name: str, detail=None) -> str:
    if detail is None:
        return name[:80]
    return f"{name}:{hashlib.sha256(json.dumps(detail, sort_keys=True, default=str).encode()).hexdigest()[:24]}"


def record(keys) -> int:
    """Remember every strategy tried and return how many distinct ones there have ever been."""
    from sqlalchemy import func, select
    from .kite.store import LabResult, Session, StrategyTrial, init_db
    init_db()
    with Session() as s:
        have = set(s.scalars(select(StrategyTrial.key)))
        old = {key(f"{r}|{(m or {}).get('rules') or 'first'}") for r, m in s.execute(select(LabResult.strategy, LabResult.metrics))
               if not r.startswith("decision_") and (m or {}).get("judge") is None}
        for k in (set(keys) | old) - have:
            s.add(StrategyTrial(key=k, first_at=dt.datetime.now(dt.timezone.utc)))
        s.commit()
        return s.scalar(select(func.count(StrategyTrial.key))) or 0


def judge(ok: bool, m: dict, tries: int) -> tuple[bool, dict]:
    """Adds the verdict to one lab result. basic: what the older rules said."""
    c = confidence(m.get("evidence") or {}, tries)
    m = {**m, "judge": RULES, "basic": bool(ok), "tries": tries, "confidence": c}
    return bool(ok and c is not None and c >= NEEDED), m
