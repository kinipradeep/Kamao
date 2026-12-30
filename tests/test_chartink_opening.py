"""Chartink opening scans (owner decision, Dec 2026): alerts analysed from 09:15, 'topN' / 'byHHMM' in the scan
name, queued rescans in the opening minutes, early Autopilot entries (paper until the 3-minute lab test passes)."""
import datetime as dt

import numpy as np
import pandas as pd

from research_private import autopilot as ap, chartink, intraday, lab
from research_private.kite.store import AutoPosition, BrowserCapture, LabResult, Recommendation, Session, init_db
from tests.test_autopilot import DAY as APDAY, FakeKite, at, world  # noqa: F401  (world is a fixture)
from tests.test_intraday import DAY, IST, daily, quote

SIZING = (500000.0, 1.0, 200000.0, set())
SCAN = "DT 3m inside GP top2 by0920"


def t(h, m):
    return dt.datetime.combine(DAY, dt.time(h, m), IST)


def test_scan_name_options():
    assert chartink.mode_for(SCAN) == "intraday"
    assert chartink.top_n(SCAN) == 2 and chartink.top_n("DT Opening range breakout") == 0
    assert chartink.cutoff(SCAN) == dt.time(9, 20) and chartink.cutoff("DT x by 9:20") == dt.time(9, 20)
    assert chartink.cutoff("DT Nearby stocks") is None and chartink.top_n("DT Desktop scan") == 0
    assert chartink.setup_key(SCAN) == chartink.setup_key("DT 3m inside GP") == "ck_3m_inside_gp"


def test_alerts_after_the_cutoff_are_ignored(monkeypatch):
    init_db()
    with Session() as s:
        s.query(BrowserCapture).filter(BrowserCapture.source.like("screen:CK %")).delete(synchronize_session=False)
        s.commit()
    assert chartink.record({"stocks": "AAA,BBB", "scan_name": SCAN}, today=DAY, now=t(9, 18)) == 2
    assert chartink.record({"stocks": "CCC", "scan_name": SCAN}, today=DAY, now=t(9, 23)) == 0
    assert set(chartink.flagged("intraday", day=DAY)) == {"AAA", "BBB"}
    assert chartink.today_hits(DAY)[0]["rx"] == "09:18"
    with Session() as s:
        s.query(BrowserCapture).filter(BrowserCapture.source.like("screen:CK %")).delete(synchronize_session=False)
        s.commit()


def test_top_n_keeps_only_the_scans_best_stocks_by_kamaos_score():
    syms = ["ONE", "TWO", "THREE", "FOUR"]
    d = {s: daily(100 * (i + 1), seed=i) for i, s in enumerate(syms)}
    rows = []
    for i, s in enumerate(syms):                            # heavy volume, no setup of Kamao's own
        p = 100 * (i + 1)
        rows.append(quote(s, p, p, p * 1.004, p * 0.998, p * 1.003, p * 1.001, 300_000 * (i + 2)))
    q = pd.DataFrame(rows)
    plain = intraday.build(q, d, "intraday", t(9, 20), {}, {}, {}, {}, SIZING,
                           chartink={s: ["DT 3m inside GP"] for s in syms})
    capped = intraday.build(q, d, "intraday", t(9, 20), {}, {}, {}, {}, SIZING,
                            chartink={s: [SCAN] for s in syms})
    assert len(plain) > 2
    best = [r["symbol"] for r in sorted(plain, key=lambda r: (-r["score"], r["symbol"]))[:2]]
    assert sorted(r["symbol"] for r in capped) == sorted(best)
    # a stock outside the top N keeps any setup of its own; it only loses the scan
    trimmed = intraday._trim({"A": [SCAN, "DT other"], "B": [SCAN], "C": [SCAN]}, {"A": 50, "B": 60, "C": 70})
    assert trimmed == {"A": ["DT other"], "B": [SCAN], "C": [SCAN]}


