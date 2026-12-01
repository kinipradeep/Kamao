"""Prediction engine v2 — probability of upside/downside and expected % move, with honest ranges.

For each stock and horizon (default 5 and 20 trading days) it outputs:
  p_up        calibrated probability the price is higher after the horizon (p_down = 1 - p_up)
  p_beat      calibrated probability it beats NIFTY 50 over the horizon
  exp_pct     median expected move (%)            from a quantile model
  low_pct / high_pct   10th / 90th percentile move: an 80% range
Features: price/volume/trend/volatility/relative strength (engine.features), cross-sectional ranks,
market regime, decayed news+filing sentiment, and point-in-time corporate events (upcoming
results, recent KMP exits, auditor and pledge filings).

How it stays honest:
  * walk-forward folds with an embargo of `horizon` days, so no future data leaks into training;
  * probabilities are calibrated (isotonic) on out-of-sample folds, then checked: Brier score,
    AUC, and whether the 80% range really contains ~80% of outcomes;
  * every live forecast is logged and scored when it matures (tracker.py).
"""
from __future__ import annotations
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from . import engine

HORIZONS = (5, 20)
QUANTILES = (0.1, 0.5, 0.9)
EXCLUDE = {"date", "symbol", "target", "fwd_excess"} | {f"{k}_{h}" for h in (1, 5, 10, 20, 60)
                                                         for k in ("r", "up", "beat")}


def add_targets(f: pd.DataFrame, px: pd.DataFrame, bench: pd.DataFrame, horizons=HORIZONS) -> pd.DataFrame:
    c = px.sort_values("date").set_index("date")["close"]
    b = bench.sort_values("date").set_index("date")["close"].reindex(c.index).ffill()
    for h in horizons:
        r = c.shift(-h) / c - 1
        ex = r - (b.shift(-h) / b - 1)
        f[f"r_{h}"] = r.values
        f[f"up_{h}"] = (r > 0).astype(float).where(r.notna()).values
        f[f"beat_{h}"] = (ex > 0).astype(float).where(ex.notna()).values
    return f


def event_features(panel: pd.DataFrame, events: pd.DataFrame | None) -> pd.DataFrame:
    """events: columns symbol, filed_at (date known), kind, event_date (optional). Point-in-time only."""
    for col in ("ev_results_next10", "ev_kmp_exit_90", "ev_auditor_365", "ev_pledge_90"):
        panel[col] = 0.0
    if events is None or events.empty:
        return panel
    ev = events.reset_index(drop=True).copy()
    ev["filed_at"] = pd.to_datetime(ev["filed_at"]).dt.tz_localize(None).dt.normalize()
    ev["event_date"] = pd.to_datetime(ev.get("event_date"), errors="coerce")
    out = []
    for sym, p in panel.groupby("symbol", sort=False):
        e = ev[ev.symbol == sym]
        p = p.copy()
        if not e.empty:
            d = p["date"].to_numpy("datetime64[ns]")[:, None]
            filed = e["filed_at"].to_numpy("datetime64[ns]")[None, :]
            known = filed <= d
            age = (d - filed).astype("timedelta64[D]").astype(float)
            kind = e["kind"].to_numpy(dtype=object)[None, :]
            evd = e["event_date"].to_numpy("datetime64[ns]")[None, :]
            ahead = (evd - d).astype("timedelta64[D]").astype(float)
            p["ev_results_next10"] = (known & np.isin(kind, ["board_meeting", "results"])
                                      & (ahead > 0) & (ahead <= 14)).any(1).astype(float)
            p["ev_kmp_exit_90"] = (known & (kind == "kmp_exit") & (age <= 90)).sum(1).astype(float)
            p["ev_auditor_365"] = (known & (kind == "auditor") & (age <= 365)).any(1).astype(float)
            p["ev_pledge_90"] = (known & (kind == "pledge") & (age <= 90)).sum(1).astype(float)
        out.append(p)
    return pd.concat(out, ignore_index=True)


