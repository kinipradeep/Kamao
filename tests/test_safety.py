"""The shared safety check: no list, idea or Autopilot entry may suggest a stock that is crashing or can't be sold."""
from __future__ import annotations
import datetime as dt
import types
import numpy as np
import pandas as pd
import pytest
from research_private import autopilot as ap, bot, intraday, lab, recommend, safety, scanner

N, IST = 300, dt.timezone(dt.timedelta(hours=5, minutes=30))
GOOD_Q = {"last_price": 100.0, "lower_circuit_limit": 90.0, "upper_circuit_limit": 110.0}


def candles(tail=(), daily=0.004, volume=2_000_000.0, lock=True):
    """A stock that climbs `daily` a day, then moves by `tail`; circuit-size moves close at the day's extreme."""
    r = np.array([daily + 0.004 * np.sin(i) for i in range(N - len(tail))] + list(tail))
    c = 100 * np.cumprod(1 + r)
    o = np.r_[c[0], c[:-1]]
    hi, lo = np.maximum(o, c) * 1.004, np.minimum(o, c) * 0.996
    for k in range(1, len(tail) + 1):
        if lock and tail[-k] <= -0.05:
            o[-k] = hi[-k] = lo[-k] = c[-k]
        if lock and tail[-k] >= 0.05:
            hi[-k] = c[-k]
    return pd.DataFrame({"date": pd.bdate_range(end="2026-12-29", periods=N), "open": o, "high": hi, "low": lo, "close": c,
                         "volume": np.full(N, volume)})


@pytest.mark.parametrize("name,px,word", [
    ("three lower circuits", candles((-0.10,) * 3), "lower circuit"),
    ("5% band lock", candles((-0.05,)), "lower circuit"),
    ("slow slide", candles((-0.04,) * 6), "in a week"),
    ("bounce after a crash", candles((-0.10,) * 3 + (0.002,) * 12), "3-month high"),
    ("operator-style run", candles((0.05, 0.05, 0.05), daily=0.0005), "upper-circuit"),
    ("over-stretched", candles((0.03,) * 20, daily=0.001), "50-day"),
    ("thin", candles(volume=20_000.0), "crore"),
])
def test_unsafe_stocks_are_named(name, px, word):
    assert any(word in p for p in safety.problems(px)), name


def test_ordinary_stock_and_ordinary_dip_pass():
    assert safety.problems(candles()) == [] and safety.problems(candles((-0.02, -0.015))) == []
    assert safety.problems(candles(), GOOD_Q) == []
    assert safety.problems(None) and safety.problems(pd.DataFrame())


def test_live_quote_checks():
    q = safety.quote_problems
    assert q({**GOOD_Q, "last_price": 91.0}) and q({**GOOD_Q, "last_price": 110.0})
    assert "5%" in q({"last_price": 100.0, "lower_circuit_limit": 95.0, "upper_circuit_limit": 105.0})[0]
    assert q({"last_price": 100.0}) == [] and q({"ltp": 100.0, "upper_circuit": float("nan"), "lower_circuit": None}) == []


def test_check_uses_only_the_past():
    px = candles((0.004,) * 20 + (-0.10,) * 3)
    before = safety.unsafe(px.iloc[:-3])
    assert (safety.unsafe(px).iloc[:-3] == before).all() and not before.iloc[-1]


def _market():
    prices = {"CRASH": candles((-0.10,) * 3, daily=0.006), "GOOD": candles((-0.004, 0.002, 0.012), daily=0.0025)}
    rng = np.random.default_rng(3)
    for i in range(10):
        r = rng.normal(0, 0.011, N)
        c = 100 * np.cumprod(1 + r)
        prices[f"N{i}"] = pd.DataFrame({"date": prices["GOOD"].date, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
                                        "volume": np.full(N, 2e6)})
    return prices, prices["N0"].assign(close=np.linspace(100, 108, N))


def test_crashed_leader_was_recommended_before_and_is_left_out_now(monkeypatch):
    prices, bench = _market()
    x = scanner.indicators(prices["CRASH"], bench)
    assert x["close"] > x["sma200"] and x["rsi2"] < 10 and x["rs_6m"] > 0                 # what the old setup looked for
    oversold = scanner.SETUP_BY_KEY["oversold_in_uptrend"]
    assert not oversold.test(x)
    monkeypatch.setattr(recommend, "fundamentals_gate", lambda syms, today: {s: ("pass", "") for s in syms})
    out = recommend.run(use_llm=False, use_forecast=False, prices=prices, bench=bench, today=dt.date(2026, 12, 29))
    assert "CRASH" not in out["short"] + out["long"] and "lower circuit" in out["blocked"]["CRASH"][0]
    assert "GOOD" in out["short"] + out["long"]


def _row(prices, bench, sym="GOOD"):
    t = scanner.scan(prices, bench)
    return t[t.symbol == sym]


def test_long_list_needs_fundamentals_and_severe_weakness_blocks_both():
    prices, bench = _market()
    row = _row(prices, bench)
    b = lambda gate, failed=None: recommend.build(row, None, {}, {}, {}, {}, 0.0, 1.0, 1e9, set(), gate=gate, failed=failed)
    assert b({"GOOD": ("pass", "")})["long"]
    nodata = b({"GOOD": ("no data", "missing: ROE")})
    assert not nodata["long"] and all(any("fundamentals no data" in f for f in r["flags"]) for r in nodata["short"])
    assert not b({})["long"]
    assert b({"GOOD": ("severe", "debt/equity 3.0")}) == {"short": [], "long": []}


