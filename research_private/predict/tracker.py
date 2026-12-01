"""Live scoreboard: freeze every forecast when it's made, score it when its horizon matures.

This is the only fair test for LLM views: models have read the internet up to their training
cutoff, so back-testing them on past dates leaks the answers. Only forecasts made *before* the
outcome count. Blending gives a source weight only after it has proven itself live.
"""
from __future__ import annotations
import datetime as dt
import numpy as np
import pandas as pd
from sqlalchemy import select
from ..kite.store import PredictionLog, Session, init_db

MIN_MATURED = 60          # forecasts a source needs before it can carry weight in the blend


def log(preds: pd.DataFrame, source: str, made_on: dt.date, horizons=(5, 20), rationale: dict | None = None) -> int:
    init_db()
    n = 0
    with Session() as s:
        for r in preds.itertuples(index=False):
            for h in horizons:
                p = getattr(r, f"p_up_{h}d", None)
                if p is None or pd.isna(p):
                    continue
                exists = s.scalar(select(PredictionLog.id).where(
                    PredictionLog.made_on == made_on, PredictionLog.symbol == r.symbol,
                    PredictionLog.horizon == h, PredictionLog.source == source))
                if exists:
                    continue
                g = lambda k: (float(getattr(r, k)) / 100 if hasattr(r, k) and pd.notna(getattr(r, k)) else None)
                s.add(PredictionLog(made_on=made_on, symbol=r.symbol, horizon=h, source=source, p_up=float(p),
                                    q10=g(f"low_pct_{h}d"), q50=g(f"exp_pct_{h}d"), q90=g(f"high_pct_{h}d"),
                                    entry_close=float(r.close),
                                    rationale=(rationale or {}).get(r.symbol)))
                n += 1
        s.commit()
    return n


def evaluate(prices: dict[str, pd.DataFrame]) -> int:
    """Fill realized returns for forecasts whose horizon (in trading days) has passed."""
    init_db()
    n = 0
    with Session() as s:
        for row in s.scalars(select(PredictionLog).where(PredictionLog.realized.is_(None))):
            px = prices.get(row.symbol)
            if px is None:
                continue
            d = px.sort_values("date").reset_index(drop=True)
            dates = pd.to_datetime(d.date).dt.date
            after = d[dates > row.made_on]
            if len(after) >= row.horizon:
                exit_close = float(after.close.iloc[row.horizon - 1])
                row.realized = exit_close / row.entry_close - 1
                row.matured_on = dates[after.index[row.horizon - 1]]
                n += 1
        s.commit()
    return n


def scoreboard() -> pd.DataFrame:
    init_db()
    with Session() as s:
        rows = s.execute(select(PredictionLog.source, PredictionLog.horizon, PredictionLog.p_up, PredictionLog.q10,
                                PredictionLog.q50, PredictionLog.q90, PredictionLog.realized)
                         .where(PredictionLog.realized.is_not(None))).all()
    if not rows:
        return pd.DataFrame(columns=["source", "horizon", "n", "brier", "hit_rate", "coverage80", "avg_ret_when_p>0.6"])
    df = pd.DataFrame(rows, columns=["source", "horizon", "p", "q10", "q50", "q90", "r"])
    df["up"] = (df.r > 0).astype(float)
    out = []
    for (src, h), g in df.groupby(["source", "horizon"]):
        cov = ((g.r >= g.q10) & (g.r <= g.q90)).mean() if g.q10.notna().all() else np.nan
        hi = g[g.p > 0.6]
        out.append({"source": src, "horizon": h, "n": len(g), "brier": ((g.p - g.up) ** 2).mean(),
                    "hit_rate": ((g.p > 0.5) == (g.up == 1)).mean(), "coverage80": cov,
                    "avg_ret_when_p>0.6": hi.r.mean() * 100 if len(hi) else np.nan})
    return pd.DataFrame(out).sort_values(["horizon", "brier"])


def blend_weights(horizon: int) -> dict[str, float]:
    """Inverse-Brier weights over sources with enough live history; quant always included."""
    sb = scoreboard()
    sb = sb[(sb.horizon == horizon) & (sb.n >= MIN_MATURED)]
    w = {r.source: 1 / max(r.brier, 1e-3) for r in sb.itertuples()}
    if "quant" in w:
        quant_brier = 1 / w["quant"]
        w = {k: v for k, v in w.items() if k == "quant" or 1 / v < quant_brier}   # must beat quant to count
    else:
        w = {"quant": 1.0}
    total = sum(w.values())
    return {k: v / total for k, v in w.items()}
