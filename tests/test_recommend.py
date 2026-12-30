"""Market scanner + recommendations on synthetic candles: setups, trade plans, scoring, AI review,
persistence, the learning hook and pasted Chartink / Screener lists. No Kite, no network."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from research_private import llm, recommend, scanner
from research_private.kite.store import BrowserCapture, PredictionLog, Recommendation, Session, TradeIdea, init_db

N = 400


def _frame(close, vol=None, seed=0):
    rng = np.random.default_rng(seed)
    close = np.asarray(close, dtype=float)
    noise = np.abs(rng.normal(0, 0.006, len(close))) * close
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) + noise
    low = np.minimum(open_, close) - noise
    dates = pd.bdate_range(end=dt.date(2026, 12, 2), periods=len(close))
    vol = np.full(len(close), 1_000_000.0) if vol is None else np.asarray(vol, dtype=float)
    return pd.DataFrame({"date": dates, "open": open_, "high": high, "low": low, "close": close, "volume": vol})


def universe():
    rng = np.random.default_rng(7)
    prices = {}
    t = np.arange(N)
    # steady stage-2 leader: +80% over the period, gently rising
    prices["LEADER"] = _frame(100 * np.exp(0.0015 * t) * (1 + 0.01 * np.sin(t / 9)), seed=1)
    # range-bound then a breakout on 3x volume on the last day
    base = 200 + 4 * np.sin(t / 6) + 0.05 * t
    base[-1] = base[-21:-1].max() * 1.04
    vol = np.full(N, 800_000.0)
    vol[-1] = 2_600_000
    prices["BREAKER"] = _frame(base, vol, seed=2)
    # persistent downtrend: must never be recommended
    prices["FALLER"] = _frame(300 * np.exp(-0.0015 * t), seed=3)
    for i in range(12):                                       # background noise stocks
        walk = 100 * np.exp(np.cumsum(rng.normal(0, 0.012, N)))
        prices[f"NOISE{i}"] = _frame(walk, seed=10 + i)
    bench = _frame(20000 * np.exp(0.0004 * t), seed=99)
    return prices, bench


def test_indicators_and_setups():
    prices, bench = universe()
    table = scanner.scan(prices, bench, fundamentals={"LEADER": 82.0})
    by = table.set_index("symbol")
    assert "breakout_volume" in by.loc["BREAKER", "short_setups"]
    assert "stage2_trend" in by.loc["LEADER", "long_setups"] and "quality_uptrend" in by.loc["LEADER", "long_setups"]
    assert "FALLER" not in by.index
    x = scanner.indicators(prices["BREAKER"], bench)
    assert x["vol_ratio"] > 2.5 and x["close"] > x["prior_high20"]
    assert any("closed above its 20-day high on 3" in n for n in by.loc["BREAKER", "setup_notes"])


def test_plans_have_sane_risk_and_reward():
    prices, bench = universe()
    for sym in ("LEADER", "BREAKER"):
        x = scanner.indicators(prices[sym], bench)
        s, lg = recommend.plan(x, "short"), recommend.plan(x, "long")
        assert s["stop"] < s["entry"] < s["target"] and s["rr"] == pytest.approx(2.0, abs=0.02)
        assert (s["entry"] - s["stop"]) / s["entry"] <= 0.0801
        assert lg["stop"] < lg["entry"] < lg["target"] and lg["rr"] >= 2.99
        assert (lg["entry"] - lg["stop"]) / lg["entry"] <= 0.2001
        assert s["hold_days"] == 10 and lg["hold_days"] == 120


def test_scores_penalise_event_and_governance_risk():
    prices, bench = universe()
    row = scanner.scan(prices, bench).set_index("symbol").loc["BREAKER"].to_dict()
    row["symbol"] = "BREAKER"
    clean, _, flags0 = recommend.score(row, "short", None, 0.3, [], [], {})
    risky, _, flags = recommend.score(row, "short", None, -0.4, ["results on 05 Dec"], ["pledge filing"], {})
    assert risky < clean - 30 and not flags0
    assert any("event risk" in f for f in flags) and any("governance" in f for f in flags)
    learned, reasons, _ = recommend.score(row, "short", None, 0.3, [], [], {"scan:breakout_volume": 2.0})
    assert learned > clean and any("learning" in r for r in reasons)


class FakeReviewer(llm.Provider):
    def complete_json(self, system, user, max_tokens=2000):
        assert "Use only the facts given" in system and "Trade plan: entry" in user
        verdict = "avoid" if "FALLER" in user else "take"
        return {"verdict": verdict, "conviction": 4, "p_up": 0.62, "thesis": "Clean breakout, broad market supportive.",
                "risks": ["false breakout"], "plan_ok": True, "plan_note": "stop below breakout base is fine"}


@pytest.fixture
def reviewer(monkeypatch):
    llm._OVERRIDE["fakereview"] = FakeReviewer("fakereview", "v1")
    monkeypatch.setenv("RECO_PROVIDERS", "fakereview")
    yield
    llm._OVERRIDE.pop("fakereview", None)


def test_full_run_saves_lists_ai_views_and_learning_ideas(reviewer, monkeypatch):
    init_db()
    prices, bench = universe()
    monkeypatch.setattr(recommend, "fundamentals_map", lambda syms: {"LEADER": 85.0})
    monkeypatch.setattr(recommend, "fundamentals_gate", lambda syms, today: {"LEADER": ("pass", "")})   # long list: needed
    monkeypatch.setattr("research_private.daily._admin_sizing", lambda: (500000.0, 1.0, 200000.0, {"LEADER"}))
    monkeypatch.setattr("research_private.daily.headlines_for", lambda syms: {s: [f"[news] {s} order win"] for s in syms})
    day = dt.date(2026, 12, 2)
    out = recommend.run(use_llm=True, use_forecast=False, prices=prices, bench=bench, today=day)
    assert "BREAKER" in out["short"] and "LEADER" in out["long"] and "FALLER" not in out["short"] + out["long"]
    _, lists = recommend.latest()
    assert recommend.latest_days()["short"] == day
    brk = next(r for r in lists["short"] if r.symbol == "BREAKER")
    assert brk.qty > 0 and brk.qty * (brk.entry - brk.stop) <= 5000 + brk.entry      # ~1% of ₹5 lakh at risk
    assert brk.llm["fakereview:v1"]["verdict"] == "take" and brk.idea_id
    leader = next(r for r in lists["long"] if r.symbol == "LEADER")
    assert "you already hold this" in leader.flags
    with Session() as s:
        idea = s.get(TradeIdea, brk.idea_id)
        assert "scan:breakout_volume" in idea.arms and "scan+fakereview:v1" in idea.arms and idea.horizon == 10
        assert s.query(PredictionLog).filter_by(source="reco:fakereview:v1", symbol="BREAKER").count() == 1
    # re-running the same day replaces the lists instead of duplicating them
    recommend.run(use_llm=False, use_forecast=False, prices=prices, bench=bench, today=day)
    with Session() as s:
        assert s.query(Recommendation).filter_by(run_on=day, symbol="BREAKER", horizon="short").count() == 1


def test_pasted_chartink_and_screener_lists():
    init_db()
    day = dt.date(2026, 12, 3)
    assert recommend.add_list("Chartink breakouts", "NSE:TATAMOTORS, polycab\nKPITTECH; 500180 ; drop table", day) == 5
    csv_text = "Name,NSE Code,Price\nPolycab India,POLYCAB,7000\nBajaj Auto,BAJAJ-AUTO,9000\n"
    assert recommend.add_list("Screener quality", csv_text, day) == 2
    assert recommend.add_list("junk", "!!! ###", day) == 0
    with Session() as s:
        rows = {r.source: r.data["symbols"] for r in s.query(BrowserCapture).filter_by(captured_on=day)}
    assert set(rows["screen:Chartink breakouts"]) == {"TATAMOTORS", "POLYCAB", "KPITTECH", "DROP", "TABLE"}
    assert rows["screen:Screener quality"] == ["POLYCAB", "BAJAJ-AUTO"]
    lists = recommend.lists_map(days=3650)
    assert "BAJAJ-AUTO" in lists["Screener quality"]
    # a listed stock is a candidate even without a technical setup, and the reason says so
    prices, bench = universe()
    table = scanner.scan(prices, bench, lists={"My list": {"NOISE3"}})
    assert "My list" in table.set_index("symbol").loc["NOISE3", "lists"]


def test_recent_listing_and_missing_values_do_not_break_the_scan():
    """Regression: a stock with ~215 sessions had no 200-day slope (None) and crashed scoring."""
    prices, bench = universe()
    prices["NEWLIST"] = _frame(prices["LEADER"].close.values[-215:], seed=5)     # too short: not scanned
    prices["YOUNG"] = _frame(prices["LEADER"].close.values[-235:], seed=6)       # just enough history
    out = recommend.run(use_llm=False, use_forecast=False, prices=prices, bench=bench, today=dt.date(2026, 12, 4))
    assert "NEWLIST" not in out["short"] + out["long"] and out["candidates"] > 0
    table = scanner.scan(prices, bench)
    row = table.set_index("symbol").loc["LEADER"].to_dict()
    row.update(symbol="LEADER", sma200_slope=float("nan"), rs_6m=float("nan"), atr=float("nan"))
    lists = recommend.build(pd.DataFrame([row]), None, {}, {}, {}, {}, 0.0, 1.0, 1e9, set())
    assert lists == {"short": [], "long": []}                                    # missing ATR: skipped, no crash
    row["atr"] = 2.0
    lists = recommend.build(pd.DataFrame([row]), None, {}, {}, {}, {}, 0.0, 1.0, 1e9, set())
    assert lists["long"] and lists["long"][0]["facts"]["rs_6m"] == 0.0           # unknown -> neutral, still scored
