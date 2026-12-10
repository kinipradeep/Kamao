"""Kamao's own learned model: a weights file per list that keeps retraining and decides only while it wins.

Every weekday evening (after the day's ideas are scored) and on Saturday (after the lab) Kamao
  1. builds a point-in-time dataset per list (swing, intraday, btst, ishort):
       live rows  every closed idea, with the decision engine's 13 features as they were at decision time
       lab rows   (swing, btst) years of historical signals from the lab's rules on stored daily candles, with the
                  price/volume features only; the rest (AI verdicts, Chartink, forecast...) are left missing,
                  because they didn't exist then (LLMs are never back-tested: training-data leakage)
     Both carry the market context (market.py): indices, VIX, sector, commodities / USDINR, spillover, fundamentals
     and news. Lab rows get the price-based groups rebuilt point-in-time from stored closes; fundamentals and news
     are left missing there (they weren't collected then)
  1b. tests each context group on unseen data: the walk-forward Brier with all inputs vs with that group left out.
     A group stays in the weights file only while leaving it out makes the forecast worse (the base 13 always stay)
  2. trains a small gradient-boosted model (LightGBM, shallow, regularised) walk-forward: train on the past, test on
     the next block, with a 10-day gap so no trade overlaps both; live rows weigh 3x lab rows, recent rows more
  3. calibrates its probabilities on the test blocks (Platt), because P(win) sizes trades
  4. writes the weights file (LightGBM text format, safe to load: no code inside) + a small JSON beside it
  5. champion / challenger: the new file replaces the one in use only if, on live ideas it never trained on, its
     Brier score beats the file in use, the hand-set prior and the plain logistic model. Until then it runs in
     shadow: its P(win) is logged next to every decision so the comparison builds up
  6. once in use, it's watched: if on ideas closed since promotion it does worse than the prior, it's demoted

What it can change: P(win), hence which trades clear break-even + 5 points and EV >= +0.10 R, and the Kelly factor
that may only SHRINK a size. It never touches risk limits, the pot, stops, the lab gates or the live switches.
Files live in PRIVATE_DATA_DIR/ml/<list>/ (the private volume), never on the members' site.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math

import numpy as np
import pandas as pd

from . import decide

log = logging.getLogger(__name__)

GROUPS = ("swing", "intraday", "btst", "ishort")
LAB_FOR = {"swing": ("swing_breakout", "swing_pullback"), "btst": ("btst_strong_close",)}
LIVE_WEIGHT = 3.0
HALF_LIFE_DAYS = 365
EMBARGO_DAYS = 10
MIN_LIVE_TEST = 50           # live ideas it never trained on before it may be promoted
MIN_TRAIN = 300              # rows (live + lab) before a model is trained at all
MARGIN = 0.002               # Brier improvement needed to replace the model in use
DEMOTE_AFTER = 40            # closed decisions since promotion before the watch can demote it
PARAMS = dict(objective="binary", learning_rate=0.03, num_leaves=7, max_depth=3, min_data_in_leaf=40,
              feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=5.0, verbose=-1, seed=7)
ROUNDS = 300
KEEP_MARGIN = 0.001          # Brier a context group must save on unseen rows (and in every test block) to stay


def _dir(group: str):
    from .kite import settings
    d = settings.PRIVATE_DIR / "ml" / group
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ dataset
def live_rows(group: str) -> pd.DataFrame:
    rows = decide.training_rows(group, limit=None)
    if not rows:
        return pd.DataFrame(columns=decide.FEATURES + ["y", "day", "source"])
    df = pd.DataFrame([{**f, "y": y, "day": pd.Timestamp(d)} for f, y, d in rows if f])
    df["source"] = "live"
    return df


def lab_rows(group: str, frames: dict | None = None, bench: pd.DataFrame | None = None) -> pd.DataFrame:
    """Historical signals of the lab's rules for this list, labelled after charges, price/volume features only."""
    from . import lab
    names = LAB_FOR.get(group)
    if not names:
        return pd.DataFrame()
    if frames is None:
        from . import scanner
        frames, bench = lab.load(scanner.saved_universe()[:300])
    from . import market
    try:
        pan = market.panel()
    except Exception:
        pan = pd.DataFrame()
    regime = None
    if bench is not None and len(bench):
        b = bench.sort_values("date").assign(date=lambda x: pd.to_datetime(x.date)).set_index("date").close
        regime = (b > b.rolling(200).mean()).astype(float)
    out, ctx = [], {}
    for name in names:
        spec = lab.DAILY[name]
        for sym, d in frames.items():
            trades = lab.simulate(d, spec["signal"](d), entry=spec["entry"], stop_fn=spec["stop"],
                                  target_r=spec["target_r"], hold=spec["hold"],
                                  exit_signal=spec["exit"](d) if "exit" in spec else None,
                                  next_open_exit=spec.get("next_open_exit", False), symbol=sym,
                                  product=spec.get("product", "CNC"))
            if not trades:
                continue
            at = d.set_index("date")
            if sym not in ctx:                 # market context per date, from closes up to that date only
                try:
                    cl = pd.Series(d.close.to_numpy(float), index=pd.to_datetime(d.date).dt.normalize())
                    ctx[sym] = market.stock_frame(cl, pan) if len(pan.columns) else None
                except Exception:
                    ctx[sym] = None
            for t in trades:
                day = pd.Timestamp(t["date"])
                if day not in at.index:
                    continue
                r = at.loc[day]
                r = r.iloc[-1] if isinstance(r, pd.DataFrame) else r
                rs = r.get("rs_6m")
                vr = r.get("vol_ratio")
                mk = dict.fromkeys(market.FEATURES, np.nan)
                sf = ctx.get(sym)
                if sf is not None and day.normalize() in sf.index:
                    row = sf.loc[day.normalize()]
                    row = row.iloc[-1] if isinstance(row, pd.DataFrame) else row
                    mk.update({k: float(v) for k, v in row.items() if pd.notna(v)})
                out.append({
                    **mk,
                    "score": np.nan, "rr": float(spec["target_r"] or 2.0), "p_up": np.nan, "n_setups": 1.0,
                    "confluence": np.nan, "ai_take": np.nan, "ai_avoid": np.nan, "arm_edge": np.nan, "flags": np.nan,
                    "rel_vol": math.log(max(float(vr), 0.1)) if pd.notna(vr) else np.nan,
                    "rs": 0.5 + max(min(float(rs), 0.5), -0.5) if pd.notna(rs) else np.nan,
                    "atr_pct": float(r["atr_pct"]) / 10 if pd.notna(r.get("atr_pct")) else np.nan,
                    "regime_ok": float(regime.asof(day)) if regime is not None and pd.notna(regime.asof(day)) else np.nan,
                    "y": int(t["net"] > 0), "day": day, "source": "lab"})
    return pd.DataFrame(out)


