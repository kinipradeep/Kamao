"""Rolling day-trade scan (every 10 minutes until 14:30): time slots, merging into today's lists, scoring after the
pick time, the Autopilot's fresh-pick rule and per-slot lab gate."""
import datetime as dt
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from research_private import autopilot as ap, bot, intraday, lab, llm, recommend
from research_private.kite.store import AutoPosition, LabResult, Recommendation, Session, init_db
from tests.test_autopilot import FakeKite, world  # noqa: F401  (world is a fixture)
from tests.test_autopilot import DAY as APDAY, at as ap_at
from tests.test_intraday import DAY, IST, daily, quote

SIZING = (500000.0, 1.0, 200000.0, set())


def t(h, m):
    return dt.datetime.combine(DAY, dt.time(h, m), IST)


def test_slots_and_later_day_setups_learn_per_slot():
    assert [intraday.slot_of(dt.time(*x)) for x in ((9, 25), (10, 59), (11, 0), (12, 59), (13, 0), (14, 25))] == \
        ["open", "open", "midday", "midday", "afternoon", "afternoon"]
    d = {"TRENDY": daily(500)}
    q = pd.DataFrame([quote("TRENDY", 500, 501, 508.0, 499, 507.9, 504.0, 1_200_000)])   # new high of the day at noon
    recs = intraday.build(q, d, "intraday", t(12, 10), {}, {}, {}, {}, SIZING)
    r = recs[0]
    assert "hod_break@midday" in r["setups"] and all("@midday" in k for k in r["setups"])
    assert r["facts"]["slot"] == "midday" and r["facts"]["at"] == "12:10"
    assert any("picked at 12:10 (midday slot)" in x for x in r["reasons"])
    morning = intraday.build(q, d, "intraday", t(9, 25), {}, {}, {}, {}, SIZING)
    assert all("@" not in k for r in morning for k in r["setups"]) and all("hod_break" not in r["setups"] for r in morning)


class Counter(llm.Provider):
    calls: list = []

    def complete_json(self, system, user, max_tokens=2000):
        Counter.calls.append(user.split(" candidate: ")[1].split(" ")[0])
        return {"verdict": "watch", "conviction": 2, "p_up": 0.5, "thesis": "", "risks": [], "plan_ok": True}


def test_rolling_runs_add_new_picks_and_only_review_those(monkeypatch):
    init_db()
    with Session() as s:
        s.query(Recommendation).filter_by(run_on=DAY).delete()
        s.commit()
    llm._OVERRIDE["counter"] = Counter("counter", "v1")
    monkeypatch.setenv("RECO_PROVIDERS", "counter")
    monkeypatch.setattr("research_private.daily._admin_sizing", lambda: SIZING)
    monkeypatch.setattr("research_private.daily.headlines_for", lambda syms, days=14: {})
    d = {"GAPPER": daily(100), "TRENDY": daily(500, seed=3)}
    early = pd.DataFrame([quote("GAPPER", 100, 102, 104, 101.5, 103.9, 103.0, 900_000)])
    noon = pd.DataFrame([quote("GAPPER", 100, 102, 106, 101.5, 105.9, 104.0, 3_000_000),
                         quote("TRENDY", 500, 501, 508.0, 499, 507.9, 504.0, 1_200_000)])
    Counter.calls = []
    try:
        intraday.run("intraday", now=t(9, 25), quotes=early, daily=d, weak_market=False)
        out = intraday.run("intraday", now=t(12, 10), quotes=noon, daily=d, weak_market=False, rolling=True)
        with pytest.raises(intraday.MarketClosed):
            intraday.run("intraday", now=t(14, 40), quotes=noon, daily=d, weak_market=False, rolling=True)
    finally:
        llm._OVERRIDE.pop("counter", None)
    assert out["slot"] == "midday" and out["picks"] == ["TRENDY"]
    assert Counter.calls == ["GAPPER", "TRENDY"]                         # GAPPER reviewed once, at 09:25 only
    with Session() as s:
        rows = {r.symbol: r for r in s.query(Recommendation).filter_by(run_on=DAY, horizon="intraday")}
    assert set(rows) == {"GAPPER", "TRENDY"} and rows["TRENDY"].rank == rows["GAPPER"].rank + 1
    assert rows["GAPPER"].facts["at"] == "09:25" and rows["TRENDY"].facts["slot"] == "midday"
    from research_private.kite.store import TradeIdea
    with Session() as s:
        assert s.get(TradeIdea, rows["TRENDY"].idea_id).made_at == "12:10"


def bars(day, rows):
    return pd.DataFrame([{"date": pd.Timestamp(dt.datetime.combine(day, dt.time(h, m))), "open": o, "high": hi,
                          "low": lo, "close": c, "volume": 1000} for h, m, o, hi, lo, c in rows])


