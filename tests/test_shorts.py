"""Intraday shorts: the scan's short list, scoring, the decision engine, the lab, trading checks and the Autopilot's
own short limits. Synthetic data, fake Zerodha."""
import datetime as dt
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from research_private import autopilot as ap, bot, costs, decide, intraday, lab, trading
from research_private.kite.store import AutoPosition, KiteAccount, LabResult, Session, TradeIdea, init_db
from tests.test_autopilot import DAY, FakeKite, at, reco, world  # noqa: F401  (world is a fixture)

SIZING = (500000.0, 1.0, 200000.0, set())


def daily(last_close, n=120, seed=0, vol=1_000_000.0):
    rng = np.random.default_rng(seed)
    closes = last_close * (1 + rng.normal(0, 0.004, n))
    closes[-1] = last_close
    dates = pd.bdate_range(end=DAY - dt.timedelta(days=1), periods=n)
    return pd.DataFrame({"date": dates, "open": closes, "high": closes * 1.01, "low": closes * 0.99,
                         "close": closes, "volume": np.full(n, vol)})


def q(sym, prev, o, h, l, ltp, vwap, vol, uc=None):
    return {"symbol": sym, "ltp": ltp, "open": o, "high": h, "low": l, "prev_close": prev, "volume": vol,
            "vwap": vwap, "upper_circuit": uc or prev * 1.2, "ts": None}


def short_market():
    d = {"DUMPER": daily(1000), "TINY": daily(50, seed=1), "SQUEEZE": daily(500, seed=2), "RESULTS": daily(800, seed=3)}
    quotes = pd.DataFrame([
        q("DUMPER", 1000, 985, 986, 970, 970.5, 978, 900_000),            # gapped down, at the low, under VWAP
        q("TINY", 50, 49.2, 49.3, 48.5, 48.52, 48.9, 900_000),            # same shape, but ~5 crore a day
        q("SQUEEZE", 500, 510, 512, 494, 495, 503, 900_000, uc=505),      # failed gap up, but 2% from the circuit
        q("RESULTS", 800, 788, 789, 776, 776.3, 782, 900_000)])           # results due
    return d, quotes


def test_short_list_needs_a_weak_market_liquidity_and_mirrors_the_plan():
    d, quotes = short_market()
    now = at(9, 25)
    sh = {"weak": False, "fno": set()}
    intraday.build(quotes, d, "intraday", now, {}, {"RESULTS": ["results on 08 Dec"]}, {}, {}, SIZING, shorts=sh)
    assert sh["recs"] == []                                         # normal market: no shorts at all
    sh = {"weak": True, "fno": set()}
    intraday.build(quotes, d, "intraday", now, {}, {"RESULTS": ["results on 08 Dec"]}, {}, {}, SIZING, shorts=sh)
    assert [r["symbol"] for r in sh["recs"]] == ["DUMPER"]           # TINY illiquid, SQUEEZE near circuit, RESULTS due
    r = sh["recs"][0]
    assert r["horizon"] == "ishort" and r["side"] == "SELL" and r["hold_days"] == 0
    assert {"gap_down_go", "prev_low_break"} <= set(r["setups"])
    assert r["target"] < r["entry"] < r["stop"] and r["rr"] == pytest.approx(2.0, abs=0.02)
    assert (r["stop"] - r["entry"]) / r["entry"] <= 0.0151
    assert any("short" in f for f in r["flags"])
    sh = {"weak": True, "fno": {"RELIANCE"}}                         # F&O list known and DUMPER isn't on it
    intraday.build(quotes, d, "intraday", now, {}, {}, {}, {}, SIZING, shorts=sh)
    assert sh["recs"] == []