def build(prices: dict[str, pd.DataFrame], bench: pd.DataFrame, sentiment: pd.DataFrame | None = None,
          events: pd.DataFrame | None = None, horizons=HORIZONS) -> pd.DataFrame:
    frames = []
    for sym, px in prices.items():
        if len(px) < 300:
            continue
        f = engine.features(px, bench).drop(columns=["target", "fwd_excess"])
        f = add_targets(f, px, bench, horizons)
        f["symbol"] = sym
        frames.append(f.reset_index())
    panel = pd.concat(frames, ignore_index=True)
    panel["date"] = pd.to_datetime(panel["date"]).dt.tz_localize(None).dt.normalize()
    for col in ("ret_5", "ret_20", "ret_60", "ret_250", "rel_60", "vol_20", "dist_52wh", "volu_surge", "rsi_14"):
        panel[f"xs_{col}"] = panel.groupby("date")[col].rank(pct=True)
    if sentiment is not None and not sentiment.empty:
        s = sentiment.reset_index(drop=True).copy()
        s["date"] = pd.to_datetime(s["date"]).dt.normalize()
        panel = panel.merge(s[["date", "symbol", "sent", "sent_n5"]], on=["date", "symbol"], how="left")
    else:
        panel["sent"], panel["sent_n5"] = np.nan, np.nan
    panel["sent"] = panel["sent"].fillna(0.0)
    panel["sent_n5"] = panel["sent_n5"].fillna(0.0)
    panel["xs_sent"] = panel.groupby("date")["sent"].rank(pct=True)
    return event_features(panel, events)


def feature_cols(panel):
    return [c for c in panel.columns if c not in EXCLUDE and not c.startswith(("r_", "up_", "beat_"))]


def _clf():
    return HistGradientBoostingClassifier(max_iter=250, learning_rate=0.04, max_leaf_nodes=15, min_samples_leaf=150,
                                          l2_regularization=1.0, random_state=7)


def _qreg(q):
    return HistGradientBoostingRegressor(loss="quantile", quantile=q, max_iter=250, learning_rate=0.04,
                                         max_leaf_nodes=15, min_samples_leaf=150, l2_regularization=1.0,
                                         random_state=7)