def test_late_picks_are_scored_only_on_what_came_after_them():
    idea = SimpleNamespace(made_on=DAY, made_at="12:10", horizon=0, entry=100.0, stop=99.0, target=102.0)
    later = [(h, m, 100, 100.5, 99.5, 100.2) for h, m in ((12, 15), (12, 30), (13, 0))] + [(13, 15, 100.5, 102.3, 100.4, 102.1)] \
        + [(15, 15, 101, 101, 101, 101)]
    b = bars(DAY, [(9, 15, 98, 101, 97.0, 100)] + later)               # 09:15 low 97 is before the pick: ignored
    day_candle = pd.DataFrame({"date": [pd.Timestamp(DAY)], "open": [98], "high": [102.3], "low": [97.0],
                               "close": [101], "volume": [1e6]})
    assert bot.simulate(idea, day_candle, b)[0] == "target"
    assert bot.simulate(idea, day_candle)[0] == "stop"                   # without bars: the conservative daily read
    unfinished = bars(DAY, [(12, 15, 100, 100.5, 99.5, 100.2)])
    assert bot.simulate_bars(idea, unfinished) is None                   # day not complete yet: wait


def late_reco(sym, at, slot, entry=100.0, stop=98.5, target=103.0):
    with Session() as s:
        s.add(Recommendation(run_on=APDAY, horizon="intraday", rank=5, symbol=sym, score=70.0, close=entry, entry=entry,
                             stop=stop, target=target, rr=2.0, hold_days=0, qty=1, setups=[f"hod_break@{slot}"],
                             reasons=[], flags=[], facts={"slot": slot, "at": at}, p_up=0.65,
                             llm={"x": {"verdict": "take", "conviction": 4}}))
        s.commit()


def test_autopilot_takes_late_picks_while_fresh_and_needs_the_slots_lab_for_real_money(world):
    late_reco("APNOON", "12:10", "midday")
    assert not [e for e in ap.cycle(now=ap_at(12, 50), quotes={"APNOON": 100.0})["entries"] if e["symbol"] == "APNOON"]
    ap.update(live_on=True)
    with Session() as s:
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True, metrics={"judge": "luck-1"}))   # the open slot only
        s.commit()
    k = FakeKite()
    k.ltps = {"APNOON": 100.0}
    r = ap.cycle(now=ap_at(12, 20), kite=k, quotes={"APNOON": 100.0})
    modes = {e["mode"] for e in r["entries"] if e["symbol"] == "APNOON"}
    assert modes == {"paper"} and not k.orders                             # midday slot hasn't passed the lab
    with Session() as s:
        s.add(LabResult(strategy=lab.late_name("midday"), style="intraday", passed=True, metrics={"judge": "luck-1"}))
        s.query(AutoPosition).delete()
        s.commit()
    r = ap.cycle(now=ap_at(12, 21), kite=k, quotes={"APNOON": 100.0})
    assert {"paper", "live"} <= {e["mode"] for e in r["entries"] if e["symbol"] == "APNOON"} and k.orders
    c = ap.Candidate("intraday", "x", "X", 100, 99, 102, 0, 60, slot="open", at="09:25")
    assert ap.fresh(c, ap_at(10, 29)) and not ap.fresh(c, ap_at(10, 31))
    c = ap.Candidate("intraday", "x", "X", 100, 99, 102, 0, 60, slot="open", at="10:40")
    assert ap.fresh(c, ap_at(11, 5)) and not ap.fresh(c, ap_at(11, 15)) and not ap.fresh(c, ap_at(10, 35))


def test_lab_tests_each_later_slot_on_its_own():
    rows = []
    for k, day in enumerate(pd.bdate_range("2026-01-01", periods=120)):
        px = 1000.0
        for i in range(25):
            ts = dt.datetime.combine(day.date(), dt.time(9, 15)) + dt.timedelta(minutes=15 * i)
            if ts.time() < dt.time(12, 0):
                o, h, lo, c, v = px, px + 1, px - 1, px, 1000          # quiet morning, up ~1% on the day
            elif ts.time() == dt.time(12, 0):
                o, h, lo, c, v = px, px + 4, px, px + 4, 5000          # new high of the day on volume
                px += 4
            else:
                step = 2.0 if k % 3 else -2.0                          # two days in three keep going
                o, h, lo, c, v = px, px + max(step, 0) + 0.5, px + min(step, 0) - 0.5, px + step, 1000
                px += step
            rows.append({"date": ts, "open": o, "high": h, "low": lo, "close": c, "volume": v})
        rows.append({"date": dt.datetime.combine(day.date(), dt.time(15, 30)), "open": px, "high": px, "low": px,
                     "close": px, "volume": 10})
    df = pd.DataFrame(rows)
    # each day's last bar closes ~1.5% below the next day's prices, so "up >= 1% on the day" holds
    df["close"] = np.where(df.date.dt.time == dt.time(15, 30), 985.0, df.close)
    ok, m = lab.run_late({"TRENDY": df}, "midday")
    assert m["out_of_sample"]["trades"] >= 30 and m["in_sample"]["avg_net_pct"] > 0 and ok
    _, aft = lab.run_late({"TRENDY": df}, "afternoon")
    assert aft.get("note") or aft["out_of_sample"]["trades"] < m["out_of_sample"]["trades"]
    assert lab.STYLE[lab.late_name("afternoon", True)] == ap.SHORT
