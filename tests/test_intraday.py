"""Day-trade (09:25) and buy-today-sell-tomorrow (15:00) scans on synthetic quotes + daily candles."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from research_private import bot, intraday, llm, recommend
from research_private.kite.store import Recommendation, Session, TradeIdea, init_db

IST = intraday.IST
DAY = dt.date(2026, 12, 4)                                # a Friday
AT_0925 = dt.datetime(2026, 12, 4, 9, 25, tzinfo=IST)
AT_1500 = dt.datetime(2026, 12, 4, 15, 0, tzinfo=IST)


def daily(last_close, n=120, seed=0, trend=0.001):
    rng = np.random.default_rng(seed)
    closes = last_close / np.exp(trend * np.arange(n)[::-1]) * (1 + rng.normal(0, 0.004, n))
    closes[-1] = last_close
    dates = pd.bdate_range(end=DAY - dt.timedelta(days=1), periods=n)
    return pd.DataFrame({"date": dates, "open": closes, "high": closes * 1.01, "low": closes * 0.99,
                         "close": closes, "volume": np.full(n, 1_000_000.0)})


def quote(sym, prev, o, h, l, ltp, vwap, vol, uc=None):
    return {"symbol": sym, "ltp": ltp, "open": o, "high": h, "low": l, "prev_close": prev, "volume": vol,
            "vwap": vwap, "upper_circuit": uc or prev * 1.2, "ts": AT_0925.replace(tzinfo=None)}


@pytest.fixture
def market():
    d = {s: daily(c, seed=i) for i, (s, c) in enumerate([("GAPPER", 100), ("STRONG", 200), ("WEAK", 50),
                                                          ("CIRCUIT", 80), ("FLAT", 300)])}
    early = pd.DataFrame([
        quote("GAPPER", 100, 102, 104, 101.5, 103.9, 103.0, 900_000),     # gap up, holding highs, ~13x volume
        quote("WEAK", 50, 49.5, 50.2, 48.0, 48.3, 49.0, 200_000),
        quote("FLAT", 300, 300, 301, 299, 300.2, 300.0, 50_000)])
    late = pd.DataFrame([
        quote("STRONG", 200, 201, 206.5, 200.5, 206.0, 204.0, 2_500_000),  # +3%, top of range, 2.5x volume
        quote("CIRCUIT", 80, 84, 96, 84, 96.0, 92.0, 4_000_000, uc=96.0),  # locked at upper circuit
        quote("WEAK", 50, 49.5, 50.2, 48.0, 48.3, 49.0, 900_000)])
    return d, early, late


def test_day_trade_setups_and_plan(market):
    d, early, _ = market
    recs = intraday.build(early, d, "intraday", AT_0925, {}, {}, {}, {}, (500000.0, 1.0, 200000.0, set()))
    assert [r["symbol"] for r in recs] == ["GAPPER"]
    g = recs[0]
    assert "gap_and_go" in g["setups"] and "prev_high_break" in g["setups"]
    assert g["stop"] < g["entry"] < g["target"] and g["rr"] == pytest.approx(2.0, abs=0.02)
    assert (g["entry"] - g["stop"]) / g["entry"] <= 0.0151 and g["hold_days"] == 0
    assert g["qty"] > 0 and any("exit by 15:15" in f for f in g["flags"])


def test_btst_setups_penalise_upper_circuit_and_results(market):
    d, _, late = market
    recs = intraday.build(late, d, "btst", AT_1500, {}, {"STRONG": ["results on 05 Dec"]}, {}, {},
                          (500000.0, 1.0, 200000.0, set()))
    by = {r["symbol"]: r for r in recs}
    assert "STRONG" in by and "WEAK" not in by
    assert set(by["STRONG"]["setups"]) >= {"strong_close"} and by["STRONG"]["hold_days"] == 1
    assert any("event risk" in f for f in by["STRONG"]["flags"])
    assert "CIRCUIT" not in by or any("upper circuit" in f for f in by["CIRCUIT"]["flags"])
    clean = intraday.build(late, d, "btst", AT_1500, {}, {}, {}, {}, (0.0, 1.0, 1e9, set()))
    assert {r["symbol"]: r["score"] for r in clean}["STRONG"] > by["STRONG"]["score"]
    s = by["STRONG"]
    assert (s["entry"] - s["stop"]) / s["entry"] <= 0.0401 and s["rr"] == pytest.approx(1.5, abs=0.02)


class Reviewer(llm.Provider):
    def complete_json(self, system, user, max_tokens=2000):
        assert "exit by 15:15 today" in user or "sell tomorrow" in user
        return {"verdict": "take", "conviction": 3, "p_up": 0.58, "thesis": "Strong open with volume.",
                "risks": ["fade after 11am"], "plan_ok": True, "plan_note": ""}


def test_run_saves_each_scan_separately_and_learns(market, monkeypatch):
    init_db()
    d, early, late = market
    llm._OVERRIDE["livereview"] = Reviewer("livereview", "v1")
    monkeypatch.setenv("RECO_PROVIDERS", "livereview")
    monkeypatch.setattr("research_private.daily._admin_sizing", lambda: (500000.0, 1.0, 200000.0, set()))
    monkeypatch.setattr("research_private.daily.headlines_for", lambda syms, days=14: {})
    try:
        out = intraday.run("intraday", now=AT_0925, quotes=early, daily=d)
        assert out["picks"] == ["GAPPER"] and out["at"] == "09:25"
        intraday.run("btst", now=AT_1500, quotes=late, daily=d)
    finally:
        llm._OVERRIDE.pop("livereview", None)
    with Session() as s:
        rows = {r.horizon: r for r in s.query(Recommendation).filter_by(run_on=DAY)}
        assert {"intraday", "btst"} <= set(rows)                       # the 15:00 run kept the 09:25 list
        assert rows["intraday"].llm["livereview:v1"]["verdict"] == "take"
        idea = s.get(TradeIdea, rows["intraday"].idea_id)
        assert idea.horizon == 0 and "intraday:gap_and_go" in idea.arms and "intraday+livereview:v1" in idea.arms
        assert s.get(TradeIdea, rows["btst"].idea_id).horizon == 1
    _, lists = recommend.latest()
    assert [r.symbol for r in lists["intraday"]] == ["GAPPER"]
    # the day trade is scored on the same day's candle; the stop counts first if both were touched
    same_day = pd.DataFrame({"date": [pd.Timestamp(DAY)], "open": [102], "high": [110.0], "low": [103.5], "close": [109.0],
                             "volume": [1e6]})
    with Session() as s:
        idea = s.get(TradeIdea, rows["intraday"].idea_id)
    outcome, ret, when = bot.simulate(idea, same_day)
    assert outcome == "target" and when == DAY and ret > 0


def test_live_scans_refuse_when_market_is_closed():
    saturday = dt.datetime(2026, 12, 5, 9, 25, tzinfo=IST)
    with pytest.raises(intraday.MarketClosed):
        intraday.run("intraday", now=saturday)
    with pytest.raises(intraday.MarketClosed):
        intraday.run("btst", now=dt.datetime(2026, 12, 4, 8, 0, tzinfo=IST))


# ------------------------------------------------------------------ Chartink alerts routed by scan-name prefix
def test_chartink_prefix_routes_alerts_into_live_scans(market, monkeypatch):
    from research_private import chartink
    from research_private.kite import server
    from research_private.kite.store import BrowserCapture
    assert chartink.mode_for("DT Opening range breakout") == "intraday"
    assert chartink.mode_for("btst-strong close") == "btst"
    assert chartink.mode_for("SW Volume breakout") == chartink.mode_for("Short term breakouts") == "swing"
    assert chartink.setup_key("DT Opening range breakout") == "ck_opening_range_breakout"
    init_db()
    with Session() as s:
        s.query(BrowserCapture).filter(BrowserCapture.source.like("screen:CK %")).delete(synchronize_session=False)
        s.commit()
    assert chartink.record({"stocks": "FLAT,GAPPER", "trigger_prices": "300.2,103.9", "scan_name": "DT Opening range breakout"},
                           today=DAY) == 2
    chartink.record({"stocks": "STRONG", "trigger_prices": "206", "scan_name": "BTST Strong close"}, today=DAY)
    chartink.record({"stocks": "WEAK", "scan_name": "SW Near 52-week high"}, today=DAY)
    assert chartink.flagged("intraday", day=DAY) == {"FLAT": ["DT Opening range breakout"], "GAPPER": ["DT Opening range breakout"]}
    assert set(chartink.flagged("btst", day=DAY)) == {"STRONG"}
    # the alert is one more setup: FLAT has none of Kamao's own day-trade setups but now gets judged
    d, early, _ = market
    early = early.copy()
    early.loc[early.symbol == "FLAT", ["ltp", "volume"]] = [300.9, 600_000]       # heavy volume, no own setup
    plain = intraday.build(early, d, "intraday", AT_0925, {}, {}, {}, {}, (500000.0, 1.0, 200000.0, set()))
    with_ck = intraday.build(early, d, "intraday", AT_0925, {}, {}, {}, {}, (500000.0, 1.0, 200000.0, set()),
                             chartink=chartink.flagged("intraday", day=DAY))
    assert "FLAT" not in {r["symbol"] for r in plain}
    by = {r["symbol"]: r for r in with_ck}
    assert "ck_opening_range_breakout" in by["FLAT"]["setups"]
    assert any("Chartink alert: DT Opening range breakout" in x for x in by["FLAT"]["reasons"])
    assert "ck_opening_range_breakout" in by["GAPPER"]["setups"]
    # day-trade alerts don't feed the swing lists; swing and BTST ones do
    monkeypatch.setattr(recommend.dt, "date", type("D", (dt.date,), {"today": staticmethod(lambda: DAY)}))
    lists = recommend.lists_map()
    assert not any(k.startswith("CK DT") for k in lists) and "STRONG" in lists["CK BTST Strong close"]
    # an alert inside its window starts the live scan once; outside the window or a repeat within 5 minutes does not
    started = []
    monkeypatch.setattr(server, "_run_scan", lambda mode="swing": started.append(mode))
    for st in server._SCANS.values():
        st.update(running=False, started=None)
    assert server._chartink_rescan("intraday", AT_0925.replace(minute=40)) == "intraday"
    server._SCANS["intraday"]["running"] = False
    assert server._chartink_rescan("intraday", AT_0925.replace(minute=42)) is None          # within 5 minutes
    assert server._chartink_rescan("btst", AT_0925) is None                                  # outside 14:30-15:20
    assert server._chartink_rescan("swing", AT_1500) is None
    assert server._chartink_rescan("btst", AT_1500) == "btst"
    import time as _t
    _t.sleep(0.05)
    assert started == ["intraday", "btst"]
    for st in server._SCANS.values():
        st.update(running=False, started=None)
    with Session() as s:                                     # other tests read "the latest capture day"
        s.query(BrowserCapture).filter(BrowserCapture.source.like("screen:CK %")).delete(synchronize_session=False)
        s.commit()


def test_no_prices_from_zerodha_gives_a_clear_reason_not_a_crash():
    """Every quote call failing (e.g. a Kite Connect app on the free Personal plan) used to end in
    "AttributeError: 'DataFrame' object has no attribute 'symbol'"."""
    class NoData:
        def quote(self, keys):
            raise PermissionError("Insufficient permission for that call.")
    with pytest.raises(intraday.NoQuotes, match="Insufficient permission.*paid Kite Connect plan"):
        intraday.live_quotes(NoData(), ["INFY", "TCS"])
    empty = intraday.live_quotes(NoData(), [])
    assert list(empty.columns) == intraday.QUOTE_COLS and empty.empty


def test_universe_build_reports_zerodhas_reason_and_keeps_the_old_list(monkeypatch, tmp_path):
    """The day-trade scan said "No stock universe yet" when the universe build had silently got no prices."""
    from research_private import scanner
    monkeypatch.setattr(scanner, "UNIVERSE_FILE", tmp_path / "u.json")
    (tmp_path / "u.json").write_text('{"date": "2026-12-03", "symbols": ["OLD"]}')
    monkeypatch.setattr(scanner, "sync_instruments", lambda *a, **k: 0, raising=False)
    import research_private.kite.sync as ksync
    monkeypatch.setattr(ksync, "sync_instruments", lambda *a, **k: 0)
    from research_private.kite.store import Instrument, Session, init_db
    init_db()
    with Session() as s:
        if not s.get(Instrument, 990001):
            s.add(Instrument(instrument_token=990001, exchange="NSE", tradingsymbol="UNIVTEST", segment="NSE",
                             instrument_type="EQ", updated_on=dt.date.today()))
            s.commit()

    class NoData:
        def quote(self, keys):
            raise PermissionError("Insufficient permission for that call.")
    with pytest.raises(scanner.NoQuotes, match="Insufficient permission.*paid Kite Connect plan"):
        scanner.build_universe(NoData())
    assert scanner.saved_universe() == ["OLD"]
    with Session() as s:
        s.query(Instrument).filter_by(instrument_token=990001).delete()
        s.commit()
