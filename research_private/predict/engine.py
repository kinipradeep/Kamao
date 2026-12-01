"""Prediction engine.

Question it answers: "What's the probability this stock beats NIFTY 50 over the next
H trading days?" (default H=20, about one month). It's a cross-sectional ranking model, not a
price oracle: pooled gradient boosting across your universe, trained with walk-forward
splits and an embargo of H days so future data never leaks into training.

Always read the validation report before trusting the scores. On Indian large/mid caps
a real edge usually shows up as AUC 0.52-0.56 and a top-decile hit rate a few points
above 50%. If you see AUC > 0.65, suspect a leak, not genius.
"""
from __future__ import annotations
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import roc_auc_score, brier_score_loss

HORIZON = 20


def _rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up, dn = d.clip(lower=0).ewm(alpha=1 / n).mean(), (-d.clip(upper=0)).ewm(alpha=1 / n).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def features(px: pd.DataFrame, bench: pd.DataFrame) -> pd.DataFrame:
    """px/bench: date, open, high, low, close, volume (bench volume optional)."""
    p = px.sort_values("date").set_index("date")
    b = bench.sort_values("date").set_index("date")["close"].reindex(p.index).ffill()
    c, v = p["close"], p["volume"].replace(0, np.nan)
    f = pd.DataFrame(index=p.index)
    for n in (5, 20, 60, 120, 250):
        f[f"ret_{n}"] = c.pct_change(n)
        f[f"rel_{n}"] = f[f"ret_{n}"] - b.pct_change(n)
    f["vol_20"] = c.pct_change().rolling(20).std() * np.sqrt(252)
    f["vol_ratio"] = f["vol_20"] / (c.pct_change().rolling(120).std() * np.sqrt(252))
    f["rsi_14"] = _rsi(c)
    f["dist_dma50"] = c / c.rolling(50).mean() - 1
    f["dist_dma200"] = c / c.rolling(200).mean() - 1
    f["dist_52wh"] = c / c.rolling(250).max() - 1
    f["volu_surge"] = v.rolling(5).mean() / v.rolling(60).mean()
    f["atr_pct"] = (p["high"] - p["low"]).rolling(14).mean() / c
    f["bench_ret_20"] = b.pct_change(20)          # market regime
    f["bench_above_200"] = (b > b.rolling(200).mean()).astype(float)
    fwd = c.shift(-HORIZON) / c - 1 - (b.shift(-HORIZON) / b - 1)
    f["target"] = (fwd > 0).astype(float).where(fwd.notna())
    f["fwd_excess"] = fwd
    return f


def build_panel(prices: dict[str, pd.DataFrame], bench: pd.DataFrame,
                extra: pd.DataFrame | None = None) -> pd.DataFrame:
    """extra: optional per-symbol static columns (value score, deal flow, MF breadth).
    Caution: static fundamentals applied to all history are look-ahead; they're only
    used at prediction time unless you supply point-in-time history."""
    frames = []
    for sym, px in prices.items():
        if len(px) < 300:
            continue
        f = features(px, bench)
        f["symbol"] = sym
        frames.append(f)
    panel = pd.concat(frames).reset_index()
    # cross-sectional ranks per date: robust to regime shifts
    for col in ("ret_20", "ret_60", "ret_250", "rel_60", "vol_20", "dist_52wh", "volu_surge"):
        panel[f"xs_{col}"] = panel.groupby("date")[col].rank(pct=True)
    if extra is not None and not extra.empty:
        panel = panel.merge(extra, on="symbol", how="left")
    return panel


FEATURE_EXCLUDE = {"date", "symbol", "target", "fwd_excess"}


def _feat_cols(panel, use_static=False, static_cols=()):
    cols = [c for c in panel.columns if c not in FEATURE_EXCLUDE]
    return cols if use_static else [c for c in cols if c not in static_cols]


def walk_forward(panel: pd.DataFrame, n_splits: int = 5, static_cols=()) -> dict:
    data = panel.dropna(subset=["target"]).sort_values("date")
    dates = np.sort(data["date"].unique())
    cols = _feat_cols(data, static_cols=static_cols)
    fold_edges = np.linspace(len(dates) * 0.4, len(dates), n_splits + 1).astype(int)
    res, oos = [], []
    for i in range(n_splits):
        test_start, test_end = dates[fold_edges[i]], dates[min(fold_edges[i + 1], len(dates) - 1)]
        train_end = dates[max(fold_edges[i] - HORIZON, 0)]           # embargo
        tr = data[data["date"] < train_end]
        te = data[(data["date"] >= test_start) & (data["date"] <= test_end)]
        if tr.empty or te.empty or te["target"].nunique() < 2:
            continue
        m = _model().fit(tr[cols], tr["target"])
        p = m.predict_proba(te[cols])[:, 1]
        te = te.assign(prob=p)
        te["decile"] = te.groupby("date")["prob"].rank(pct=True)
        top = te[te["decile"] >= 0.9]
        bot = te[te["decile"] <= 0.1]
        res.append({"fold": i + 1, "from": str(test_start)[:10], "to": str(test_end)[:10],
                    "auc": roc_auc_score(te["target"], p), "brier": brier_score_loss(te["target"], p),
                    "top10_hit": top["target"].mean(), "top10_excess": top["fwd_excess"].mean(),
                    "bot10_excess": bot["fwd_excess"].mean(), "base_rate": te["target"].mean()})
        oos.append(te)
    r = pd.DataFrame(res)
    return {"folds": r, "mean_auc": r["auc"].mean() if len(r) else np.nan,
            "spread_top_minus_bottom": (r["top10_excess"] - r["bot10_excess"]).mean() if len(r) else np.nan}


def _model():
    return HistGradientBoostingClassifier(max_iter=300, learning_rate=0.04, max_leaf_nodes=15,
                                          min_samples_leaf=200, l2_regularization=1.0,
                                          early_stopping=True, validation_fraction=0.15,
                                          random_state=7)


def fit_and_predict(panel: pd.DataFrame, static_cols=()) -> pd.DataFrame:
    cols = _feat_cols(panel, static_cols=static_cols)
    train = panel.dropna(subset=["target"])
    m = _model().fit(train[cols], train["target"])
    latest = panel[panel["date"] == panel["date"].max()].copy()
    latest["prob_beat_nifty"] = m.predict_proba(latest[cols])[:, 1]
    latest["rank_pct"] = latest["prob_beat_nifty"].rank(pct=True)
    keep = ["symbol", "date", "prob_beat_nifty", "rank_pct", "ret_20", "rel_60",
            "rsi_14", "dist_52wh", "volu_surge"] + [c for c in static_cols if c in latest]
    return latest[keep].sort_values("prob_beat_nifty", ascending=False).reset_index(drop=True)