def dataset(group: str, lab_df: pd.DataFrame | None = None) -> pd.DataFrame:
    parts = [live_rows(group)]
    if lab_df is None:
        lab_df = cached_lab(group)
    if lab_df is not None and len(lab_df):
        parts.append(lab_df)
    df = pd.concat([p for p in parts if len(p)], ignore_index=True) if any(len(p) for p in parts) else pd.DataFrame()
    return df.sort_values("day").reset_index(drop=True) if len(df) else df


def cached_lab(group: str) -> pd.DataFrame | None:
    p = _dir(group) / "lab_rows.csv.gz"
    if not p.exists():
        return None
    return pd.read_csv(p, parse_dates=["day"])


def refresh_lab(frames=None, bench=None) -> dict[str, int]:
    """Saturday, with the lab: rebuild the historical rows (the slow part) and cache them for the nightly retrain."""
    out = {}
    for g in LAB_FOR:
        df = lab_rows(g, frames, bench)
        if len(df):
            df.to_csv(_dir(g) / "lab_rows.csv.gz", index=False)
        out[g] = len(df)
    return out


def export(group: str, path) -> int:
    df = dataset(group)
    df.to_csv(path, index=False)
    return len(df)


# ------------------------------------------------------------------ training
def _weights(df: pd.DataFrame, now: pd.Timestamp) -> np.ndarray:
    age = (now - df.day).dt.days.clip(lower=0).to_numpy()
    w = np.power(0.5, age / HALF_LIFE_DAYS)
    return w * np.where(df.source.to_numpy() == "live", LIVE_WEIGHT, 1.0)


def _brier(p, y) -> float:
    p, y = np.asarray(p, float), np.asarray(y, float)
    return float(np.mean((p - y) ** 2)) if len(y) else float("nan")


def _logloss(p, y) -> float:
    p = np.clip(np.asarray(p, float), 1e-4, 1 - 1e-4)
    y = np.asarray(y, float)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p))) if len(y) else float("nan")


