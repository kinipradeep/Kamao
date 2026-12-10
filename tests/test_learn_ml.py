"""Kamao's own learned model: dataset, walk-forward training, the weights file, champion / challenger, watch."""
import datetime as dt
import json

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")

from research_private import decide, learn_ml
from research_private.kite import settings
from research_private.kite.store import DecisionLog, Recommendation, Session, TradeIdea, init_db

NOW = dt.datetime(2026, 12, 1, 17, 30)


@pytest.fixture()
def mldir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PRIVATE_DIR", tmp_path)
    monkeypatch.setattr(learn_ml, "_baselines", lambda test, group: _plain_baselines(test, group))
    learn_ml._MODELS.clear()
    return tmp_path


def _plain_baselines(test, group):
    live = test[test.source == "live"]
    prior = [decide.prior_p(decide.Evidence("", "", {k: r[k] for k in decide.FEATURES}), group, 0.4)
             for _, r in live.iterrows()]
    return {"prior": learn_ml._brier(prior, live.y), "base_rate": learn_ml._brier([live.y.mean()] * len(live), live.y)}


def synthetic(n_live=900, n_lab=1500, signal=True, seed=1):
    """atr_pct (not in the hand-set prior) carries the edge, so a learned model can beat the prior."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(end="2026-11-30", periods=750)
    def rows(n, source):
        f = {k: rng.normal(0, 1, n) * 0.2 + 0.5 for k in decide.FEATURES}
        f["atr_pct"] = rng.uniform(0, 1, n)
        f["rr"] = np.full(n, 2.0)
        p = 0.2 + 0.6 * f["atr_pct"] if signal else np.full(n, 0.4)
        df = pd.DataFrame(f)
        df["y"] = (rng.uniform(0, 1, n) < p).astype(int)
        df["day"] = rng.choice(days, n)
        df["source"] = source
        if source == "lab":
            for k in ("score", "p_up", "confluence", "ai_take", "ai_avoid", "arm_edge", "flags"):
                df[k] = np.nan
        return df
    return pd.concat([rows(n_live, "live"), rows(n_lab, "lab")]).sort_values("day").reset_index(drop=True)


def test_training_writes_a_weights_file_and_promotes_only_a_model_that_wins(mldir):
    r = learn_ml.train("swing", df=synthetic(), now=NOW)
    assert r["trained"] and r["promote"], r.get("why")
    path = mldir / "ml" / "swing" / r["file"]
    assert path.exists() and path.read_text().startswith("tree")               # LightGBM text: no code inside
    meta = json.loads(path.with_suffix(".json").read_text())
    assert meta["features"][:13] == decide.BASE_FEATURES and meta["n_lab"] == 1500 and meta["metrics"]["n_test_live"] >= 50
    assert set(meta["feature_groups"]) == set(decide.CONTEXT_GROUPS)
    assert learn_ml.champion("swing")["file"] == r["file"]
    hi = dict.fromkeys(decide.FEATURES, 0.5) | {"atr_pct": 0.95}
    lo = dict.fromkeys(decide.FEATURES, 0.5) | {"atr_pct": 0.05}
    assert learn_ml.p_win("swing", hi) > learn_ml.p_win("swing", lo) + 0.2      # it learned the edge
    # a noise model trained later stays in shadow; the winner keeps its place
    r2 = learn_ml.train("swing", df=synthetic(signal=False, seed=2), now=NOW + dt.timedelta(days=1))
    assert r2["trained"] and not r2["promote"] and "shadow" in r2["why"]
    reg = learn_ml.registry("swing")
    assert reg["champion"]["file"] == r["file"] and reg["challenger"]["file"] == r2["file"]


def test_too_little_data_or_a_tampered_file_falls_back(mldir):
    assert not learn_ml.train("btst", df=synthetic(n_live=50, n_lab=100), now=NOW)["trained"]
    r = learn_ml.train("intraday", df=synthetic(n_lab=0, n_live=1500), now=NOW)
    assert r["trained"]
    path = mldir / "ml" / "intraday" / r["file"]
    path.write_text(path.read_text() + "\n")                                     # changed on disk
    learn_ml._MODELS.clear()
    assert learn_ml.p_win("intraday", dict.fromkeys(decide.FEATURES, 0.5)) is None


def test_the_decision_engine_uses_the_model_in_use_and_logs_every_probe(monkeypatch):
    feats = dict.fromkeys(decide.FEATURES, 0.5) | {"ai_avoid": 0.0}
    ev = decide.Evidence("X", "short", feats)
    monkeypatch.setattr(learn_ml, "p_win", lambda g, f, which="champion": 0.7 if which == "champion" else 0.55)
    v = decide.judge(ev, 100.0, 98.0, 104.0, "swing", None, 0.4)
    assert v.model == "ml" and v.p == pytest.approx(0.7)
    assert set(v.probes) == {"prior_p", "ml_p", "shadow_p"} and v.probes["shadow_p"] == 0.55
    monkeypatch.setattr(learn_ml, "p_win", lambda g, f, which="champion": None)
    v = decide.judge(ev, 100.0, 98.0, 104.0, "swing", None, 0.4)
    assert v.model == "prior" and "ml_p" not in v.probes


def test_a_model_in_use_that_does_worse_live_is_demoted(mldir):
    init_db()
    learn_ml.train("swing", df=synthetic(), now=NOW)
    assert learn_ml.champion("swing")
    reg = learn_ml.registry("swing")
    reg["champion"]["promoted_at"] = "2026-01-01T00:00:00"
    learn_ml._save_reg("swing", reg)
    with Session() as s:
        s.query(DecisionLog).filter(DecisionLog.symbol.like("MLW%")).delete()
        for k in range(45):
            won = k % 2 == 0
            idea = TradeIdea(made_on=dt.date(2026, 3, 2) + dt.timedelta(days=k), symbol=f"MLW{k}", p_up=0.5,
                             exp_pct=0.0, entry=100.0, stop=98.0, target=104.0, horizon=5,
                             r_multiple=2.0 if won else -1.0, closed_on=dt.date(2026, 4, 1))
            s.add(idea)
            s.flush()
            # the model said the opposite of what happened; the prior was right
            s.add(DecisionLog(day=idea.made_on, style="swing", symbol=idea.symbol, idea_id=idea.id, p=0.5, cost_r=0.1,
                              evidence={"ml_p": 0.2 if won else 0.8, "prior_p": 0.7 if won else 0.3}))
        s.commit()
    out = learn_ml.watch("swing")
    assert out.get("demoted") and not learn_ml.champion("swing") and learn_ml.registry("swing")["demoted"]
    with Session() as s:
        ids = [d.idea_id for d in s.query(DecisionLog).filter(DecisionLog.symbol.like("MLW%"))]
        s.query(DecisionLog).filter(DecisionLog.symbol.like("MLW%")).delete()
        s.query(TradeIdea).filter(TradeIdea.id.in_(ids)).delete()
        s.commit()


def test_lab_rows_are_point_in_time_price_features_only():
    from research_private import lab
    rng = np.random.default_rng(3)
    frames = {}
    for sym in ("AAA", "BBB"):
        n = 400
        c = 100 * np.cumprod(1 + rng.normal(0.001, 0.02, n))
        px = pd.DataFrame({"date": pd.bdate_range("2025-01-01", periods=n), "open": c, "high": c * 1.02,
                           "low": c * 0.98, "close": c, "volume": rng.integers(5e5, 3e6, n).astype(float)})
        frames[sym] = lab.frame(px, None)
    df = learn_ml.lab_rows("swing", frames, None)
    assert len(df) > 5 and set(df.source) == {"lab"} and set(df.y) <= {0, 1}
    assert df[["score", "p_up", "ai_take", "confluence"]].isna().all().all()     # didn't exist back then
    assert df[["rel_vol", "atr_pct"]].notna().all().all()