def test_failed_backtest_costs_points_and_is_labelled():
    prices, bench = _market()
    row = _row(prices, bench).copy()
    row.at[row.index[0], "short_setups"] = ["breakout_volume", "squeeze", "momentum_52wh"]
    row.at[row.index[0], "setup_notes"] = ["20-day breakout on volume: x"]
    ok = recommend.build(row, None, {}, {}, {}, {}, 0.0, 1.0, 1e9, set())["short"][0]
    bad = recommend.build(row, None, {}, {}, {}, {}, 0.0, 1.0, 1e9, set(), failed={"breakout_volume"})["short"]
    assert not bad or (bad[0]["score"] == pytest.approx(ok["score"] - 15) and any("lost money" in f for f in bad[0]["flags"]))


def test_fundamentals_gate_finds_severe_weakness(monkeypatch):
    from research_private import kindex
    fund = {"A": {"roe": 20.0, "roce": 20.0, "debt_to_equity": 0.2, "cfo_to_profit": 1.0, "pledged_pct": 0.0, "profit_years": 2,
                  "loss_years": 0}, "B": {"debt_to_equity": 3.0}, "C": {"pledged_pct": 60.0}}
    monkeypatch.setattr(kindex, "load_fundamentals", lambda syms, today=None: fund)
    monkeypatch.setattr(kindex, "company_facts", lambda syms: pd.DataFrame(index=syms))
    g = recommend.fundamentals_gate(["A", "B", "C", "D"], dt.date(2026, 12, 29))
    assert [g[k][0] for k in "ABCD"] == ["pass", "severe", "severe", "no data"]


def test_live_lists_leave_out_unsafe_and_locked_stocks():
    now = dt.datetime(2026, 12, 30, 9, 25, tzinfo=IST)
    d = {"OK": candles(daily=0.001), "CRASH": candles((-0.10,) * 2 + (0.004,), daily=0.003), "BAND": candles(daily=0.001)}
    def q(sym, lo=0.9, hi=1.1):
        p = float(d[sym].close.iat[-1])
        return {"symbol": sym, "ltp": p * 1.035, "open": p * 1.02, "high": p * 1.036, "low": p * 1.015, "prev_close": p, "volume": 900_000,
                "vwap": p * 1.025, "upper_circuit": p * hi, "lower_circuit": p * lo, "ts": None}
    quotes = pd.DataFrame([q("OK"), q("CRASH"), q("BAND", 0.95, 1.05)])
    recs = intraday.build(quotes, d, "intraday", now, {}, {}, {}, {}, (0.0, 1.0, 1e9, set()), chartink={"CRASH": ["DT x"]})
    assert [r["symbol"] for r in recs] == ["OK"]                                 # even a Chartink alert can't force one in


def test_trade_ideas_and_monthly_momentum_skip_a_crash():
    frames = {s: lab.frame(p) for s, p in _market()[0].items()}
    assert frames["CRASH"].iloc[-1].ret_6m_skip1 > frames["GOOD"].iloc[-1].ret_6m_skip1      # still the strongest on paper
    assert "GOOD" in ap.momentum_candidates(frames) and "CRASH" not in ap.momentum_candidates(frames)


def _idea(**kw):
    return types.SimpleNamespace(**{**dict(entry=100.0, stop=95.0, target=110.0, horizon=3, made_on=dt.date(2026, 12, 1), made_at=None), **kw})


def _bars(rows):
    return pd.DataFrame([dict(date=pd.Timestamp("2026-12-02") + pd.Timedelta(days=i), open=o, high=h, low=l, close=c, volume=1e6)
                         for i, (o, h, l, c) in enumerate(rows)])


def test_results_count_the_real_exit_not_the_stop_price():
    locked = _bars([(90, 90, 90, 90), (81, 81, 81, 81), (73, 73, 73, 73), (66, 70, 65, 69)])
    how, ret, day = bot.simulate(_idea(), locked)
    assert how == "stop" and ret == pytest.approx(-0.34) and day == dt.date(2026, 12, 5)     # was scored as -5%
    assert bot.simulate(_idea(), locked.head(3)) is None                                     # still stuck: not closed yet
    assert bot.simulate(_idea(), _bars([(92, 96, 91, 95)]))[1] == pytest.approx(-0.08)       # gap below the stop
    assert bot.simulate(_idea(), _bars([(99, 100, 94, 96)]))[1] == pytest.approx(-0.05)      # an ordinary stop


def test_backtest_cannot_sell_a_locked_stock():
    px = candles((0.004,) * 5 + (-0.10,) * 3 + (-0.03, 0.01, 0.01))
    d = lab.frame(px)
    sig = pd.Series(False, index=d.index)
    sig.iloc[N - 10] = True
    t = lab.simulate(d, sig, entry="next_open", stop_fn=lambda d, s, e: e * 0.95, target_r=2.0, hold=5)
    assert len(t) == 1 and t[0]["exit"] < t[0]["entry"] * 0.80 and t[0]["reason"] == "stop"


def test_old_lab_pass_does_not_unlock_real_money():
    from research_private.kite.store import LabResult, Session, init_db
    init_db()
    with Session() as s:
        s.query(LabResult).filter(LabResult.strategy == "momentum_6m").delete()
        s.add(LabResult(strategy="momentum_6m", style="momentum", passed=True, metrics={}))
        s.commit()
        assert "momentum_6m" not in lab.passed_strategies()
        s.add(LabResult(strategy="momentum_6m", style="momentum", passed=True, metrics={"rules": safety.RULES, "judge": "luck-1"}))
        s.commit()
        assert "momentum_6m" in lab.passed_strategies()
        s.query(LabResult).filter(LabResult.strategy == "momentum_6m").delete()
        s.commit()
