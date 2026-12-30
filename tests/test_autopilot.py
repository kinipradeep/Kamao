"""Autopilot (paper + capped live), strategy lab and screener builder. Fake Zerodha, synthetic prices."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from research_private import autopilot as ap, costs, lab, screens
from research_private.kite import settings as ksettings
from research_private.kite.store import (AdminAudit, AutoPosition, AutoState, KiteAccount, LabResult, OrderAudit,
                                         PrivateUser, Recommendation, Session, init_db)
from research_private.kite.crypto import encrypt

IST = ap.IST
DAY = dt.date(2026, 12, 7)                                   # a Monday


def at(h, m):
    return dt.datetime.combine(DAY, dt.time(h, m), IST)


class FakeKite:
    def __init__(self):
        self.ltps, self.orders, self.gtts, self.cancelled, self.deleted = {}, [], {}, [], []
        self.fills = {}

    def ltp(self, keys):
        return {k: {"last_price": self.ltps[k.split(":")[1]]} for k in keys if k.split(":")[1] in self.ltps}

    def quote(self, keys):
        return {k: {"last_price": self.ltps.get(k.split(":")[1], 100.0), "lower_circuit_limit": 1, "upper_circuit_limit": 1e6}
                for k in keys}

    def margins(self):
        return {"equity": {"net": 50_000.0}}

    def place_order(self, **k):
        oid = f"O{len(self.orders) + 1}"
        self.orders.append({**k, "order_id": oid})
        return oid

    def order_history(self, oid):
        return [self.fills.get(oid, {"status": "OPEN"})]

    def place_gtt(self, **k):
        gid = 1000 + len(self.gtts)
        self.gtts[gid] = {**k, "status": "active"}
        return gid

    def get_gtt(self, gid):
        return self.gtts[gid]

    def delete_gtt(self, gid):
        self.deleted.append(gid)

    def cancel_order(self, variety, order_id):
        self.cancelled.append(order_id)


@pytest.fixture
def world(monkeypatch):
    init_db()
    with Session() as s:
        s.query(AutoPosition).delete()
        s.query(AutoState).delete()
        s.query(LabResult).delete()
        s.query(Recommendation).filter(Recommendation.symbol.like("AP%")).delete(synchronize_session=False)
        u = s.query(PrivateUser).filter_by(username="ap_tester").one_or_none()
        if u is None:
            u = PrivateUser(username="ap_tester", password_hash="x", role="subadmin", relation="spouse")
            s.add(u)
            s.flush()
        a = s.query(KiteAccount).filter_by(owner_id=u.id).one_or_none()
        if a is None:
            a = KiteAccount(owner_id=u.id, label="ap", api_key="k", api_secret_enc=encrypt("s"))
            s.add(a)
            s.flush()
        a.trading_enabled, a.allow_intraday, a.max_order_value, a.max_orders_per_day = True, True, 1e6, 100
        a.max_position_pct = 100.0
        s.commit()
        acct_id, uid = a.id, u.id
    ap.state()
    ap.update(account_id=acct_id)
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    yield {"acct": acct_id, "uid": uid}
    with Session() as s:
        s.query(AutoPosition).delete()
        s.query(AutoState).delete()
        s.query(LabResult).delete()
        s.query(OrderAudit).filter_by(account_id=acct_id).delete()
        s.query(AdminAudit).filter_by(action="autopilot").delete()
        s.query(KiteAccount).filter_by(id=acct_id).delete()          # leave the shared test DB as we found it
        s.query(PrivateUser).filter_by(id=uid).delete()
        s.commit()


def reco(horizon, sym, entry, stop, target, score=70.0, flags=(), llm=None, hold=0, p_up=None):
    with Session() as s:
        s.add(Recommendation(run_on=DAY, horizon=horizon, rank=1, symbol=sym, score=score, close=entry, entry=entry,
                             stop=stop, target=target, rr=2.0, hold_days=hold, qty=1, setups=["gap_and_go"],
                             reasons=[], flags=list(flags), facts={}, llm=llm or {}, p_up=p_up))
        s.commit()


def test_paper_day_trade_enters_hits_target_and_pays_charges(world):
    reco("intraday", "APGAP", 100.0, 98.5, 103.0)
    reco("intraday", "APAVOID", 50.0, 49.0, 52.0, llm={"x": {"verdict": "avoid"}})
    reco("intraday", "APRESULT", 80.0, 79.0, 82.0, flags=["event risk: results on 08 Dec"])
    r = ap.cycle(now=at(9, 30), quotes={"APGAP": 100.2, "APAVOID": 50.0, "APRESULT": 80.0})
    syms = [e["symbol"] for e in r["entries"]]
    assert syms == ["APGAP"]                                         # avoid / event-risk filtered
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="paper", symbol="APGAP").one()
    assert p.product == "MIS" and p.qty * (p.entry - p.stop) <= 50_000 * 0.005 + p.entry   # ~0.5% of the pot at risk
    ap.cycle(now=at(10, 5), quotes={"APGAP": 103.4})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="paper", symbol="APGAP").one()
    assert p.status == "closed" and p.exit_reason == "target" and p.charges > 0
    assert p.pnl == pytest.approx(p.gross_pnl - p.charges)
    ap.cycle(now=at(10, 10), quotes={"APGAP": 100.0})
    with Session() as s:                                             # never re-enters the same stock the same day
        assert s.query(AutoPosition).filter_by(mode="paper", symbol="APGAP").count() == 1


def test_live_needs_lab_pass_then_places_order_stop_and_closes_by_1515(world):
    # real money needs a real edge: forecast and AI agree (a plain pick only qualifies for paper "explore" trades)
    reco("intraday", "APLIVE", 100.0, 98.5, 103.0, p_up=0.65, llm={"x": {"verdict": "take", "conviction": 4}})
    ap.update(live_on=True)
    k = FakeKite()
    k.ltps = {"APLIVE": 100.1}
    r = ap.cycle(now=at(9, 30), kite=k, quotes={"APLIVE": 100.1})
    assert all(e["mode"] == "paper" for e in r["entries"]) and not k.orders      # lab hasn't passed intraday
    with Session() as s:
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True, metrics={"judge": "luck-1"}))
        s.query(AutoPosition).delete()
        s.commit()
    r = ap.cycle(now=at(9, 31), kite=k, quotes={"APLIVE": 100.1})
    live = [e for e in r["entries"] if e["mode"] == "live"]
    assert live and k.orders[0]["product"] == "MIS" and k.orders[0]["tag"] == "kamao-auto"
    qty = live[0]["qty"]
    assert qty * 100.1 <= 50_000 * 0.10 + 1                          # live slice: 10% of the pot
    k.fills["O1"] = {"status": "COMPLETE", "average_price": 100.15}
    ap.cycle(now=at(9, 32), kite=k, quotes={"APLIVE": 100.3})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="live").one()
    assert p.status == "open" and p.entry == 100.15 and p.stop_ref == "O2"            # SL order attached
    assert k.orders[1]["order_type"] == "SL" and k.orders[1]["transaction_type"] == "SELL"
    ap.cycle(now=at(15, 16), kite=k, quotes={"APLIVE": 101.0})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="live").one()
    assert p.status == "closed" and p.exit_reason == "time" and "O2" in k.cancelled
    assert k.orders[-1]["transaction_type"] == "SELL" and k.orders[-1]["order_type"] == "MARKET"


def test_daily_loss_and_drawdown_stops(world):
    st = ap.update(live_on=True)
    with Session() as s:
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True, metrics={"judge": "luck-1"}))
        for i in range(3):                                          # -₹600 each today: -₹1,800 > 3% of ₹50,000
            s.add(AutoPosition(mode="live", style="intraday", strategy="x", symbol=f"APL{i}", product="MIS", qty=1,
                               entry=100, stop=99, opened_on=DAY, exit_by=DAY, status="closed", pnl=-600.0,
                               closed_at=at(9, 40)))
        s.commit()
    reco("intraday", "APNEXT", 100.0, 98.5, 103.0)
    r = ap.cycle(now=at(9, 45), kite=FakeKite(), quotes={"APNEXT": 100.0})
    st = ap.state()
    assert st.halted_until == DAY + dt.timedelta(days=1) and not [e for e in r["entries"] if e["mode"] == "live"]
    with Session() as s:                                            # a big loss: drawdown kill switch
        s.add(AutoPosition(mode="live", style="swing", strategy="x", symbol="APBIG", product="CNC", qty=1, entry=100,
                           stop=99, opened_on=DAY, exit_by=DAY, status="closed", pnl=-4000.0, closed_at=at(9, 50)))
        s.commit()
    ap.cycle(now=at(9, 55), kite=FakeKite(), quotes={})
    st = ap.state()
    assert st.live_killed and not st.live_on and "drawdown" in st.halted_reason


def test_kelly_regime_and_round_number_stops(world):
    with Session() as s:
        for i in range(20):
            s.add(AutoPosition(mode="paper", style="btst", strategy="x", symbol=f"APK{i}", product="CNC", qty=1, entry=100,
                               stop=99, opened_on=DAY, exit_by=DAY, status="closed", pnl=-10.0))
        s.commit()
    st = ap.state()
    c = ap.Candidate("btst", "x", "APK", 100.0, 97.0, None, 1, 70)
    assert ap.kelly_fraction("btst") == -1.0 and ap.size(st, "paper", c, 1.0) == 0      # losing style: paused
    c2 = ap.Candidate("swing", "x", "APS", 100.0, 95.0, 110.0, 10, 70)
    full, half = ap.size(st, "paper", c2, 1.0), ap.size(st, "paper", c2, 0.5)
    assert full == 50 and half == 25                                # 0.5% of ₹50,000 / ₹5 risk; weak regime halves it
    n = 300
    up = pd.DataFrame({"date": pd.bdate_range(end=DAY, periods=n), "close": np.linspace(18000, 24000, n)})
    down = up.assign(close=np.linspace(24000, 18000, n))
    assert ap.regime(up)[0] == 1.0 and ap.regime(down)[0] == 0.5
    assert ap.nudge_stop(100.1) == 99.9 and ap.nudge_stop(503.0) == 503.0 and ap.nudge_stop(2000.5) == 1998.0


def test_scale_ladder_steps_up_after_20_good_live_trades(world):
    with Session() as s:
        for i in range(20):
            s.add(AutoPosition(mode="live", style="swing", strategy="x", symbol=f"APW{i}", product="CNC", qty=1, entry=100,
                               stop=99, opened_on=DAY, exit_by=DAY, status="closed", pnl=50.0 if i % 3 else -20.0,
                               closed_at=at(9, 20) - dt.timedelta(days=i + 1)))
        s.commit()
    ap.cycle(now=at(11, 0), quotes={})
    assert ap.state().live_fraction == 0.25


# ------------------------------------------------------------------ lab + screens
def _frames(edge: bool, n=600, k=25, seed=1):
    rng = np.random.default_rng(seed)
    out = {}
    for i in range(k):
        r = rng.normal(0.0003, 0.015, n)
        c = 100 * np.exp(np.cumsum(r))
        o = np.r_[c[0], c[:-1]] * (1 + rng.normal(0, 0.002, n))
        h, l = np.maximum(o, c) * 1.004, np.minimum(o, c) * 0.996
        v = np.full(n, 1e6)
        if edge:                                                    # strong closes are followed by gap-ups
            for t in range(30, n - 1, 12):
                c[t] = c[t - 1] * 1.03
                h[t], l[t], v[t] = c[t] * 1.001, c[t - 1] * 0.999, 3e6
                o[t + 1] = c[t] * 1.02
                h[t + 1] = max(h[t + 1], o[t + 1])
        px = pd.DataFrame({"date": pd.bdate_range(end=DAY, periods=n), "open": o, "high": h, "low": l, "close": c,
                           "volume": v})
        out[f"S{i}"] = lab.frame(px)
    return out


def test_lab_passes_a_real_edge_and_rejects_noise():
    ok, m = lab.run_daily("btst_strong_close", _frames(edge=True))
    assert ok and m["out_of_sample"]["trades"] >= 30 and m["out_of_sample"]["avg_net_pct"] > 0
    ok, m = lab.run_daily("swing_pullback", _frames(edge=False))
    assert not ok                                                   # random prices: no edge after costs
    assert costs.round_trip(10_000, 10_000, "CNC") == pytest.approx(37.6, abs=0.3)   # STT 20 + DP 15.34 + others


def test_screen_builder_validates_evaluates_and_backtests():
    with pytest.raises(screens.ScreenError):
        screens.validate([{"left": "close", "op": "==", "right": 1}])
    with pytest.raises(screens.ScreenError):
        screens.validate([{"left": "nope", "op": ">", "right": 1}])
    conds = screens.validate([{"left": "sma5", "op": "crosses_above", "right": "sma20"}])
    d = pd.DataFrame({"sma5": [1, 1, 3, 3], "sma20": [2, 2, 2, 2]})
    assert screens.evaluate(d, conds).tolist() == [False, False, True, False]
    frames = _frames(edge=True, k=5)
    conds = screens.validate(screens.PRESETS["Volume breakout"])
    assert isinstance(screens.matches(conds, frames), list)
    ok, m = screens.backtest(conds, frames)
    assert "out_of_sample" in m
    sc = screens.save("AP test screen!", conds)
    assert sc.name == "AP test screen" and screens.describe(sc.conditions).startswith("Close greater than")
    lists = screens.run_active(frames)
    assert "Screen AP test screen" in lists
    screens.delete(sc.id)


def test_brokerage_per_order_matches_the_contract_note(monkeypatch):
    """Intraday and BTST are charged a flat brokerage per executed order (default Rs 20, buy and sell) + 18% GST."""
    monkeypatch.delenv("BROKERAGE_MIS_PER_ORDER", raising=False)
    monkeypatch.delenv("BROKERAGE_BTST_PER_ORDER", raising=False)
    mis = costs.round_trip(10_000, 10_000, "MIS")
    # 2 x Rs 20 + GST 18% on it, STT 0.025% sell = 2.5, stamp 0.3, txn ~0.61 (+GST), SEBI ~0.02
    assert mis == pytest.approx(40 * 1.18 + 2.5 + 0.3 + 0.614 * 1.18 + 0.02, abs=0.1)
    btst = costs.round_trip(10_000, 10_000, "BTST")
    assert btst == pytest.approx(costs.round_trip(10_000, 10_000, "CNC") + 40 * 1.18, abs=0.05)
    assert costs.product_for("btst", "CNC") == "BTST" and costs.product_for("swing", "CNC") == "CNC"
    monkeypatch.setenv("BROKERAGE_MIS_PER_ORDER", "zerodha")             # the published rule: 0.03% or Rs 20
    assert costs.round_trip(10_000, 10_000, "MIS") == pytest.approx(mis - 34 * 1.18, abs=0.1)
    monkeypatch.setenv("BROKERAGE_BTST_PER_ORDER", "zerodha")
    assert costs.round_trip(10_000, 10_000, "BTST") == pytest.approx(costs.round_trip(10_000, 10_000, "CNC"))
