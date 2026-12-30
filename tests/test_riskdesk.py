"""Portfolio risk desk, crowding / trap score, and the luck test on backtests."""
import datetime as dt
import numpy as np
import pandas as pd
import pytest
from research_private import crowding, kindex, lab, luck, riskdesk

DAYS = pd.bdate_range(end="2026-12-11", periods=600)
CR = 1e7


def world(vol=0.012, n=12, twins=0, seed=3):
    """n unrelated stocks; the first `twins` of them move almost as one."""
    g = np.random.default_rng(seed)
    shared = g.normal(0, vol, len(DAYS))
    r = {f"A{i:02d}": shared + g.normal(0, vol / 6, len(DAYS)) if i < twins else g.normal(0, vol, len(DAYS)) for i in range(n)}
    C = 100 * np.exp(pd.DataFrame(r, index=DAYS).cumsum())
    return C, pd.DataFrame(1e6, index=DAYS, columns=C.columns)


LIM = {"bad_day": 0.03, "group": 0.25, "lock": 0.08}


def test_calm_diversified_book_is_left_alone():
    C, V = world()
    w = pd.Series(0.06, index=C.columns)
    out, notes = riskdesk.limit(w, riskdesk.build(C, V), LIM, 200000)
    assert not notes and out.equals(w)


def test_stocks_that_move_together_share_one_limit():
    C, V = world(twins=6)
    m = riskdesk.build(C, V)
    w = pd.Series(0.06, index=C.columns)
    out, notes = riskdesk.limit(w, m, LIM, 200000)
    twins = [f"A{i:02d}" for i in range(6)]
    assert out[twins].sum() == pytest.approx(0.25, abs=1e-6) and (out[6:] == 0.06).all() and "move together" in notes[0]
    assert set(riskdesk.groups(w, m)[0][0]) == set(twins)
    short = w.copy()
    short["A01"] = -0.06                                         # hedges its twins: not the same bet
    assert "A01" not in riskdesk.groups(short, m)[0][0]


def test_volatile_market_shrinks_the_whole_book_but_never_what_is_held():
    C, V = world(vol=0.09)
    m, w = riskdesk.build(C, V), pd.Series(0.06, index=C.columns)
    out, notes = riskdesk.limit(w, m, LIM, 200000)
    assert out.sum() < w.sum() and riskdesk.bad_day(out, m) <= 0.03 + 1e-6 and "bad day" in notes[-1]
    held = w.iloc[:11]                                           # already over the limit: no buy, nothing sold
    out, notes = riskdesk.limit(w, m, LIM, 200000, held)
    assert (out.iloc[:11] == 0.06).all() and out.iloc[11] == pytest.approx(0, abs=1e-6)


@pytest.mark.parametrize("seed", range(12))
def test_limits_hold_and_nothing_is_ever_enlarged(seed):
    g = np.random.default_rng(seed)
    C, V = world(vol=g.uniform(0.008, 0.05), twins=int(g.integers(0, 8)), seed=seed)
    V = V * g.uniform(0.0005, 1, 12)
    m = riskdesk.build(C, V)
    w = pd.Series(g.uniform(0.01, 0.15, 12), index=C.columns)
    base = (w * g.choice([0, 0, 1, 0.5], 12))
    for b in (None, base):
        out, _ = riskdesk.limit(w, m, LIM, 5e6, b)
        lo = b if b is not None else 0 * w
        assert (out <= w + 1e-9).all() and (out >= lo - 1e-9).all()
        if b is None:
            assert riskdesk.bad_day(out, m) <= 0.0301 and riskdesk.lock_loss(out) <= 0.0801
            assert all(x <= 0.2501 for _, x in riskdesk.groups(out, m)) and (riskdesk.exit_days(out, m, 5e6) <= 1.001).all()


def test_short_history_is_unknown_not_safe_and_splits_are_not_losses():
    C, V = world()
    C.loc[C.index[:-60], "A00"] = np.nan
    C.loc[C.index[-100]:, "A01"] /= 2                            # 1:1 bonus
    m = riskdesk.build(C, V)
    assert m.unknown == {"A00"} and m.vol["A00"] == riskdesk.UNKNOWN_VOL and m.vol["A01"] < 0.02
    out, notes = riskdesk.limit(pd.Series(0.05, index=C.columns), m, LIM, 200000)
    assert out["A00"] == 0 and "not enough price history" in notes[0]


def test_model_uses_no_later_prices_and_reacts_to_a_shock():
    C, V = world()
    at = riskdesk.build(C.iloc[:500], V.iloc[:500])
    C2 = C.copy()
    C2.iloc[500:] *= 3
    assert riskdesk.build(C2.iloc[:500], V.iloc[:500]).vol.equals(at.vol)
    C3 = C.iloc[:500].copy()
    C3.iloc[-3:] *= np.array([[0.93], [0.87], [0.81]])
    assert (riskdesk.build(C3, V.iloc[:500]).vol > 1.4 * at.vol).all()