def walk_forward(panel: pd.DataFrame, horizon: int, n_splits: int = 4) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Out-of-sample predictions for every fold + per-fold metrics."""
    cols = feature_cols(panel)
    y_up, y_r, y_beat = f"up_{horizon}", f"r_{horizon}", f"beat_{horizon}"
    data = panel.dropna(subset=[y_up, y_r]).sort_values("date")
    dates = np.sort(data["date"].unique())
    edges = np.linspace(len(dates) * 0.45, len(dates), n_splits + 1).astype(int)
    oos, rows = [], []
    for i in range(n_splits):
        lo, hi = dates[edges[i]], dates[min(edges[i + 1], len(dates) - 1)]
        cut = dates[max(edges[i] - horizon, 0)]                   # embargo
        tr, te = data[data.date < cut], data[(data.date >= lo) & (data.date <= hi)]
        if tr[y_up].nunique() < 2 or te[y_up].nunique() < 2 or len(tr) < 500:
            continue
        te = te.copy()
        te["p_raw"] = _clf().fit(tr[cols], tr[y_up]).predict_proba(te[cols])[:, 1]
        te["pb_raw"] = _clf().fit(tr[cols], tr[y_beat]).predict_proba(te[cols])[:, 1] \
            if tr[y_beat].nunique() > 1 else 0.5
        for q in QUANTILES:
            te[f"q{int(q * 100)}"] = _qreg(q).fit(tr[cols], tr[y_r]).predict(te[cols])
        te["fold"] = i + 1
        oos.append(te)
        rows.append({"fold": i + 1, "from": str(lo)[:10], "to": str(hi)[:10], "n": len(te),
                     "auc": roc_auc_score(te[y_up], te["p_raw"]),
                     "brier": brier_score_loss(te[y_up], te["p_raw"]),
                     "brier_base": brier_score_loss(te[y_up], np.full(len(te), tr[y_up].mean())),
                     "coverage80": float(((te[y_r] >= te.q10) & (te[y_r] <= te.q90)).mean()),
                     "dir_hit": float(((te.q50 > 0) == (te[y_r] > 0)).mean())})
    return (pd.concat(oos) if oos else pd.DataFrame()), pd.DataFrame(rows)


class Model:
    """Fitted models for one horizon + isotonic calibrators learned on out-of-sample folds."""

    def __init__(self, horizon: int):
        self.h = horizon
        self.metrics = pd.DataFrame()
        self.calib_metrics: dict = {}

    def fit(self, panel: pd.DataFrame):
        oos, self.metrics = walk_forward(panel, self.h)
        y_up, y_beat, y_r = f"up_{self.h}", f"beat_{self.h}", f"r_{self.h}"
        self.cal_up = IsotonicRegression(out_of_bounds="clip", y_min=0.02, y_max=0.98)
        self.cal_beat = IsotonicRegression(out_of_bounds="clip", y_min=0.02, y_max=0.98)
        self.widen = 1.0
        if not oos.empty:
            # calibrate on the earlier folds, evaluate on the last one (no peeking)
            last = oos.fold.max()
            a, b = oos[oos.fold < last], oos[oos.fold == last]
            if len(a) and a[y_up].nunique() > 1:
                self.cal_up.fit(a.p_raw, a[y_up])
                self.cal_beat.fit(a.pb_raw, a[y_beat])
                self.calib_metrics = {"brier_raw_last_fold": brier_score_loss(b[y_up], b.p_raw),
                                      "brier_cal_last_fold": brier_score_loss(b[y_up], self.cal_up.predict(b.p_raw))}
            else:
                self.cal_up.fit([0, 1], [0, 1])
                self.cal_beat.fit([0, 1], [0, 1])
            # widen the range until ~80% of past outcomes fall inside (conformal-style adjustment)
            mid = oos.q50
            for k in np.linspace(1.0, 3.0, 41):
                inside = ((oos[y_r] >= mid + (oos.q10 - mid) * k) & (oos[y_r] <= mid + (oos.q90 - mid) * k)).mean()
                if inside >= 0.80:
                    self.widen = float(k)
                    break
            else:
                self.widen = 3.0
        else:
            self.cal_up.fit([0, 1], [0, 1])
            self.cal_beat.fit([0, 1], [0, 1])
        train = panel.dropna(subset=[y_up, y_r])
        self.cols = feature_cols(panel)
        self.clf = _clf().fit(train[self.cols], train[y_up])
        self.clf_beat = _clf().fit(train[self.cols], train[y_beat]) if train[y_beat].nunique() > 1 else None
        self.qr = {q: _qreg(q).fit(train[self.cols], train[y_r]) for q in QUANTILES}
        return self

    def predict(self, latest: pd.DataFrame) -> pd.DataFrame:
        X = latest[self.cols]
        p = self.cal_up.predict(self.clf.predict_proba(X)[:, 1])
        pb = self.cal_beat.predict(self.clf_beat.predict_proba(X)[:, 1]) if self.clf_beat else np.full(len(X), 0.5)
        q10, q50, q90 = (self.qr[q].predict(X) for q in QUANTILES)
        lo = q50 + (np.minimum(q10, q50) - q50) * self.widen
        hi = q50 + (np.maximum(q90, q50) - q50) * self.widen
        h = self.h
        return pd.DataFrame({"symbol": latest.symbol.values, f"p_up_{h}d": p, f"p_down_{h}d": 1 - p,
                             f"p_beat_{h}d": pb, f"exp_pct_{h}d": q50 * 100, f"low_pct_{h}d": lo * 100,
                             f"high_pct_{h}d": hi * 100})


def run(prices, bench, sentiment=None, events=None, horizons=HORIZONS) -> dict:
    panel = build(prices, bench, sentiment, events, horizons)
    latest = panel[panel.date == panel.date.max()].copy()
    out, models = latest[["symbol"]].copy(), {}
    for h in horizons:
        m = Model(h).fit(panel)
        models[h] = m
        out = out.merge(m.predict(latest), on="symbol")
    closes = {s: float(px.sort_values("date").close.iloc[-1]) for s, px in prices.items()}
    out["close"] = out.symbol.map(closes)
    out["sentiment"] = latest.set_index("symbol").loc[out.symbol, "sent"].values
    h0 = horizons[0]
    out["conviction"] = (out[f"p_up_{h0}d"] - 0.5).abs() * 2
    return {"predictions": out.sort_values(f"p_up_{horizons[-1]}d", ascending=False).reset_index(drop=True),
            "models": models, "as_of": panel.date.max()}