def _platt(raw, y) -> tuple[float, float]:
    """p = sigmoid(a * logit(raw) + b), fitted on out-of-sample predictions."""
    from sklearn.linear_model import LogisticRegression
    z = np.log(np.clip(raw, 1e-4, 1 - 1e-4) / (1 - np.clip(raw, 1e-4, 1 - 1e-4))).reshape(-1, 1)
    if len(set(y)) < 2:
        return 1.0, 0.0
    m = LogisticRegression(C=10.0).fit(z, y)
    return float(m.coef_[0][0]), float(m.intercept_[0])


def _apply_platt(raw, a, b):
    raw = np.clip(np.asarray(raw, float), 1e-4, 1 - 1e-4)
    return 1 / (1 + np.exp(-(a * np.log(raw / (1 - raw)) + b)))


def _cols(df: pd.DataFrame, feats: list[str]) -> pd.DataFrame:
    return df.reindex(columns=feats).astype(float)


def _train(df: pd.DataFrame, now: pd.Timestamp, feats: list[str] | None = None):
    import lightgbm as lgb
    feats = feats or decide.FEATURES
    ds = lgb.Dataset(_cols(df, feats), df.y.astype(int), weight=_weights(df, now), feature_name=feats,
                     free_raw_data=False)
    return lgb.train(PARAMS, ds, num_boost_round=ROUNDS)


def walk_forward(df: pd.DataFrame, blocks: int = 3, test_share: float = 0.3,
                 feats: list[str] | None = None) -> pd.DataFrame:
    """Out-of-sample predictions on the last `test_share` of days, in `blocks` forward steps with an embargo."""
    days = np.sort(df.day.unique())
    start = days[int(len(days) * (1 - test_share))]
    edges = list(pd.to_datetime(np.array_split(days[days >= start], blocks)[i][0]) for i in range(blocks)) + \
        [pd.Timestamp(days[-1]) + pd.Timedelta(days=1)]
    preds = []
    for blk, (lo, hi) in enumerate(zip(edges[:-1], edges[1:])):
        train = df[df.day < lo - pd.Timedelta(days=EMBARGO_DAYS)]
        test = df[(df.day >= lo) & (df.day < hi)]
        if len(train) < MIN_TRAIN // 2 or train.y.nunique() < 2 or test.empty:
            continue
        m = _train(train, lo, feats)
        preds.append(test.assign(raw=m.predict(_cols(test, feats or decide.FEATURES)), block=blk))
    return pd.concat(preds) if preds else pd.DataFrame()


def _baselines(test: pd.DataFrame, group: str) -> dict[str, float]:
    """Brier of the decision engine's own options on the same live test ideas."""
    live = test[test.source == "live"]
    if live.empty:
        return {}
    base = float(live.y.mean())
    prior = [decide.prior_p(decide.Evidence("", "", {k: r.get(k, np.nan) for k in decide.FEATURES}), group,
                            decide.BASE_PRIOR.get(group, 0.4)) for _, r in live.iterrows()]
    out = {"prior": _brier(prior, live.y), "base_rate": _brier([base] * len(live), live.y)}
    fitted = decide.models().get(group)
    if fitted and fitted.get("features"):
        out["logistic"] = _brier([decide.predict(fitted, {k: r.get(k, np.nan) for k in decide.FEATURES}) for _, r in live.iterrows()],
                                 live.y)
    return out


