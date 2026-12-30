"""Trailing stops: the rule, the lab comparison, the Autopilot (paper + broker-side moves) and the manual option."""
import datetime as dt

import pandas as pd
import pytest

from research_private import autopilot as ap, lab, trail, trading
from research_private.kite.store import (AutoPosition, KiteAccount, LabResult, OrderAudit, Session, TrailWatch,
                                         init_db)
from tests.test_autopilot import DAY, FakeKite, at, reco, world  # noqa: F401  (world is a fixture)


def test_the_stop_only_tightens_breakeven_at_1r_then_follows():
    lv = lambda best, cur=98.0, **k: trail.level("BUY", 100.0, 98.0, best, cur, "MIS", **k)
    assert lv(101.9) == 98.0                                         # under 1R: unchanged
    from research_private import costs
    assert lv(102.0) == pytest.approx(100.0 * (1 + costs.cost_pct("MIS")))   # 1R: breakeven plus costs
    assert lv(103.0, bar_low=102.2, vwap=101.5) == pytest.approx(102.2)   # 1.5R+: last 15-min low / VWAP
    assert lv(103.0) == pytest.approx(101.0)                         # no bars: 1R behind the best price
    assert lv(103.0, cur=102.8, bar_low=102.2) == 102.8              # never loosens
    sh = trail.level("SELL", 100.0, 102.0, 96.5, 102.0, "MIS", bar_high=97.2, vwap=98.0)
    assert sh == pytest.approx(97.2)                                 # short mirror: lower of bar high / VWAP
    cnc = trail.level("BUY", 100.0, 95.0, 110.0, 95.0, "CNC", low10=104.0, atr=2.0)
    assert cnc == pytest.approx(105.0)                               # max(10-day low, best - 2.5 ATR)
    assert trail.worth_moving("BUY", 98.0, 100.11, 102.0) and not trail.worth_moving("BUY", 98.0, 98.05, 102.0)
    assert not trail.worth_moving("BUY", 98.0, 101.95, 102.0)        # would fire straight away


def runner_days(n=120):
    """Opening-range breakouts that keep running all day on two days in three: trailing should beat a 2R cap."""
    rows = []
    for k, day in enumerate(pd.bdate_range("2026-01-01", periods=n)):
        px = 1000.0
        bars = [(px, px + 2, px - 2, px, 1000), (px + 1, px + 5, px + 1, px + 4, 5000)]
        px += 4
        for _ in range(23):
            step = 3.0 if k % 3 else -2.0
            bars.append((px, px + max(step, 0) + 0.5, px + min(step, 0) - 0.5, px + step, 1000))
            px += step
        for i, (o, h, lo, c, v) in enumerate(bars):
            rows.append({"date": day + pd.Timedelta(hours=9, minutes=15 + 15 * i), "open": o, "high": h, "low": lo,
                         "close": c, "volume": v})
    return {"RUNNER": pd.DataFrame(rows)}


def test_lab_compares_trailing_with_fixed_exits():
    init_db()
    data = runner_days()
    ok_f, fixed = lab.run_orb(data)
    ok_t, trailing = lab.run_orb(data, trail=True)
    assert ok_t and trailing["out_of_sample"]["avg_net_pct"] > fixed["out_of_sample"]["avg_net_pct"]
    with Session() as s:
        s.query(LabResult).delete()
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=ok_f, metrics={**fixed, "judge": "luck-1"}))
        s.add(LabResult(strategy="intraday_orb_trail", style="intraday", passed=ok_t, metrics={**trailing, "judge": "luck-1"}))
        s.commit()
    assert lab.trailing_wins(("intraday_orb",)) and not lab.trailing_wins(("swing_breakout",))
    with Session() as s:
        s.query(LabResult).delete()
        s.commit()


class TrailKite(FakeKite):
    def __init__(self):
        super().__init__()
        self.modified = []
        self.fail = False

    def modify_order(self, **k):
        if self.fail:
            raise RuntimeError("Order cannot be modified")
        self.modified.append(k)
        return k["order_id"]


def lab_says_trail():
    with Session() as s:
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True,
                        metrics={"judge": "luck-1", "out_of_sample": {"avg_net_pct": 0.2}}))
        s.add(LabResult(strategy="intraday_orb_trail", style="intraday", passed=True,
                        metrics={"judge": "luck-1", "out_of_sample": {"avg_net_pct": 0.4}}))
        s.commit()


def test_paper_trade_trails_and_exits_on_the_trailed_stop_with_a_profit(world, monkeypatch):
    monkeypatch.setattr(trail, "context", lambda *a, **k: {})
    reco("intraday", "APRUN", 100.0, 98.5, 103.0, p_up=0.65, llm={"x": {"verdict": "take", "conviction": 4}})
    ap.cycle(now=at(9, 30), quotes={"APRUN": 100.0})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(symbol="APRUN", mode="paper").one()
    assert not p.trail and p.target == 103.0                         # lab hasn't shown trailing helps: fixed exits
    with Session() as s:
        s.query(AutoPosition).delete()
        s.query(AutoPosition).filter_by(symbol="APRUN").delete()
        s.commit()
    lab_says_trail()
    reco("intraday", "APRUN2", 100.0, 98.5, 103.0, p_up=0.65, llm={"x": {"verdict": "take", "conviction": 4}})
    ap.cycle(now=at(9, 31), quotes={"APRUN2": 100.0})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(symbol="APRUN2", mode="paper").one()
    assert p.trail and p.target is None and p.init_stop == p.stop
    e, r = p.entry, p.entry - p.init_stop                             # 1R
    ap.cycle(now=at(9, 40), quotes={"APRUN2": e + 1.1 * r})
    with Session() as s:
        p = s.query(AutoPosition).get(p.id)
    assert p.stop > p.entry                                           # breakeven plus costs
    ap.cycle(now=at(10, 0), quotes={"APRUN2": e + 3 * r})              # runs well past the old 2R target
    with Session() as s:
        p = s.query(AutoPosition).get(p.id)
    assert p.status == "open" and p.stop == pytest.approx(e + 2 * r, abs=0.02)       # 1R behind the best
    ap.cycle(now=at(10, 30), quotes={"APRUN2": e + 1.9 * r})
    with Session() as s:
        p = s.query(AutoPosition).get(p.id)
    assert p.status == "closed" and p.exit_reason == "trail" and p.pnl > 0