def test_forecast_check_counts_breaches():
    C, V = world()
    w = pd.Series(1 / 12, index=C.columns)
    x = riskdesk.breaches(w, C)
    assert x["days"] == 250 and x["ok"] and x["expected"] == 6.2
    C.iloc[-245::16] *= 0.95                                     # a shock every three weeks
    assert not riskdesk.breaches(w, C)["ok"]


def test_autopilot_entry_is_cut_or_refused(monkeypatch):
    C, V = world(twins=6, vol=0.03)
    monkeypatch.setattr(kindex, "load_prices", lambda s: (C.reindex(columns=s).dropna(axis=1, how="all"), V))
    riskdesk._CACHE.clear()
    held = [("A00", 15000.0), ("A01", 15000.0)]
    n, why = riskdesk.pot_qty(held, "A02", "BUY", 100, 100.0, 50000, 9.0, True)
    assert n == 0 and "move together" in why
    n, why = riskdesk.pot_qty(held, "A09", "BUY", 100, 100.0, 50000, 9.0, True)
    assert n == 100
    assert riskdesk.pot_qty([], "NEWCO", "BUY", 10, 100.0, 50000, 3.0, True)[0] == 0        # real money: not measured, no
    assert riskdesk.pot_qty([], "NEWCO", "BUY", 10, 100.0, 50000, 3.0, False)[0] == 10      # paper keeps learning
    monkeypatch.setattr(kindex, "load_prices", lambda s: 1 / 0)
    riskdesk._CACHE.clear()
    assert riskdesk.pot_qty([], "A09", "BUY", 10, 100.0, 50000, 3.0, True)[0] == 0


def test_basket_buys_are_cut_and_a_locked_sell_still_counts(monkeypatch):
    C, V = world(vol=0.03)
    monkeypatch.setattr(riskdesk, "load", lambda s, today=None: riskdesk.build(C, V, sorted(set(s))))
    mk = lambda: [{"symbol": "A00", "side": "SELL", "qty": 400, "ltp": 100.0, "locked": lock},
                  {"symbol": "A01", "side": "BUY", "qty": 100, "ltp": 100.0}]
    lock = False
    o = mk()
    riskdesk.fit_buys(o, {"A00": 400}, {"A00": 100.0, "A01": 100.0}, 200000, LIM)
    assert o[1]["qty"] == 100
    lock = True                                                  # 20% of the book is stuck: no room for more
    o = mk()
    notes = riskdesk.fit_buys(o, {"A00": 400}, {"A00": 100.0, "A01": 100.0}, 200000, LIM)
    assert o[1]["qty"] < 100 and o[1]["asked"] == 100 and o[0]["qty"] == 400 and notes


def test_index_preview_buys_nothing_when_risk_cannot_be_measured(monkeypatch):
    from research_private.kite.store import DhanAccount, IndexHolding, IndexRebalance, IndexState, Session
    from tests.test_kindex import FakeDhan, _dhan_account, _drop_account, at
    kindex._state()
    with Session() as s:
        for t in (IndexRebalance, IndexHolding, IndexState):
            s.query(t).delete()
        s.commit()
    _dhan_account(monkeypatch)
    kindex.update(capital=200000.0, settings={"live_buys": True})
    monkeypatch.setattr(riskdesk, "load", lambda *a, **k: 1 / 0)
    pv = kindex.preview_basket(4242, dhan_client=FakeDhan({"AAA": 500.0, "BBB": 200.0}), now=at(9, 0))
    assert not pv["orders"] and len(pv["skipped"]) == 2 and pv["token"] is None and "couldn't be measured" in pv["risk"][0]
    _drop_account()
    with Session() as s:
        for t in (IndexRebalance, IndexState):
            s.query(t).delete()
        s.commit()


# ------------------------------------------------------------------ traps
TODAY = dt.date(2026, 12, 11)


def candles(closes, vol):
    c = pd.Series(closes, dtype=float)
    return pd.DataFrame({"date": DAYS[-len(c):], "open": c, "high": c, "low": c * 0.97, "close": c, "volume": vol})


def pumped():
    c = list(100 + np.sin(np.arange(110)))
    for i in range(20):
        c.append(c[-1] * (1.05 if i % 3 != 2 else 0.99))
    return candles(c, [1e5] * 125 + [9e5] * 5)


NO_FACTS = {"news": set(), "news_ok": True, "deals": {}, "deals_ok": True, "holding": {}}


def test_a_pump_is_blocked_and_a_steady_stock_is_clear(monkeypatch):
    px = {"PUMP": pumped(), "CALM": candles(100 + np.sin(np.arange(130)), [1e5] * 130)}
    monkeypatch.setattr(crowding, "facts", lambda s, d: NO_FACTS)
    got = crowding.check(px, TODAY, px)
    assert got["PUMP"].blocked and any("no news" in w for w in got["PUMP"].why) and got["CALM"].score == 0
    assert got["CALM"].unchecked == ["shareholding change"]
    monkeypatch.setattr(crowding, "facts", lambda s, d: {**NO_FACTS, "news_ok": False})
    t = crowding.check(["PUMP"], TODAY, px)["PUMP"]              # no news collected isn't "no news"
    assert "news" in t.unchecked and not any("no news" in w for w in t.why)
    monkeypatch.setattr(crowding, "facts", lambda s, d: 1 / 0)
    assert crowding.check(["CALM"], TODAY, px)["CALM"].unchecked == ["news", "bulk deals", "shareholding"]
    assert set(crowding.blocked(px, TODAY, px)) <= {"PUMP"}