def train(group: str, df: pd.DataFrame | None = None, now: dt.datetime | None = None) -> dict:
    """Train, evaluate walk-forward, write the weights file, and run champion / challenger."""
    df = dataset(group) if df is None else df
    now_ts = pd.Timestamp(now or dt.datetime.now()).tz_localize(None)
    n_live = int((df.source == "live").sum()) if len(df) else 0
    if len(df) < MIN_TRAIN or df.y.nunique() < 2:
        return {"group": group, "trained": False, "n": len(df), "n_live": n_live,
                "note": f"needs {MIN_TRAIN} rows (live + lab), has {len(df)}"}
    feats, groups = select_groups(df)
    oos = walk_forward(df, feats=feats)
    if oos.empty:
        return {"group": group, "trained": False, "n": len(df), "n_live": n_live, "note": "not enough history to test"}
    a, b = _platt(oos.raw.to_numpy(), oos.y.to_numpy())
    oos["p"] = _apply_platt(oos.raw, a, b)
    live = oos[oos.source == "live"]
    metrics = {"brier_all": _brier(oos.p, oos.y), "logloss_all": _logloss(oos.p, oos.y), "n_test": len(oos),
               "n_test_live": len(live), "brier_live": _brier(live.p, live.y) if len(live) else None,
               "baselines": _baselines(oos, group)}
    champ = champion(group)
    if champ and len(live):
        metrics["brier_live_champion"] = _brier(predict_file(champ, live), live.y)
    model = _train(df, now_ts, feats)                  # the file in use is trained on everything
    stamp = now_ts.strftime("%Y%m%d-%H%M")
    path = _dir(group) / f"model-{stamp}.txt"
    model.save_model(str(path))
    meta = {"group": group, "file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "features": feats, "feature_groups": groups, "platt": [a, b], "trained_at": now_ts.isoformat(), "n": len(df),
            "n_live": n_live, "n_lab": int((df.source == "lab").sum()), "metrics": metrics}
    meta["promote"], meta["why"] = _should_promote(metrics)
    path.with_suffix(".json").write_text(json.dumps(meta, indent=1, default=float))
    _register(group, meta)
    return {**meta, "trained": True}


def select_groups(df: pd.DataFrame) -> tuple[list[str], dict]:
    """Which market-context groups earn their place: walk-forward Brier with every input vs without each group.
    A group with no data is left out; one whose removal doesn't make the unseen forecast worse by KEEP_MARGIN is
    dropped, and so is one that helps in some test blocks but not all of them. The 13 base inputs always stay."""
    from .market import GROUPS
    report, present = {}, {}
    for g, cols in GROUPS.items():
        cov = float(df.reindex(columns=cols).notna().any(axis=1).mean()) if len(df) else 0.0
        present[g] = cov >= 0.05
        report[g] = {"coverage": round(cov, 3), "kept": False}
    full = decide.BASE_FEATURES + [c for g, cols in GROUPS.items() if present[g] for c in cols]
    oos = walk_forward(df, feats=full)
    if oos.empty or not any(present.values()):
        for g in report:
            report[g]["note"] = "no data yet" if not present[g] else "not enough history to test"
        return decide.BASE_FEATURES, report
    b_full = _brier(oos.raw, oos.y)
    kept = []
    for g, cols in GROUPS.items():
        if not present[g]:
            report[g]["note"] = "no data yet"
            continue
        wo = walk_forward(df, feats=[c for c in full if c not in cols])
        b_wo = _brier(wo.raw, wo.y) if len(wo) else b_full
        blocks = [(_brier(wo[wo.block == k].raw, wo[wo.block == k].y) - _brier(oos[oos.block == k].raw, oos[oos.block == k].y))
                  for k in sorted(set(oos.block) & set(wo.block))]
        keep = b_wo - b_full > KEEP_MARGIN and bool(blocks) and all(x > 0 for x in blocks)   # not one lucky stretch
        report[g].update(kept=bool(keep), brier_with=round(b_full, 5), brier_without=round(b_wo, 5),
                         note="improves unseen forecasts" if keep else "no improvement on unseen data")
        if keep:
            kept += cols
    return decide.BASE_FEATURES + kept, report


def _should_promote(m: dict) -> tuple[bool, str]:
    if m["n_test_live"] < MIN_LIVE_TEST:
        return False, f"shadow: needs {MIN_LIVE_TEST} live ideas it never trained on, has {m['n_test_live']}"
    bars = dict(m.get("baselines") or {})
    if m.get("brier_live_champion") is not None:
        bars["model in use"] = m["brier_live_champion"]
    best = min(bars.items(), key=lambda kv: kv[1]) if bars else ("none", 1.0)
    if m["brier_live"] < best[1] - MARGIN:
        return True, f"in use: Brier {m['brier_live']:.4f} on {m['n_test_live']} unseen live ideas beat {best[0]} {best[1]:.4f}"
    return False, f"shadow: Brier {m['brier_live']:.4f} didn't beat {best[0]} {best[1]:.4f} by {MARGIN}"


# ------------------------------------------------------------------ registry: champion + challenger
def _reg_path(group: str):
    return _dir(group) / "registry.json"


def registry(group: str) -> dict:
    p = _reg_path(group)
    return json.loads(p.read_text()) if p.exists() else {}