def test_live_trailing_moves_the_brokers_stop_first(world, monkeypatch):
    monkeypatch.setattr(trail, "context", lambda *a, **k: {})
    lab_says_trail()
    reco("intraday", "APLIVET", 100.0, 98.5, 103.0, p_up=0.65, llm={"x": {"verdict": "take", "conviction": 4}})
    ap.update(live_on=True, paper_on=False)
    k = TrailKite()
    k.ltps = {"APLIVET": 100.0}
    ap.cycle(now=at(9, 30), kite=k, quotes={"APLIVET": 100.0})
    k.fills["O1"] = {"status": "COMPLETE", "average_price": 100.0}
    ap.cycle(now=at(9, 31), kite=k, quotes={"APLIVET": 100.0})
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="live").one()
    assert p.trail and p.stop_ref == "O2"
    k.fail = True
    ap.cycle(now=at(9, 40), kite=k, quotes={"APLIVET": 103.0})
    with Session() as s:
        p = s.query(AutoPosition).get(p.id)
    assert p.stop == p.init_stop and "not moved" in p.note           # broker refused: Kamao's copy unchanged
    k.fail = False
    ap.cycle(now=at(9, 41), kite=k, quotes={"APLIVET": 103.0})
    with Session() as s:
        p = s.query(AutoPosition).get(p.id)
        acts = [a.action for a in s.query(OrderAudit).filter_by(account_id=world["acct"])]
    m = k.modified[-1]
    assert m["order_id"] == "O2" and m["trigger_price"] == p.stop and p.stop > p.entry and "modify" in acts


def test_manual_trailing_stop_is_watched_moved_and_finished(world, monkeypatch):
    monkeypatch.setattr(trail, "context", lambda *a, **k: {})
    k = TrailKite()
    k.ltps = {"MANUAL": 100.0}
    k.fills = {}
    with Session() as s:
        s.query(TrailWatch).delete()
        s.commit()
    t = trading.Ticket(symbol="MANUAL", side="BUY", qty=10, price=100.0, product="MIS", stop_loss=98.0, trail=True)
    trading._watch(world["uid"], world["acct"], "zerodha", t, {"sl_order": "SL9"})
    with Session() as s:                                               # the test's trading day
        s.query(TrailWatch).filter_by(symbol="MANUAL").update({"opened_on": DAY})
        s.commit()
    clients = {("zerodha", world["acct"]): k}
    monkeypatch.setattr(trading, "get_client", lambda *a, **kw: k)
    k.ltps["MANUAL"] = 102.5
    moved = trading.trail_manual(now=at(10, 0), clients=clients)
    assert moved and k.modified[-1]["order_id"] == "SL9" and k.modified[-1]["trigger_price"] > 100.0
    k.fills["SL9"] = {"status": "COMPLETE"}
    trading.trail_manual(now=at(10, 5), clients=clients)
    with Session() as s:
        w = s.query(TrailWatch).filter_by(symbol="MANUAL").one()
    assert w.status == "done" and w.stop > w.init_stop
    trading._watch(world["uid"], world["acct"], "zerodha", trading.Ticket(symbol="NOTRAIL", side="BUY", qty=1,
                   price=10.0, product="MIS", stop_loss=9.0), {"sl_order": "SL10"})
    with Session() as s:
        assert not s.query(TrailWatch).filter_by(symbol="NOTRAIL").count()     # not ticked: not watched
        s.query(TrailWatch).delete()
        s.commit()


def test_dhan_moves_stops_in_place():
    from research_private import dhan

    class HTTP:
        calls = []

        def call(self, method, path, body=None, order=False):
            HTTP.calls.append((method, path, body))
            return {"orderId": "x"}

    k = dhan.DhanKite(HTTP(), allow_orders=True)
    k.modify_order(order_id="D7", order_type="SL", quantity=5, price=100.5, trigger_price=100.0)
    k.modify_gtt(trigger_id="F3", trigger_type="two-leg", tradingsymbol="INFY", trigger_values=[1550.0, 1700.0],
                 orders=[{"transaction_type": "SELL", "quantity": 2, "price": 1542.3, "product": "CNC"},
                         {"transaction_type": "SELL", "quantity": 2, "price": 1700.0, "product": "CNC"}])
    (m1, p1, b1), (m2, p2, b2) = HTTP.calls[-2:]
    assert (m1, p1) == ("PUT", "/orders/D7") and b1["orderType"] == "STOP_LOSS" and b1["triggerPrice"] == 100.0
    assert (m2, p2) == ("PUT", "/forever/orders/F3") and b2["legName"] == "STOP_LOSS_LEG" and b2["triggerPrice"] == 1550.0
    with pytest.raises(dhan.OrdersDisabled):
        dhan.DhanKite(HTTP(), allow_orders=False).modify_order(order_id="D7")
