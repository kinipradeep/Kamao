"""Holdings review, trade-ideas bot, outcomes, rewards, adaptive threshold, post-mortem lessons."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from research_private import bot, llm, review
from research_private.kite.store import ArmState, Lesson, Session, TradeIdea, init_db


def bars(start, closes, spread=0.01):
    d = pd.bdate_range(start, periods=len(closes))
    c = np.asarray(closes, float)
    return pd.DataFrame({"date": d, "open": c, "high": c * (1 + spread), "low": c * (1 - spread), "close": c,
                         "volume": 1e5})


@pytest.fixture(autouse=True)
def clean():
    init_db()
    with Session() as s:
        for m in (TradeIdea, ArmState, Lesson):
            s.query(m).delete()
        s.commit()


# ------------------------------------------------------------------ planning + simulation
def test_plan_keeps_reward_to_risk_at_least_1_5():
    stop, target = bot.plan(100, low5_pct=-3, exp20_pct=2, high20_pct=12, atr_val=1.0)
    assert stop <= 97 and (target - 100) >= 1.5 * (100 - stop) - 0.11
    stop, _ = bot.plan(100, low5_pct=-40, exp20_pct=2, high20_pct=12, atr_val=1.0)
    assert stop >= 85                                                   # never risk more than 15%


def test_simulate_target_stop_sameday_and_time():
    made = dt.date(2026, 1, 1)
    i = TradeIdea(made_on=made, symbol="X", p_up=0.7, exp_pct=5, entry=100, stop=95, target=110, horizon=20)
    up = bars("2026-01-02", [100 + i for i in range(25)])
    assert bot.simulate(i, up)[0] == "target"
    down = bars("2026-01-02", [100 - i for i in range(25)])
    assert bot.simulate(i, down)[0] == "stop"
    both = bars("2026-01-02", [100] * 25, spread=0.12)                  # day range covers stop AND target
    assert bot.simulate(i, both)[0] == "stop"                           # conservative
    flat = bars("2026-01-02", [101] * 25)
    out, ret, _ = bot.simulate(i, flat)
    assert out == "time" and abs(ret - 0.01) < 1e-9
    assert bot.simulate(i, bars("2026-01-02", [101] * 5)) is None       # not matured yet


# ------------------------------------------------------------------ propose -> outcomes -> learn
def payload(rows, views=None):
    return {"as_of": "2026-03-02", "predictions": rows, "llm_views": views or {}}


def pred(sym, p, exp=4.0, sent=0.1):
    return {"symbol": sym, "close": 100.0, "p_up_20d": p, "p_up_20d_blend": p, "exp_pct_20d": exp,
            "low_pct_20d": -6, "high_pct_20d": 12, "low_pct_5d": -3, "sentiment": sent}


def test_propose_filters_and_sizes():
    hist = bars("2025-01-01", [100] * 300)
    prices = {s: hist for s in ("AAA", "BBB", "CCC", "DDD", "EEE")}
    p = payload([pred("AAA", 0.72), pred("BBB", 0.55), pred("CCC", 0.70, sent=-0.5),
                 pred("DDD", 0.80), pred("EEE", 0.75, exp=-1)],
                views={"anthropic:m": [{"symbol": "AAA", "p_up_20d": 0.65}]})
    ideas = bot.propose(p, prices, equity=500000, risk_pct=1.0, max_value=200000, held={"DDD"})
    syms = {i.symbol for i in ideas}
    assert syms == {"AAA"}            # BBB below threshold, CCC negative news, DDD already held, EEE negative exp
    a = ideas[0]
    assert a.arms == ["quant", "quant+anthropic:m"] and a.qty_suggested > 0 and a.stop < 100 < a.target
    assert bot.propose(p, prices, 500000, held={"DDD"}) == []       # idempotent per day


def test_outcomes_reward_winners_and_penalise_losers():
    hist = bars("2025-01-01", [100] * 300)
    made = dt.date(2026, 3, 2)
    up = pd.concat([hist, bars("2026-03-03", [100 + 2 * i for i in range(25)])])
    down = pd.concat([hist, bars("2026-03-03", [100 - 2 * i for i in range(25)])])
    p = payload([pred("WIN", 0.7), pred("LOSE", 0.7)],
                views={"gemini:m": [{"symbol": "LOSE", "p_up_20d": 0.7}]})
    bot.propose(p, {"WIN": hist, "LOSE": hist}, made_on=made)
    with Session() as s:
        lose = s.scalar(__import__("sqlalchemy").select(TradeIdea).where(TradeIdea.symbol == "LOSE"))
    bot.skip(lose.id)                                                   # skipped ideas still count
    closed = bot.outcomes({"WIN": up, "LOSE": down})
    assert len(closed) == 2
    w = bot.learn(closed)
    assert w["quant+gemini:m"] < 1.0                                    # its only idea lost
    assert 0.75 <= w["quant+gemini:m"] and w["quant"] <= 1.25          # bounded steps
    with Session() as s:
        st = {i.symbol: (i.status, i.outcome) for i in s.query(TradeIdea)}
    assert st["WIN"] == ("skipped", "target") or st["WIN"][1] == "target"
    assert st["LOSE"] == ("skipped", "stop")
    assert bot.learn(closed) is not None


def test_threshold_learns_from_results():
    assert bot.threshold() == bot.DEFAULT_THRESHOLD
    with Session() as s:
        for k in range(40):                                            # low-probability ideas lose, high ones win
            p = 0.56 if k % 2 else 0.70
            s.add(TradeIdea(made_on=dt.date(2026, 1, 1) + dt.timedelta(days=k), symbol=f"S{k}", p_up=p, exp_pct=3,
                            entry=100, stop=95, target=110, r_multiple=(-1.0 if p < 0.6 else 1.5), status="skipped"))
        s.commit()
    assert 0.575 <= bot.threshold() <= 0.70


class FakeLLM(llm.Provider):
    def __init__(self):
        super().__init__("fake", "m")
        self.prompts = []

    def complete_json(self, system, user, max_tokens=2000):
        self.prompts.append(user)
        if "post-mortem" in user:
            return {"lesson": "Results were due inside the window; avoid entries 3 days before results.",
                    "tag": "earnings_risk"}
        return {"p_up": 0.6, "expected_pct": 2.0, "rationale": "ok", "key_risks": []}


def test_lessons_written_and_fed_back_to_prompts():
    made = dt.date(2026, 3, 2)
    hist = bars("2025-01-01", [100] * 300)
    bot.propose(payload([pred("LOSE", 0.7)]), {"LOSE": hist}, made_on=made)
    closed = bot.outcomes({"LOSE": pd.concat([hist, bars("2026-03-03", [100 - 2 * i for i in range(25)])])})
    f = FakeLLM()
    assert bot.write_lessons(closed, f) == 1
    assert bot.write_lessons(closed, f) == 0                           # once per idea
    lessons = bot.recent_lessons()
    assert lessons and "earnings_risk" in lessons[0]
    from research_private.predict import overlay
    preds = pd.DataFrame([{"symbol": "AAA", "close": 100.0, "p_up_20d": 0.7, "exp_pct_20d": 3.0,
                           "low_pct_20d": -5.0, "high_pct_20d": 9.0}])
    feats = pd.DataFrame([{"symbol": "AAA", "ret_5": 0.01, "ret_20": 0.02, "ret_60": 0.05, "rsi_14": 55,
                           "dist_52wh": -0.05, "sent": 0.1}])
    overlay.run(preds, feats, {}, [f], h=20, lessons=lessons)
    assert "avoid entries 3 days before results" in f.prompts[-1]


# ------------------------------------------------------------------ holdings review
def test_review_scores_and_triggers():
    bench = bars("2025-01-01", np.linspace(100, 130, 300))
    strong_px = bars("2025-01-01", np.linspace(100, 180, 300) * (1 + 0.01 * np.sin(np.arange(300) / 3)))
    weak_px = bars("2025-01-01", np.linspace(180, 100, 300))
    good_f = review.fundamental_from_capture({"roce": 25, "roe": 20, "debt_to_equity": 0.1, "profit_growth_3y": 15,
                                              "sales_growth_3y": 12, "pe": 25, "promoter_holding": 60, "pledged_pct": 0})
    bad_f = review.fundamental_from_capture({"roce": 6, "roe": 5, "debt_to_equity": 2.0, "profit_growth_3y": -5,
                                             "sales_growth_3y": 2, "pe": 80, "promoter_holding": 30, "pledged_pct": 20})
    assert good_f[0] == 100 and bad_f[0] == 0
    assert review.fundamental_from_capture({"pe": 20})[0] is None       # too little data to judge
    hold = review.review_one("GOOD", strong_px, bench, good_f, {"p_up_20d": 0.62, "exp_pct_20d": 2,
                                                                "low_pct_20d": -5, "high_pct_20d": 8}, 0.2, [], 10)
    sell = review.review_one("BAD", weak_px, bench, bad_f, {"p_up_20d": 0.35, "exp_pct_20d": -3,
                                                            "low_pct_20d": -9, "high_pct_20d": 4}, -0.4, [], 5)
    big = review.review_one("BIG", strong_px, bench, good_f, None, None, [], 35)
    gov = review.review_one("GOV", strong_px, bench, good_f, None, None, ["auditor filing"], 5)
    assert hold["action"] == "HOLD" and hold["score"] > 60
    assert sell["action"] == "SELL" and sell["score"] < 35
    assert any("weak fundamentals and weak price trend" in r for r in sell["reasons"])
    assert big["action"] == "REVIEW" and any("concentration" in r for r in big["reasons"])
    assert gov["action"] in ("REVIEW", "SELL") and any("governance" in r for r in gov["reasons"])


def test_review_run_end_to_end(monkeypatch):
    from research_private import browser_capture, daily, sentiment
    from research_private.kite import sync
    monkeypatch.setattr(sync, "holdings_frame", lambda acct=None: pd.DataFrame([
        {"tradingsymbol": "UPCO", "exchange": "NSE", "qty": 10, "value": 1800.0, "pnl_pct": 20.0, "weight_pct": 60.0,
         "last_price": 180.0},
        {"tradingsymbol": "DNCO", "exchange": "NSE", "qty": 10, "value": 1000.0, "pnl_pct": -30.0, "weight_pct": 40.0,
         "last_price": 100.0}]))
    series = {"UPCO": bars("2025-01-01", np.linspace(100, 180, 300)),
              "DNCO": bars("2025-01-01", np.linspace(180, 100, 300)),
              "NIFTY 50": bars("2025-01-01", np.linspace(100, 120, 300))}
    monkeypatch.setattr(sync, "candles", lambda sym, *a, **k: series[sym])
    monkeypatch.setattr(daily, "load_latest", lambda: {"predictions": [
        {"symbol": "DNCO", "p_up_20d": 0.3, "exp_pct_20d": -4, "low_pct_20d": -10, "high_pct_20d": 3}]})
    monkeypatch.setattr(daily, "events_frame", lambda: pd.DataFrame(
        [{"symbol": "DNCO", "kind": "pledge", "filed_at": pd.Timestamp.now(tz="UTC")}]))
    monkeypatch.setattr(sentiment, "latest", lambda *a: pd.DataFrame({"symbol": ["DNCO"], "sent": [-0.5]}))
    monkeypatch.setattr(browser_capture, "latest_day", lambda: {"rows": [
        ("screener", "DNCO", {"roce": 5, "roe": 4, "debt_to_equity": 2, "profit_growth_3y": -10, "pe": 90})]})
    out = review.run()
    acts = dict(zip(out.symbol, out.action))
    assert acts["DNCO"] == "SELL" and acts["UPCO"] == "REVIEW"        # UPCO: 60% concentration
    assert out.iloc[0].symbol == "DNCO"                                 # SELLs listed first


def test_pages_render():
    from research_private.kite.server import tpl

    class U:
        role, username, display_name = "admin", "kini", "Kini"
    i = TradeIdea(id=1, made_on=dt.date(2026, 3, 2), symbol="AAA", p_up=0.7, exp_pct=4, entry=100, stop=95,
                  target=110, qty_suggested=40, reasons=["P(up 20d) 70%"], status="proposed")
    html = tpl.get_template("p_ideas.html").render(me=U(), csrf="x", open_=[i], live=[], done=[],
                                                   stats={"threshold": 0.6, "closed": 0})
    assert "source=idea:1" in html and "Choose qty" in html
    html = tpl.get_template("p_review.html").render(me=U(), csrf="x", rows=[{
        "symbol": "AAA", "action": "SELL", "score": 20.0, "fundamental": 10.0, "technical": 25.0, "p_up_20d": 0.3,
        "weight_pct": 12.0, "pnl_pct": -8.0, "reasons": ["weak"], "last_price": 100.0}])
    assert "Sell ticket" in html
    html = tpl.get_template("p_learning.html").render(me=U(), csrf="x", arms=[], lessons=[],
                                                      stats={"threshold": 0.6, "closed": 0})
    assert "How the bot is learning" in html