def test_short_ideas_are_scored_the_other_way_round():
    idea = TradeIdea(made_on=DAY, symbol="X", p_up=0.5, exp_pct=0.0, entry=100.0, stop=101.0, target=98.0, horizon=0)
    day = lambda h, l, c: pd.DataFrame({"date": [pd.Timestamp(DAY)], "open": [100], "high": [h], "low": [l],
                                        "close": [c], "volume": [1e6]})
    assert bot.is_short(idea)
    outcome, ret, _ = bot.simulate(idea, day(100.5, 97.5, 98.2))
    assert outcome == "target" and ret == pytest.approx(0.02)
    outcome, ret, _ = bot.simulate(idea, day(101.5, 97.5, 98.2))     # stop counts first when both were touched
    assert outcome == "stop" and ret == pytest.approx(-0.01)
    outcome, ret, _ = bot.simulate(idea, day(100.8, 99.0, 99.5))
    assert outcome == "time" and ret == pytest.approx(0.005)
    assert costs.net_return(100, 98, product="MIS", side="SELL") > 0 > costs.net_return(100, 101, product="MIS", side="SELL")


def test_decision_engine_reads_evidence_reversed_for_shorts():
    rec = SimpleNamespace(horizon="ishort", setups=["gap_down_go"], llm={}, symbol="X", score=70.0, rr=2.0, p_up=0.3,
                          flags=[], facts={"ret_3m": -0.3})
    ctx = {"lists": {}, "alerts": {}, "arms": {}, "regime_ok": 0.0}
    f = decide.gather(rec, ctx).feats
    assert f["p_up"] == pytest.approx(0.7) and f["rs"] == pytest.approx(0.8) and f["regime_ok"] == 1.0
    v = decide.judge(decide.Evidence("X", "ishort", f), 100.0, 101.0, 98.0, "ishort", None, 0.35)
    assert v.cost_r > 0 and v.breakeven == pytest.approx((1 + v.cost_r) / 3)       # reward:risk 2 read correctly
    long_rec = SimpleNamespace(**{**rec.__dict__, "horizon": "intraday"})
    assert decide.gather(long_rec, ctx).feats["p_up"] == pytest.approx(0.3)


def test_lab_tests_the_short_breakdown_after_charges():
    rows = []
    for k, day in enumerate(pd.bdate_range("2026-01-01", periods=120)):
        base = 1000.0
        bars = [(base, base + 2, base - 2, base, 1000)]                 # opening range 998-1002
        bars.append((base - 1, base - 1, base - 6, base - 5, 5000))     # breaks down on heavy volume
        px = base - 5
        for i in range(2, 25):
            px -= 1.5 if k % 3 else -1.5                                 # two days in three keep falling
            bars.append((px, px + 0.5, px - 0.5, px, 1000))
        for i, (o, h, l, c, v) in enumerate(bars):
            rows.append({"date": day + pd.Timedelta(hours=9, minutes=15 + 15 * i), "open": o, "high": h, "low": l,
                         "close": c, "volume": v})
    ok, m = lab.run_orb({"FALLER": pd.DataFrame(rows)}, side="SELL")
    assert m["out_of_sample"]["trades"] >= 30 and m["in_sample"]["avg_net_pct"] > 0 and ok
    assert lab.STYLE["intraday_orb_short"] == ap.SHORT and ap.LAB_FOR[ap.SHORT] == ("intraday_orb_short",)


def acct():
    return KiteAccount(id=None, owner_id=0, label="t", api_key="k", api_secret_enc="x", trading_enabled=True,
                       max_order_value=1e6, max_orders_per_day=100, max_position_pct=100.0, risk_per_trade_pct=1.0,
                       allow_intraday=True, allow_short=False, max_short_value=20000.0)