def test_opening_alerts_rescan_from_0915_and_queue_instead_of_dropping(monkeypatch):
    from research_private.kite import server
    started = []
    monkeypatch.setattr(server, "_run_scan", lambda mode="swing": started.append(mode))
    st = server._SCANS["intraday"]
    st.update(running=False, started=None, queued=False)
    try:
        assert server._chartink_rescan("intraday", t(9, 10)) is None              # before the open
        assert server._chartink_rescan("intraday", t(9, 16)) == "intraday"
        st["running"] = True                                                       # still scanning
        assert server._chartink_rescan("intraday", t(9, 18)) == "queued:intraday" and st["queued"]
        assert server._chartink_rescan("ishort", t(9, 18)) == "queued:intraday"    # one queued scan is enough
        st["running"] = False
        server._queued_scan("intraday")                                            # what the finished scan does
        import time as _t
        _t.sleep(0.05)
        assert started == ["intraday", "intraday"] and not st["queued"]
        st.update(running=False, started=_t.time())
        assert server._chartink_rescan("intraday", t(9, 40)) is None               # after the opening: 5-min gap
    finally:
        st.update(running=False, started=None, queued=False)


def ck_reco(sym, setups, at_, entry=100.0, stop=98.5, target=103.0):
    with Session() as s:
        s.add(Recommendation(run_on=APDAY, horizon="intraday", rank=1, symbol=sym, score=70.0, close=entry, entry=entry,
                             stop=stop, target=target, rr=2.0, hold_days=0, qty=1, setups=setups, reasons=[], flags=[],
                             facts={"slot": "open", "at": at_}, p_up=0.65, llm={"x": {"verdict": "take", "conviction": 4}}))
        s.commit()


def test_autopilot_enters_chartink_opening_picks_early_paper_until_the_lab_passes(world):
    ck_reco("APCK", ["ck_3m_inside_gp"], "09:18")
    ck_reco("APOWN", ["gap_and_go"], "09:18")
    ap.update(live_on=True)
    with Session() as s:
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True, metrics={"judge": "luck-1"}))   # 09:25 entries only
        s.commit()
    k = FakeKite()
    k.ltps = {"APCK": 100.0, "APOWN": 100.0}
    r = ap.cycle(now=at(9, 15), kite=k, quotes=dict(k.ltps))
    assert not r["entries"]                                                    # 09:16 at the earliest
    r = ap.cycle(now=at(9, 20), kite=k, quotes=dict(k.ltps))
    got = {(e["symbol"], e["mode"]) for e in r["entries"]}
    assert got == {("APCK", "paper")} and not k.orders                         # only Chartink picks; no real money yet
    with Session() as s:
        s.add(LabResult(strategy=lab.OPEN_INSIDE, style="intraday", passed=True, metrics={"judge": "luck-1"}))
        s.query(AutoPosition).delete()
        s.commit()
    r = ap.cycle(now=at(9, 21), kite=k, quotes=dict(k.ltps))
    assert ("APCK", "live") in {(e["symbol"], e["mode"]) for e in r["entries"]} and k.orders
    assert k.orders[0]["product"] == "MIS"
    with Session() as s:
        s.query(AutoPosition).delete()
        s.commit()
    r = ap.cycle(now=at(9, 26), kite=k, quotes=dict(k.ltps))                   # from 09:25 every pick as before
    assert "APOWN" in {e["symbol"] for e in r["entries"]}
    with Session() as s:                                                       # other tests read "today's lists"
        s.query(Recommendation).filter(Recommendation.symbol.in_(("APCK", "APOWN"))).delete(synchronize_session=False)
        s.commit()


def test_lab_opening_inside_bar_on_3_minute_candles():
    rows = []
    for k, day in enumerate(pd.bdate_range("2026-01-01", periods=120)):
        px = 1000.0
        for i in range(125):
            ts = dt.datetime.combine(day.date(), dt.time(9, 15)) + dt.timedelta(minutes=3 * i)
            if i == 0:
                o, h, lo, c = px, px + 5, px - 5, px                  # mother bar
            elif i == 1:
                o, h, lo, c = px, px + 2, px - 2, px                  # inside bar
            elif i == 2:
                o, h, lo, c = px, px + 7, px, px + 6                  # breaks out above the mother bar
                px += 6
            else:
                step = 0.5 if k % 3 else -0.5                         # two days in three keep going
                o, h, lo, c = px, px + max(step, 0) + 0.2, px + min(step, 0) - 0.2, px + step
                px += step
            rows.append({"date": ts, "open": o, "high": h, "low": lo, "close": c, "volume": 1000})
    ok, m = lab.run_open_inside({"INSIDE": pd.DataFrame(rows)})
    assert m["out_of_sample"]["trades"] >= 30 and ok
    _, sh = lab.run_open_inside({"INSIDE": pd.DataFrame(rows)}, side="SELL")
    assert sh.get("note")                                                     # never broke below
    assert lab.STYLE[lab.OPEN_INSIDE_SHORT] == ap.SHORT