def test_ownership_marks_from_the_facts_database():
    from invplat.db import Company, Deal, News, Session, Shareholding, init_db
    init_db()
    src = {"source_url": "https://example.test"}
    with Session() as s:
        s.add(Company(isin="INE0TRAP0001", nse_symbol="TRAPCO", name="Trap Co", **src))
        s.flush()
        for q, prom, pl, fii, pub in ((dt.date(2026, 6, 30), 55.0, 1.0, 12.0, 33.0), (dt.date(2026, 9, 30), 50.0, 9.0, 8.0, 42.0)):
            s.add(Shareholding(isin="INE0TRAP0001", quarter_end=q, promoter=prom, pledged=pl, fii=fii, dii=0.0, public=pub, **src))
        s.add(Deal(date=dt.date(2026, 12, 8), exchange="NSE", kind="bulk", symbol="TRAPCO", client="BIG HOLDER", side="S",
                   qty=1e6, price=100.0, **src))
        s.add(News(title="x", url="https://example.test/trapnews", source="t", symbols=["OTHER"],
                   published_at=dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc), **src))
        s.commit()
    try:
        px = {"TRAPCO": candles(100 + np.sin(np.arange(130)), [1e5] * 130)}
        t = crowding.check(["TRAPCO"], TODAY, px)["TRAPCO"]
        assert t.score == 65 and t.blocked and not t.unchecked
        assert "promoters' holding fell 5.0 points" in t.why[1] and "sold a net ₹10.0 cr" in t.why[0]
        early = crowding.check(["TRAPCO"], dt.date(2026, 9, 1), px)["TRAPCO"]     # nothing from the future
        assert early.score == 0
    finally:
        with Session() as s:
            s.query(Deal).filter_by(symbol="TRAPCO").delete()
            s.query(Shareholding).filter_by(isin="INE0TRAP0001").delete()
            s.query(News).filter_by(url="https://example.test/trapnews").delete()
            s.query(Company).filter_by(isin="INE0TRAP0001").delete()
            s.commit()


# ------------------------------------------------------------------ luck
def test_the_bar_rises_with_every_strategy_tried():
    g = np.random.default_rng(1)
    e = luck.evidence(list(0.3 * 0.01 + g.normal(0, 0.01, 100)))
    c = [luck.confidence(e, n) for n in (1, 5, 20, 100)]
    assert c == sorted(c, reverse=True) and c[0] > 0.95 > c[-1]
    assert luck.confidence(luck.evidence([0.01] * 10), 1) is None
    dup = luck.evidence(list(np.repeat(0.003 + g.normal(0, 0.01, 50), 2)))        # the same bet counted twice
    assert dup["n_eff"] < 60


def test_best_of_many_useless_strategies_rarely_passes():
    g = np.random.default_rng(7)
    old = new = 0
    for _ in range(300):
        best = max((luck.evidence(list(g.normal(0, 0.01, 100))) for _ in range(20)), key=lambda e: e["sr"])
        old += luck.confidence(best, 1) >= 0.95
        new += luck.confidence(best, 20) >= 0.95
    assert old > 150 and new <= 15 * 1.6                           # 5% is what the test allows


def test_trials_are_remembered_and_repeats_do_not_count():
    a = luck.record([luck.key("screen", [{"left": "x"}])])
    assert luck.record([luck.key("screen", [{"left": "x"}])]) == a
    assert luck.record([luck.key("screen", [{"left": "y"}])]) == a + 1


def test_real_money_needs_the_luck_test(monkeypatch):
    from research_private.kite.store import LabResult, Session, init_db
    init_db()
    ok, m = luck.judge(True, {"evidence": {"n": 100, "n_eff": 100, "sr": 0.15, "skew": 0, "kurt": 3}}, 25)
    assert not ok and m["basic"] and m["confidence"] < 0.95
    assert luck.judge(True, {"evidence": {"n": 100, "n_eff": 100, "sr": 0.6, "skew": 0, "kurt": 3}}, 25)[0]
    assert not luck.judge(False, {"evidence": {"n": 100, "n_eff": 100, "sr": 0.6, "skew": 0, "kurt": 3}}, 25)[0]
    from research_private import recommend
    with Session() as s:
        s.query(LabResult).delete()
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True, metrics={}))
        s.add(LabResult(strategy="swing_breakout", style="swing", passed=False, metrics=m))
        s.commit()
        assert lab.passed_strategies() == set()                      # an old pass waits for a new run
        assert recommend.failed_setups() == set()                    # unproven isn't the same as losing
        s.query(LabResult).delete()
        s.commit()