def test_trading_checks_for_shorts_and_overnight_short_sales():
    init_db()
    a = acct()
    quote = {"last_price": 100.0, "lower_circuit_limit": 80, "upper_circuit_limit": 120}
    morning = at(10, 0)
    t = trading.Ticket(symbol="X", side="SELL", qty=10, price=100.0, product="CNC")
    assert any("short sale" in p for p in trading.risk_problems(t, a, quote, 1e6, morning, False, held=5))
    assert not trading.risk_problems(t, a, quote, 1e6, morning, False, held=10)         # selling what you own
    s = trading.Ticket(symbol="X", side="SELL", qty=100, price=100.0, product="MIS", stop_loss=101.0)
    assert any("switched off" in p for p in trading.risk_problems(s, a, quote, 1e6, morning, True))
    a.allow_short = True
    assert not trading.risk_problems(s, a, quote, 1e6, morning, True)
    big = trading.Ticket(symbol="X", side="SELL", qty=300, price=100.0, product="MIS", stop_loss=101.0)
    assert any("short limit" in p for p in trading.risk_problems(big, a, quote, 1e6, morning, True))
    assert any("15:00" in p for p in trading.risk_problems(s, a, quote, 1e6, at(15, 5), True))
    near = {**quote, "upper_circuit_limit": 102}
    assert any("upper circuit" in p for p in trading.risk_problems(s, a, near, 1e6, morning, True))
    wrong = trading.Ticket(symbol="X", side="SELL", qty=10, price=100.0, product="MIS", stop_loss=99.0)
    assert any("wrong side" in p for p in trading.risk_problems(wrong, a, quote, 1e6, morning, True))
    # an intraday SELL that closes your own intraday long isn't a short
    k = SimpleNamespace(positions=lambda: {"net": [{"tradingsymbol": "X", "product": "MIS", "quantity": 100}]})
    assert trading.sell_context(s, k) == (False, None)
    k = SimpleNamespace(positions=lambda: {"net": []})
    assert trading.sell_context(s, k) == (True, None)


def short_reco(sym, entry=100.0, stop=101.0, target=98.0):
    reco("ishort", sym, entry, stop, target, p_up=0.3, llm={"x": {"verdict": "take", "conviction": 4}})


def test_paper_short_respects_the_short_limits_and_covers_at_target(world):
    short_reco("APSHA")
    short_reco("APSHB")
    r = ap.cycle(now=at(9, 30), quotes={"APSHA": 99.95, "APSHB": 99.9})
    shorts = [e for e in r["entries"] if e.get("side") == "SELL"]
    assert len(shorts) == 1 and shorts[0]["mode"] == "paper"         # max one open short
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="paper", side="SELL").one()
    assert p.product == "MIS" and p.stop > p.entry and p.target < p.entry
    assert p.qty * (p.stop - p.entry) <= 50_000 * 0.0025 + p.stop    # 0.25% of the pot at risk, not 0.5%
    assert p.qty * p.entry <= 50_000 * 0.20 + p.entry                # all shorts <= 20% of the pot
    ap.cycle(now=at(10, 0), quotes={p.symbol: 97.9})
    with Session() as s:
        p = s.get(AutoPosition, p.id)
    assert p.status == "closed" and p.exit_reason == "target" and p.gross_pnl > 0 and p.pnl == pytest.approx(p.gross_pnl - p.charges)


def test_shorts_switch_off_and_daily_stop(world):
    ap.update(shorts_paper=False)
    short_reco("APSHC")
    assert not ap.cycle(now=at(9, 30), quotes={"APSHC": 100.0})["entries"]
    ap.update(shorts_paper=True, short_daily_loss_pct=0.5)
    with Session() as s:                                              # a short that already lost ₹300 today
        s.add(AutoPosition(mode="paper", style=ap.SHORT, strategy="gap_down_go", symbol="APOLD", product="MIS",
                           side="SELL", qty=100, entry=100.0, stop=103.0, opened_on=DAY, exit_by=DAY, status="closed",
                           exit_price=103.0, pnl=-300.0, closed_at=at(9, 26)))
        s.commit()
    assert not ap.cycle(now=at(9, 31), quotes={"APSHC": 100.0})["entries"]
    assert "daily loss" in ap.shorts_blocked(ap.state(), "paper", DAY, {})


