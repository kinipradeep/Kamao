"""Decision engine: evidence -> P(win) after costs -> expected value -> take / skip / size. Synthetic data only."""
import datetime as dt
import types

import numpy as np
import pytest

from research_private import autopilot as ap, decide
from research_private.kite.store import (BrowserCapture, DecisionLog, Recommendation, Session, TradeIdea, init_db)

DAY = dt.date(2026, 12, 7)


def rec(sym="ABC", horizon="short", score=70.0, p_up=None, llm=None, setups=("breakout_volume",), flags=(), facts=None,
        entry=100.0, stop=95.0, target=110.0, rid=None, idea_id=None, run_on=DAY):
    return types.SimpleNamespace(id=rid, idea_id=idea_id, symbol=sym, horizon=horizon, score=score, p_up=p_up,
                                 llm=llm or {}, setups=list(setups), flags=list(flags), facts=facts or {}, rr=2.0,
                                 entry=entry, stop=stop, target=target, run_on=run_on)


def ctx(**kw):
    return {"lists": {}, "alerts": {}, "arms": {}, "regime_ok": 1.0, **kw}


def test_more_independent_evidence_raises_p_win_and_ai_avoid_vetoes():
    plain = decide.gather(rec(), ctx())
    rich_ctx = ctx(lists={"ABC": {"Kamao short", "Kamao btst"}},
                   alerts={"ABC": {"CK SW Volume breakout", "CK SW Near 52-week high"}},
                   arms={"scan:breakout_volume": (60, 18.0, 35)})
    rich = decide.gather(rec(p_up=0.62, llm={"a": {"verdict": "take"}, "b": {"verdict": "take"}}), rich_ctx)
    assert rich.feats["confluence"] == 3 and "Kamao short" not in rich.sources        # its own list doesn't count
    assert rich.feats["arm_edge"] == pytest.approx(60 / 80 * 0.3)
    assert any("also flagged by" in n for n in rich.notes)
    p_plain = decide.judge(plain, 100, 95, 110, "swing", base=0.42)
    p_rich = decide.judge(rich, 100, 95, 110, "swing", base=0.42)
    assert p_rich.p > p_plain.p + 0.1 and p_rich.take and p_rich.ev > p_plain.ev
    # break-even includes Zerodha costs: 5% risk, ~0.48% costs -> ~0.1 R
    from research_private import costs
    c = (costs.cost_pct("CNC") + decide.SLIP) / 0.05                  # swing: delivery charges + slippage over 5% risk
    assert p_rich.cost_r == pytest.approx(c) and p_rich.breakeven == pytest.approx((1 + c) / 3, abs=1e-3)
    veto = decide.judge(decide.gather(rec(p_up=0.7, llm={"a": {"verdict": "avoid"}}), rich_ctx), 100, 95, 110, "swing", base=0.42)
    assert not veto.take and not veto.explore and "avoid" in veto.reason


def test_tight_stops_pay_more_costs_so_need_more_edge():
    e = decide.gather(rec(), ctx())
    wide = decide.judge(e, 100, 95, 110, "swing", base=0.45)
    tight = decide.judge(e, 100, 99.5, 101, "swing", base=0.45)           # 0.5% risk: costs are ~1 R
    assert tight.cost_r > 0.9 and tight.breakeven > wide.breakeven and not tight.take and not tight.explore


def test_paper_explores_but_live_needs_the_margin():
    e = decide.gather(rec(sym="MID"), ctx())
    v = decide.judge(e, 100, 95, 110, "swing", base=0.36)
    assert not v.take and v.explore and "paper only" in v.reason
    assert v.kelly == pytest.approx(max(0, v.p - (1 - v.p) / 2))


def test_learning_never_peeks_at_later_results():
    closed = [(DAY - dt.timedelta(days=5), ["scan:a"], 2.0), (DAY, ["scan:a"], -1.0), (DAY + dt.timedelta(days=3), ["scan:a"], -1.0)]
    assert decide.arms_as_of(DAY, closed) == {"scan:a": (1, 2.0, 1)}