def _save_reg(group: str, reg: dict) -> None:
    _reg_path(group).write_text(json.dumps(reg, indent=1, default=float))
    _MODELS.pop(group, None)


def _register(group: str, meta: dict) -> None:
    reg = registry(group)
    reg["challenger"] = meta
    if meta["promote"]:
        reg["champion"] = {**meta, "promoted_at": meta["trained_at"]}
    _save_reg(group, reg)


def champion(group: str) -> dict | None:
    return registry(group).get("champion")


def watch(group: str) -> dict:
    """Demote the model in use if, on decisions closed since it was promoted, it does worse than the prior."""
    reg = registry(group)
    ch = reg.get("champion")
    if not ch:
        return {"group": group, "note": "no model in use"}
    from sqlalchemy import select
    from .kite.store import DecisionLog, Session, TradeIdea
    since = pd.Timestamp(ch["promoted_at"]).date()
    styles = {"swing": ("swing",), "intraday": ("intraday",), "btst": ("btst",), "ishort": ("intraday_short",)}[group]
    with Session() as s:
        rows = s.execute(select(DecisionLog, TradeIdea).join(TradeIdea, TradeIdea.id == DecisionLog.idea_id)
                         .where(DecisionLog.day >= since, DecisionLog.style.in_(styles),
                                TradeIdea.r_multiple.is_not(None))).all()
    rows = [(d, i) for d, i in rows if (d.evidence or {}).get("ml_p") is not None]
    if len(rows) < DEMOTE_AFTER:
        return {"group": group, "n": len(rows), "note": f"watching ({len(rows)}/{DEMOTE_AFTER} closed)"}
    y = [int(i.r_multiple - d.cost_r > 0) for d, i in rows]
    b_ml = _brier([d.evidence["ml_p"] for d, _ in rows], y)
    b_prior = _brier([d.evidence.get("prior_p", 0.4) for d, _ in rows], y)
    if b_ml > b_prior + MARGIN:
        reg.pop("champion")
        reg["demoted"] = {**ch, "demoted_at": dt.datetime.now().isoformat(), "live_brier": b_ml, "prior_brier": b_prior}
        _save_reg(group, reg)
        return {"group": group, "demoted": True, "brier": b_ml, "prior": b_prior}
    return {"group": group, "n": len(rows), "brier": b_ml, "prior": b_prior, "note": "keeps its place"}


# ------------------------------------------------------------------ prediction
_MODELS: dict = {}


def _booster(meta: dict, group: str):
    import lightgbm as lgb
    key = meta["sha256"]
    got = _MODELS.get(group)
    if got and got[0] == key:
        return got[1]
    path = _dir(group) / meta["file"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != key:
        raise ValueError(f"weights file {path.name} changed on disk; not loading it")
    b = lgb.Booster(model_file=str(path))
    _MODELS[group] = (key, b)
    return b


def predict_file(meta: dict, rows: pd.DataFrame) -> np.ndarray:
    b = _booster(meta, meta["group"])
    raw = b.predict(rows[meta["features"]].astype(float))
    a, c = meta["platt"]
    return _apply_platt(raw, a, c)


def p_win(group: str, feats: dict, which: str = "champion") -> float | None:
    """P(win) from the model in use (or the challenger, for the shadow log); None when there is none."""
    meta = registry(group).get(which)
    if not meta:
        return None
    try:
        return float(predict_file(meta, pd.DataFrame([{k: feats.get(k, np.nan) for k in meta["features"]}]))[0])
    except Exception as e:                             # a broken file never blocks a decision: the engine falls back
        log.warning("ml model %s/%s unusable: %s", group, which, e)
        return None


def status() -> dict[str, dict]:
    out = {}
    for g in GROUPS:
        reg = registry(g)
        out[g] = {k: {x: reg[k].get(x) for x in ("file", "trained_at", "promoted_at", "n", "n_live", "n_lab", "why",
                                                    "metrics", "demoted_at", "feature_groups")}
                  for k in ("champion", "challenger", "demoted")
                  if k in reg}
    return out


def nightly(now: dt.datetime | None = None) -> dict:
    """Retrain every list and watch the models in use."""
    out = {}
    for g in GROUPS:
        try:
            out[g] = {"train": train(g, now=now), "watch": watch(g)}
        except Exception as e:
            log.exception("ml %s failed", g)
            out[g] = {"error": f"{type(e).__name__}: {e}"}
    return out