def test_live_short_needs_its_own_opt_in_lab_pass_and_the_accounts_short_permission(world):
    short_reco("APSHL")
    ap.update(live_on=True, shorts_paper=False)
    with Session() as s:
        s.add(LabResult(strategy="intraday_orb_short", style=ap.SHORT, passed=True, metrics={"judge": "luck-1"}))
        s.commit()
    k = FakeKite()
    k.ltps = {"APSHL": 100.0}
    ap.cycle(now=at(9, 30), kite=k, quotes={"APSHL": 100.0})
    assert not k.orders                                                # real-money shorts not switched on
    ap.update(shorts_live=True)
    r = ap.cycle(now=at(9, 31), kite=k, quotes={"APSHL": 100.0})
    assert not k.orders and any("Short selling is switched off" in e.get("refused", "") for e in r["entries"])
    with Session() as s:
        a = s.get(KiteAccount, world["acct"])
        a.allow_short, a.max_short_value = True, 1000.0
        s.commit()
    r = ap.cycle(now=at(9, 32), kite=k, quotes={"APSHL": 100.0})
    assert not k.orders and any("short limit" in e.get("refused", "") for e in r["entries"])
    with Session() as s:
        s.get(KiteAccount, world["acct"]).max_short_value = 1e6
        s.commit()
    r = ap.cycle(now=at(9, 33), kite=k, quotes={"APSHL": 100.0})
    o = k.orders[0]
    assert o["transaction_type"] == "SELL" and o["product"] == "MIS" and o["price"] < 100.0
    assert o["quantity"] * 100 <= 50_000 * 0.10 + 1                   # live slice
    k.fills["O1"] = {"status": "COMPLETE", "average_price": 99.9}
    ap.cycle(now=at(9, 34), kite=k, quotes={"APSHL": 99.8})
    sl = k.orders[1]
    assert sl["order_type"] == "SL" and sl["transaction_type"] == "BUY" and sl["trigger_price"] > 99.9
    ap.cycle(now=at(15, 16), kite=k, quotes={"APSHL": 99.0})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="live").one()
    assert p.status == "closed" and p.exit_reason == "time" and p.side == "SELL" and p.gross_pnl > 0
    assert "O2" in k.cancelled and k.orders[-1]["transaction_type"] == "BUY" and k.orders[-1]["order_type"] == "MARKET"


def test_ds_chartink_alerts_feed_the_short_list_and_never_back_a_long():
    from research_private import chartink
    from research_private.kite import server
    assert chartink.mode_for("DS Opening range breakdown") == "ishort"
    assert chartink.setup_key("DS Opening range breakdown") == "ck_opening_range_breakdown"
    d, quotes = short_market()
    # a stock with no Kamao short setup of its own still makes the list from a DS alert, on a weak day
    d["QUIET"] = daily(900, seed=9)
    quotes = pd.concat([quotes, pd.DataFrame([q("QUIET", 900, 899, 903, 896, 897, 899.5, 900_000)])])
    sh = {"weak": True, "fno": set(), "chartink": {"QUIET": ["DS Opening range breakdown"]}}
    intraday.build(quotes, d, "intraday", at(9, 25), {}, {}, {}, {}, SIZING, shorts=sh)
    quiet = next(r for r in sh["recs"] if r["symbol"] == "QUIET")
    assert "ck_opening_range_breakdown" in quiet["setups"] and quiet["stop"] > quiet["entry"]
    sh = {"weak": False, "fno": set(), "chartink": {"QUIET": ["DS Opening range breakdown"]}}
    intraday.build(quotes, d, "intraday", at(9, 25), {}, {}, {}, {}, SIZING, shorts=sh)
    assert sh["recs"] == []                                          # the alert doesn't override the market filter
    assert server._chartink_rescan("ishort", at(14, 45)) is None     # after the 14:30 rolling cut-off: no rescan
    # evidence stays on its own side
    ctx = {"lists": {}, "alerts": {"X": {"CK DT breakout"}}, "short_alerts": {"X": {"CK DS breakdown"}},
           "short_lists": {}, "arms": {}, "regime_ok": 0.5}
    base = dict(setups=[], llm={}, symbol="X", score=60.0, rr=2.0, p_up=None, flags=[], facts={})
    long_ev = decide.gather(SimpleNamespace(horizon="intraday", **base), ctx)
    short_ev = decide.gather(SimpleNamespace(horizon="ishort", **base), ctx)
    assert long_ev.sources == ["CK DT breakout"] and short_ev.sources == ["CK DS breakdown"]