def test_chartink_hits_after_the_decision_time_are_ignored():
    init_db()
    with Session() as s:
        s.query(BrowserCapture).filter(BrowserCapture.source.like("screen:CK %")).delete(synchronize_session=False)
        s.add(BrowserCapture(captured_on=DAY, source="screen:CK SW Volume breakout", symbol=None,
                             data={"via": "chartink", "symbols": ["EARLY", "LATE"],
                                   "hits": [{"symbol": "EARLY", "at": "9:05 am"}, {"symbol": "LATE", "at": "2:34 pm"}]}))
        s.commit()
    c = decide.context(DAY, dt.time(9, 25), arms={})
    assert "EARLY" in c["alerts"] and "LATE" not in c["alerts"]
    assert "LATE" in decide.context(DAY, dt.time(15, 20), arms={})["alerts"]
    with Session() as s:
        s.query(BrowserCapture).filter(BrowserCapture.source.like("screen:CK %")).delete(synchronize_session=False)
        s.commit()


def test_fitted_model_used_only_when_it_beats_the_prior_out_of_sample():
    rng = np.random.default_rng(1)
    rows = []
    for i in range(400):
        f = {k: 0.0 for k in decide.FEATURES}
        f.update(score=0.6, p_up=0.5, n_setups=1.0, rs=0.5, regime_ok=0.5, rr=2.0)
        f["confluence"] = float(rng.integers(0, 4))
        f["atr_pct"] = float(rng.random())
        won = int(rng.random() < 0.2 + 0.2 * f["confluence"])               # confluence really matters here
        rows.append((f, won, DAY + dt.timedelta(days=i)))
    m = decide.fit("swing", rows)
    assert m["use"] and m["brier"]["fitted"] < m["brier"]["prior"] and m["brier"]["fitted"] < m["brier"]["base_rate"]
    hi = decide.predict(m, {**rows[0][0], "confluence": 3.0})
    lo = decide.predict(m, {**rows[0][0], "confluence": 0.0})
    assert hi > lo + 0.3
    assert not decide.fit("swing", rows[:50])["use"]                         # too few closed ideas


def test_calibration_compares_prediction_with_outcome():
    init_db()
    with Session() as s:
        s.query(DecisionLog).delete()
        ideas = []
        for i, (r, p) in enumerate([(2.0, 0.65), (2.0, 0.62), (-1.0, 0.61), (-1.0, 0.35)]):
            idea = TradeIdea(made_on=DAY, symbol=f"CAL{i}", p_up=0.5, exp_pct=0.0, entry=100, stop=95, target=110,
                             horizon=10, arms=[], reasons=[], r_multiple=r, outcome="target" if r > 0 else "stop")
            s.add(idea)
            s.flush()
            s.add(DecisionLog(day=DAY, style="swing", symbol=f"CAL{i}", idea_id=idea.id, p=p, ev=0.1, cost_r=0.1,
                              breakeven=0.37, model="prior", taken=p > 0.5, evidence={}))
        s.commit()
    c = decide.calibration()
    top = [b for b in c["buckets"] if b["range"].startswith("60%")][0]
    assert top["n"] == 3 and top["actual"] == pytest.approx(2 / 3, abs=1e-3)
    assert c["taken"]["n"] == 3 and c["skipped"]["actual"] == 0
    with Session() as s:
        s.query(DecisionLog).delete()
        s.query(TradeIdea).filter(TradeIdea.symbol.like("CAL%")).delete(synchronize_session=False)
        s.commit()


def test_kelly_from_the_engine_only_shrinks_size():
    st = types.SimpleNamespace(risk_per_trade_pct=0.5, pot=50_000, live_fraction=0.1, max_per_stock_pct=20)
    c = ap.Candidate("swing", "x", "ABC", 100.0, 95.0, 110.0, 10, 70.0)
    full = ap.size(st, "paper", c, 1.0)
    c.kelly = 0.9                                         # huge edge: still capped at 0.5% risk
    assert ap.size(st, "paper", c, 1.0) == full
    c.kelly = 0.01                                        # thin edge: 0.25 x 1% = 0.25% risk
    assert ap.size(st, "paper", c, 1.0) < full
    c.kelly = 0.0
    assert ap.size(st, "paper", c, 1.0) == 0
