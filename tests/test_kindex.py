"""Kamao Index: scoring, selection rules, weights, backtest (no look-ahead), paper NAV, Dhan basket."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from research_private import kindex

DAYS = pd.bdate_range(end="2026-12-11", periods=700)
SECTORS = ["Financials", "IT", "Healthcare", "Auto", "FMCG", "Metals", "Energy", "Capital Goods", "Chemicals", "Power"]


def market(n=80, seed=1):
    """n stocks in 8 sectors; a stock's drift depends on its sector and its own trend."""
    rng = np.random.default_rng(seed)
    syms = [f"S{i:02d}" for i in range(n)]
    sec = pd.Series({s: SECTORS[i % len(SECTORS)] for i, s in enumerate(syms)})
    sec_drift = {k: d for k, d in zip(SECTORS, np.linspace(-0.0006, 0.0012, len(SECTORS)))}
    C, V = {}, {}
    for i, s in enumerate(syms):
        drift = sec_drift[sec[s]] + rng.normal(0, 0.0004)
        r = rng.normal(drift, 0.015, len(DAYS))
        C[s] = 100 * np.exp(np.cumsum(r))
        V[s] = rng.uniform(2e5, 2e6, len(DAYS)) * (1 + i / n)
    C, V = pd.DataFrame(C, index=DAYS), pd.DataFrame(V, index=DAYS)
    facts = pd.DataFrame({"industry": None, "shares_cr": [np.nan] * n, "pledged": [np.nan] * n}, index=syms)
    bench = pd.Series(10000 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, len(DAYS)))), index=DAYS)
    return C, V, sec, facts, bench


def test_sector_names_from_exchange_industries():
    assert kindex.sector_of("Private Sector Bank") == "Financials"
    assert kindex.sector_of("Computers - Software & Consulting") == "IT"
    assert kindex.sector_of("Pharmaceuticals") == "Healthcare"
    assert kindex.sector_of("Auto Components & Equipments") == "Auto"
    assert kindex.sector_of("Cement & Cement Products") == "Materials"
    assert kindex.sector_of(None) == "Others"


def test_scores_selection_quotas_sector_caps_and_weights():
    C, V, sec, facts, _ = market()
    conf = kindex.cfg({"min_value_cr": 0.5})
    f = kindex.Factors(C, V)
    t, table = kindex.score_day(f, len(C) - 1, sec, conf)
    assert len(t) > 60 and {"momentum", "volume", "sector_score", "score", "rank"} <= set(t.columns)
    assert t.score.between(0, 100).all()
    strongest = table[0]["sector"]
    assert table[0]["status"] == "overweight" and table[-1]["status"] == "avoid"
    t = kindex.attach_buckets(t, facts, conf)
    picked, why = kindex.select(t, [], 30, conf)
    assert len(picked) == 30 and len(why["added"]) == 30
    chosen = t.loc[picked]
    assert chosen.sector.value_counts().max() <= conf["max_per_sector"]
    assert not chosen.avoid_sector.any() and chosen.trend_ok.all() and (chosen.r6 > 0).all()
    assert (chosen.sector == strongest).sum() >= 3                                # rotation tilts to strong sectors
    w = kindex.weights(t, picked, conf)
    assert w.sum() == pytest.approx(1.0) and w.max() <= conf["max_weight"] + 1e-6 and w.min() >= conf["min_weight"] - 1e-6
    assert w.groupby(chosen.sector).sum().max() <= conf["sector_cap"] + 1e-6
    hi, lo = chosen.score.idxmax(), chosen.score.idxmin()
    assert w[hi] >= w[lo]                                                         # score weighted


def test_buffer_keeps_members_and_exit_rules_remove_them():
    C, V, sec, facts, _ = market()
    conf = kindex.cfg({"min_value_cr": 0.5})
    t, _ = kindex.score_day(kindex.Factors(C, V), len(C) - 1, sec, conf)
    t = kindex.attach_buckets(t, facts, conf)
    inside = t[(t["rank"] > 30) & (t["rank"] <= 45) & ~t.exit_price].index[0]
    outside = t[(t["rank"] > 60) & ~t.exit_price].index[0]
    picked, why = kindex.select(t, [inside, outside], 30, conf, "monthly")
    assert inside in picked and outside not in picked and "beyond" in why["removed"][outside]
    weekly, why_w = kindex.select(t, [inside], 30, conf, "weekly", blocked={inside})
    assert inside not in weekly and "quality" in why_w["removed"][inside]
    t2 = t.copy()
    t2.loc[inside, "exit_price"] = True
    _, why3 = kindex.select(t2, [inside], 30, conf, "weekly")
    assert "200-day" in why3["removed"][inside]


def test_quality_scores_and_guards():
    fund = {"GOOD": {"roe": 25, "roce": 30, "debt_to_equity": 0.2, "cfo_to_profit": 1.1, "profit_growth_1y": 20},
            "BAD": {"roe": -5, "roce": 2, "debt_to_equity": 3.0, "cfo_to_profit": -0.5, "profit_growth_1y": -40},
            "BANK": {"roe": 15, "debt_to_equity": 9.0, "cfo_to_profit": 0.8, "profit_growth_1y": 10}}
    q, guard = kindex.quality_scores(fund, pd.Series({"GOOD": "IT", "BAD": "Metals", "BANK": "Financials"}))
    assert q["GOOD"] > q["BAD"] and guard["GOOD"] and not guard["BAD"] and guard["BANK"]   # leverage ignored for banks


def test_buckets_by_market_cap_or_liquidity():
    conf = kindex.cfg()
    assert kindex.bucket_of(250000, 1, conf) == "large" and kindex.bucket_of(40000, 1, conf) == "mid"
    assert kindex.bucket_of(8000, 1, conf) == "small" and kindex.bucket_of(1200, 1, conf) == "micro"
    assert kindex.bucket_of(None, 50, conf) == "large" and kindex.bucket_of(None, 700, conf) == "micro"


def test_backtest_runs_with_costs_and_has_no_look_ahead():
    C, V, sec, facts, bench = market()
    conf = kindex.cfg({"min_value_cr": 0.5})
    full = kindex.backtest(C, V, bench, sec, facts, conf, 20)
    assert "cagr" in full and full["trades"] > 0 and full["turnover_per_year"] > 0 and full["benchmark"]["cagr"] is not None
    assert full["curve"] and "months_beating_benchmark" in full
    cut = 600
    early = kindex.backtest(C.iloc[:cut], V.iloc[:cut], bench.iloc[:cut], sec, facts, conf, 20)
    curve_full = {p["d"]: p["nav"] for p in full["curve"]}
    common = [p for p in early["curve"] if p["d"] in curve_full][:-2]
    assert common and all(abs(curve_full[p["d"]] - p["nav"]) < 1e-6 for p in common)   # later data changes nothing
    nf = kindex.backtest(C, V, bench, sec, facts, conf, 20, "no_rotation")
    assert nf["variant"] == "no_rotation"


def test_market_filter_holds_cash_in_a_falling_market():
    conf = kindex.cfg()
    down = pd.Series(np.linspace(200, 100, 300), index=DAYS[:300])
    up = pd.Series(np.linspace(100, 200, 300), index=DAYS[:300])
    assert kindex.market_invested(down, DAYS[299], conf) == 0.70
    assert kindex.market_invested(up, DAYS[299], conf) == 1.0
    assert kindex.market_invested(down, DAYS[299], {**conf, "market_filter": False}) == 1.0


def test_basket_plan_sells_first_and_never_sells_more_than_owned():
    target = [{"symbol": "A", "weight": 0.5}, {"symbol": "B", "weight": 0.5}]
    orders = kindex.plan(target, 100000, 1.0, book={"A": 10, "C": 40, "D": 5}, held={"A": 10, "C": 30, "D": 5},
                         ltp={"A": 1000, "B": 300, "C": 50, "D": 100})
    sides = [o["side"] for o in orders]
    assert sides == sorted(sides, key=lambda s: s != "SELL")                      # all sells before any buy
    by = {o["symbol"]: o for o in orders}
    assert by["C"]["side"] == "SELL" and by["C"]["qty"] == 30                     # capped by what Dhan shows held
    assert by["A"]["side"] == "BUY" and by["A"]["qty"] == 40                      # 50,000 / 1000 = 50 target, has 10
    assert by["B"]["qty"] == 166 and by["B"]["price"] == pytest.approx(301.5)     # limit 0.5% above, tick 0.05
    assert by["D"]["side"] == "SELL" and by["D"]["qty"] == 5
    assert kindex.plan(target, 100000, 0.7, {}, {}, {"A": 1000, "B": 300})[0]["qty"] in (35, 116)


@pytest.fixture
def fresh(monkeypatch):
    from research_private.kite.store import (IndexExec, IndexHolding, IndexNav, IndexRebalance, IndexState, Session,
                                             init_db)
    init_db()
    with Session() as s:
        for m in (IndexHolding, IndexNav, IndexExec, IndexRebalance, IndexState):
            s.query(m).delete()
        s.commit()
    yield
    with Session() as s:
        for m in (IndexHolding, IndexNav, IndexExec, IndexRebalance, IndexState):
            s.query(m).delete()
        s.commit()


def test_proposal_paper_nav_and_weekly_only_on_exit(fresh):
    C, V, sec, facts, bench = market()
    facts = facts.assign(industry=[{"Financials": "Private Sector Bank", "IT": "IT Services & Consulting",
                                    "Healthcare": "Pharmaceuticals", "Auto": "Automobiles", "FMCG": "Packaged Foods",
                                    "Metals": "Iron & Steel", "Energy": "Oil Refining", "Capital Goods": "Heavy Electrical Equipment",
                                    "Chemicals": "Specialty Chemicals", "Power": "Power Generation"}[x]
                                   for x in sec])
    kindex.update(settings={"min_value_cr": 0.5, "fund_gate": False})
    r = kindex.propose("monthly", prices=(C, V), facts=facts, fund={}, sentiment={}, bench=bench)
    assert r and len(r.members) == 30 and abs(sum(m["weight"] for m in r.members) - 1) < 1e-3
    assert r.changes["added"] and r.sectors and r.asof == C.index[-1].date()
    assert kindex.propose("weekly", prices=(C, V), facts=facts, fund={}, sentiment={}, bench=bench) is None
    closes = {m["symbol"]: m["close"] for m in r.members}
    day = C.index[-1].date() + dt.timedelta(days=3)
    out = kindex.update_nav(day, closes, bench_close=float(bench.iat[-1]))
    assert out["adopted"] == r.id and 99 < out["nav"] < 100                     # paid charges on the way in
    up = {k: v * 1.10 for k, v in closes.items()}
    out2 = kindex.update_nav(day + dt.timedelta(days=1), up, bench_close=float(bench.iat[-1]))
    assert out2["adopted"] is None and out2["nav"] == pytest.approx(out["nav"] * 1.10, rel=1e-3)
    s = kindex.summary()
    assert s["current"].id == r.id and len(s["nav"]) == 2 and abs(sum(s["by_sector"].values()) - 1) < 1e-3


class FakeDhan:
    def __init__(self, prices, held=None, fill=True):
        self.prices, self.held, self.placed, self.cancelled, self.fill = prices, held or {}, [], [], fill

    def quote(self, keys):
        return {k: {"last_price": self.prices[k.split(":")[1]], "lower_circuit_limit": 1, "upper_circuit_limit": 1e9,
                    "ohlc": {"close": self.prices[k.split(":")[1]] / 1.01}}
                for k in keys if k.split(":")[1] in self.prices}

    def ltp(self, keys):
        return self.quote(keys)

    def holdings(self):
        return [{"tradingsymbol": s, "quantity": q} for s, q in self.held.items()]

    def margins(self, segment=None):
        return {"equity": {"net": 1e7}}

    def place_order(self, **kw):
        self.placed.append(kw)
        return f"OID{len(self.placed)}"

    def cancel_order(self, variety="regular", order_id=None):
        self.cancelled.append(order_id)

    def order_history(self, order_id):
        p = self.placed[int(order_id[3:]) - 1]
        if order_id in self.cancelled:
            return [{"status": "CANCELLED", "filled_quantity": 0}]
        return [{"status": "COMPLETE" if self.fill else "OPEN", "filled_quantity": p["quantity"] if self.fill else 0}]


def _dhan_account(monkeypatch):
    from research_private import trading
    from research_private.kite.store import DhanAccount, IndexRebalance, Session
    with Session() as s:
        s.query(DhanAccount).filter(DhanAccount.owner_id == 4242).delete()
        acct = DhanAccount(owner_id=4242, label="test", client_id="X", api_key="k", api_secret_enc="x", trading_enabled=True,
                           max_order_value=1e7, max_orders_per_day=100, max_position_pct=100.0)
        s.add(acct)
        s.add(IndexRebalance(made_at=dt.datetime.now(dt.timezone.utc), asof=dt.date(2026, 12, 11), kind="manual",
                             members=[{"symbol": "AAA", "weight": 0.6, "fund_status": "pass"},
                                      {"symbol": "BBB", "weight": 0.4, "fund_status": "pass"}],
                             changes={}, sectors=[], invested=1.0))
        s.commit()
        aid = acct.id
    monkeypatch.setattr(trading, "orders_allowed", lambda broker="zerodha": True)
    monkeypatch.setattr(kindex.time, "sleep", lambda s: None)
    return aid


def at(h, m, day=14):
    return dt.datetime(2026, 12, day, h, m, tzinfo=kindex.IST)


def test_basket_is_planned_in_blocks_and_worked_through_the_day(fresh, monkeypatch):
    from research_private.kite.store import DhanAccount, IndexExec, IndexHolding, Session
    aid = _dhan_account(monkeypatch)
    kindex.update(capital=200000.0, settings={"live_buys": True, "risk_desk": False})
    k = FakeDhan({"AAA": 500.0, "BBB": 200.0}, fill=False)
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(9, 0))
    assert not pv["problems"] and pv["token"] and pv["day"] == dt.date(2026, 12, 14) and pv["times"][0] == "09:45"
    a = next(o for o in pv["orders"] if o["symbol"] == "AAA")
    assert a["qty"] == 240 and len(a["blocks"]) == 4 and sum(b["qty"] for b in a["blocks"]) == 240
    assert a["cap"] == pytest.approx(507.5) and a["floor"] is None                # buys: capped 1.5% above
    assert [b["offset"] for b in a["blocks"]] == [-0.004, -0.003, -0.002, 0.003]   # patient, then cross
    out = kindex.confirm_basket(4242, pv["token"], dhan_client=k)
    assert out["planned"] == 2 and not k.placed                                    # nothing sent yet
    assert kindex.execute_due(at(9, 30), {aid: k})["placed"] == 0                  # before the first block
    assert kindex.execute_due(at(9, 46), {aid: k})["placed"] == 2
    first = k.placed[0]
    assert first["product"] == "CNC" and first["order_type"] == "LIMIT" and first["price"] <= 507.5
    assert first["price"] == pytest.approx(498.0)                                  # 0.4% under 500
    k.prices["AAA"] = 520.0                                                        # price runs away
    kindex.execute_due(at(11, 16), {aid: k})                                       # unfilled block cancelled, rolled
    assert "OID1" in k.cancelled
    with Session() as s:
        ex = s.query(IndexExec).filter_by(symbol="AAA").one()
        b1, b2 = ex.blocks[0], ex.blocks[1]
        assert b1["status"] == "cancelled" and b1["qty"] == 0 and b2["qty"] == 120 and b2["status"] == "open"
        assert b2["limit"] == pytest.approx(507.5)                                 # capped, never chased above
    k.fill = True
    kindex.execute_due(at(13, 1), {aid: k})
    kindex.execute_due(at(15, 21), {aid: k})
    with Session() as s:
        ex = s.query(IndexExec).filter_by(symbol="AAA").one()
        assert ex.status in ("done", "partial") and ex.done == sum(b["filled"] for b in ex.blocks) and ex.done > 0
        assert s.query(IndexHolding).filter_by(symbol="AAA").one().qty == ex.done
        s.query(DhanAccount).filter(DhanAccount.owner_id == 4242).delete()
        s.commit()


def test_basket_confirmed_after_the_close_runs_next_trading_day_and_can_be_refused(fresh, monkeypatch):
    from research_private.kite.store import DhanAccount, Session
    _dhan_account(monkeypatch)
    kindex.update(settings={"live_buys": True, "risk_desk": False})
    k = FakeDhan({"AAA": 500.0, "BBB": 200.0})
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(18, 0, day=11))         # Friday evening
    assert pv["day"] == dt.date(2026, 12, 14) and pv["times"] == kindex.DEFAULTS["block_times"]
    with pytest.raises(kindex.BasketRefused):
        kindex.confirm_basket(4243, pv["token"], dhan_client=k)                    # someone else's token
    with Session() as s:
        s.query(DhanAccount).filter(DhanAccount.owner_id == 4242).delete()
        s.commit()


def test_profit_booking_rules():
    conf = kindex.cfg()
    t = pd.DataFrame({"stretch": [1.05, 1.40, 1.02]}, index=["A", "B", "C"])
    trims = kindex.profit_trims(t, {"A": 0.09, "B": 0.04, "C": 0.04}, {"A": 0.05, "B": 0.04, "C": 0.04}, conf)
    assert trims["A"][0] == 0.05 and "trimmed back" in trims["A"][1]               # grew to 1.8x its target
    assert trims["B"][0] == pytest.approx(0.04 * 2 / 3) and "booked" in trims["B"][1]
    assert "C" not in trims
    assert "B" not in kindex.profit_trims(t, {"B": 0.04}, {"B": 0.04}, conf, booked={"B"})   # once per rebuild


def test_live_values_and_benchmarks(fresh):
    kindex.update(paper={"units": {"AAA": 0.1}, "cash": 50.0, "last": {"AAA": 500.0}})
    out = kindex.live(prices={"NSE:AAA": 550.0})
    assert out["nav"] == pytest.approx(105.0) and out["today_pct"] == pytest.approx(5.0)


def test_small_drifts_in_kept_stocks_are_not_traded():
    target = [{"symbol": "A", "weight": 0.5}, {"symbol": "B", "weight": 0.5}]
    orders = kindex.plan(target, 100000, 1.0, book={"A": 48, "B": 100}, held={"A": 48, "B": 100},
                         ltp={"A": 1000, "B": 300}, band=0.01)
    assert {o["symbol"] for o in orders} == {"A", "B"}      # A ₹2,000 short, B ₹20,000 short: both beyond ₹1,000
    orders = kindex.plan(target, 100000, 1.0, book={"A": 50, "B": 165}, held={"A": 50, "B": 165},
                         ltp={"A": 1000, "B": 300}, band=0.01)
    assert orders == []                                     # B off by one share (₹300 < ₹1,000 band)


def test_missing_industries_are_others_not_an_error(fresh):
    C, V, sec, facts, bench = market()
    facts = facts.assign(industry=[np.nan if i % 3 else "Private Sector Bank" for i in range(len(facts))])
    assert kindex.sector_of(float("nan")) == "Others" and kindex.sector_of(None) == "Others"
    kindex.update(settings={"min_value_cr": 0.5, "fund_gate": False})
    r = kindex.propose("manual", prices=(C, V), facts=facts, fund={}, sentiment={}, bench=bench)
    assert r and all(m["industry"] in (None, "Private Sector Bank") for m in r.members)
    import json
    json.dumps(r.members, allow_nan=False)                 # Postgres JSON rejects NaN


def test_etfs_and_liquid_funds_are_never_scored():
    from research_private.kite.store import Instrument, Session, init_db
    init_db()
    rows = {"LIQUIDBEES": "NIPPON INDIA ETF LIQUID BEES", "LIQUIDCASE": "ZERODHA NIFTY 1D RATE LIQUID ETF",
            "NIFTYBEES": "NIPPON INDIA ETF NIFTY BEES", "GOLDIAM": "GOLDIAM INTERNATIONAL", "ICICIBANK": "ICICI BANK",
            "SILVERTUC": "SILVER TOUCH TECHNOLOGIES", "MON100": "MOTILAL OSWAL NASDAQ 100 ETF"}
    with Session() as s:
        for i, (sym, name) in enumerate(rows.items()):
            s.merge(Instrument(instrument_token=990000 + i, exchange="NSE", tradingsymbol=sym, name=name,
                               segment="NSE", instrument_type="EQ", updated_on=dt.date(2026, 12, 14)))
        s.commit()
    try:
        assert kindex.equities_only(list(rows)) == ["GOLDIAM", "ICICIBANK", "SILVERTUC"]
    finally:
        with Session() as s:
            s.query(Instrument).filter(Instrument.instrument_token.between(990000, 990010)).delete()
            s.commit()
    # and a near-flat series (a liquid fund) is not even scored, whatever it's called
    C, V, sec, facts, _ = market()
    C["FLAT"] = 1000 * np.exp(np.cumsum(np.full(len(C), 0.00025)))           # ~6.5% a year, almost no volatility
    V["FLAT"] = 5e6
    t, _ = kindex.score_day(kindex.Factors(C, V), len(C) - 1, sec, kindex.cfg({"min_value_cr": 0.5}))
    assert "FLAT" not in t.index and len(t) > 60


def test_executor_reports_why_nothing_was_placed(fresh, monkeypatch, tmp_path):
    from research_private import trading
    from research_private.kite import settings as ks
    from research_private.kite.store import DhanAccount, OrderAudit, Session
    monkeypatch.setattr(ks, "PRIVATE_DIR", tmp_path)
    aid = _dhan_account(monkeypatch)
    kindex.update(capital=200000.0, settings={"live_buys": True, "risk_desk": False})
    k = FakeDhan({"AAA": 500.0, "BBB": 200.0})
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(9, 0))
    kindex.confirm_basket(4242, pv["token"], dhan_client=k)
    monkeypatch.setattr(trading, "orders_allowed", lambda broker="zerodha": False)    # switched off on the scheduler
    kindex.execute_due(at(9, 46), {aid: k})
    st = kindex.executor_status()
    assert st["placed"] == 0 and "DHAN_ALLOW_ORDERS" in st["last_problem"]["problems"][0] and not k.placed
    with Session() as s:
        errs = s.query(OrderAudit).filter(OrderAudit.action == "error", OrderAudit.source.like("index:%")).count()
        assert errs >= 1                                                           # visible in the order log too
        s.query(DhanAccount).filter(DhanAccount.owner_id == 4242).delete()
        s.commit()


def test_dhan_ip_refusal_explains_the_whitelist():
    from research_private import dhan

    class R:
        status_code = 400
        content = b"x"
        text = "x"

        def json(self):
            return {"errorCode": "DH-905", "errorMessage": "Invalid IP"}

    class S:
        headers = {}

        def request(self, *a, **kw):
            return R()
    h = dhan.DhanHTTP("C1", "tok", session=S())
    with pytest.raises(dhan.DhanError) as e:
        h.call("POST", "/orders", {"x": 1}, order=True)
    assert "curl -4 ifconfig.me" in str(e.value) and "DH-905" in str(e.value)
    assert isinstance(dhan._session().get_adapter("https://api.dhan.co"), dhan._IPv4Adapter)


# ------------------------------------------------------------------ fundamentals first + crash exits (30 Dec 2026)
GOOD = {"roe": 20.0, "roce": 22.0, "debt_to_equity": 0.3, "cfo_to_profit": 1.0, "profit_years": 2, "loss_years": 0,
        "pledged_pct": 0.0, "pe": 20.0}
INDUSTRY = {"Financials": "Private Sector Bank", "IT": "IT Services & Consulting", "Healthcare": "Pharmaceuticals",
            "Auto": "Automobiles", "FMCG": "Packaged Foods", "Metals": "Iron & Steel", "Energy": "Oil Refining",
            "Capital Goods": "Heavy Electrical Equipment", "Chemicals": "Specialty Chemicals", "Power": "Power Generation"}


def test_gate_treats_missing_data_as_no_and_weak_figures_as_fail():
    sec = pd.Series({"BANK": "Financials"})
    fund = {"OK": GOOD, "NOPLEDGE": {k: v for k, v in GOOD.items() if k != "pledged_pct"}, "DEBT": {**GOOD, "debt_to_equity": 1.6},
            "LOSS": {**GOOD, "loss_years": 1}, "NAN": {**GOOD, "roe": float("nan")},
            "BANK": {"roe": 15.0, "profit_years": 2, "loss_years": 0, "pledged_pct": 0.0}}
    g = kindex.fundamental_gate([*fund, "NONE"], fund, sec, kindex.cfg())
    assert g["OK"][0] == "pass" and g["BANK"][0] == "pass"
    assert g["NOPLEDGE"][0] == "no data" and "pledge" in g["NOPLEDGE"][1]
    assert g["NONE"][0] == g["NAN"][0] == "no data" and g["DEBT"][0] == g["LOSS"][0] == "fail"


def test_old_saved_score_weights_do_not_survive_the_new_rules():
    old = kindex.cfg({"w_momentum": 0.6, "max_weight": 0.05})
    assert old["w_momentum"] == 0.20 and old["max_weight"] == 0.05 and not old["live_buys"]
    assert kindex.cfg({"w_momentum": 0.3, "rules": kindex.RULES})["w_momentum"] == 0.3


def test_caps_are_never_stretched_when_few_stocks_pass():
    t = pd.DataFrame({"score": [90, 80, 70.0], "sector": ["IT", "Auto", "FMCG"], "bucket": ["large", "mid", "micro"]},
                     index=["A", "B", "M"])
    w = kindex.weights(t, ["A", "B", "M"], kindex.cfg())
    assert w["A"] == pytest.approx(0.06) and w["M"] == pytest.approx(0.02) and w.sum() == pytest.approx(0.14)
    assert kindex.weights(t, ["A", "B"], kindex.cfg(), 0.05).sum() == pytest.approx(0.05)


def _crashing(days):
    """A stock up strongly over the year that then falls by `days` (daily returns), beside a normal market."""
    C, V, sec, facts, bench = market()
    r = np.full(len(C), 0.006)
    r[-len(days):] = np.log(1 + np.array(days))
    C["HOT"], V["HOT"] = 100 * np.exp(np.cumsum(r)), 5e6
    L = C * 0.99
    L["HOT"] = C["HOT"]
    return C, V, sec, facts, bench, L


def test_crash_exits_fire_even_when_the_score_still_ranks_the_stock_first():
    conf = kindex.cfg({"min_value_cr": 0.5, "w_momentum": 1, "w_quality": 0, "w_value": 0, "w_volume": 0, "w_sector": 0,
                       "rules": kindex.RULES})
    C, V, sec, facts, _, L = _crashing([-0.10] * 3)
    t, _ = kindex.score_day(kindex.Factors(C, V), len(C) - 1, sec, conf)
    assert t.at["HOT", "rank"] <= 5 and not t.at["HOT", "exit_price"]              # the old rules kept it
    out, _ = kindex.crash_exits(C, len(C) - 1, ["HOT"], {}, conf, kindex.circuit_closes(C, L))
    assert "lower circuit" in out["HOT"]
    out, _ = kindex.crash_exits(C, len(C) - 1, ["HOT"], {}, conf)
    assert "3-month high" in out["HOT"]
    assert "against cost" in kindex.crash_exits(C, len(C) - 1, ["HOT"], {"HOT": C["HOT"].iat[-1] * 1.2}, conf)[0]["HOT"]
    C2, *_ , L2 = _crashing([-0.5])                                                # 1:1 bonus, unadjusted candles
    out, check = kindex.crash_exits(C2, len(C2) - 1, ["HOT"], {}, conf, kindex.circuit_closes(C2, L2))
    assert not out and "split" in check["HOT"]


def test_daily_check_removes_a_crash_and_bans_it_and_only_passing_stocks_enter(fresh):
    C, V, sec, facts, bench, L = _crashing([-0.10] * 3)
    facts = facts.reindex([*facts.index, "HOT"]).assign(industry=[*(INDUSTRY[x] for x in sec), "Automobiles"])
    fund = {s: GOOD for s in C.columns if s == "HOT" or int(s[1:]) % 2 == 0}
    kindex.update(settings={"min_value_cr": 0.5})
    now = dt.datetime(2026, 12, 8, 11, tzinfo=dt.timezone.utc)
    kw = dict(facts=facts, fund=fund, sentiment={}, bench=bench)
    a = kindex.propose("monthly", now=now, prices=(C.iloc[:-3], V.iloc[:-3]), lows=L.iloc[:-3], **kw)
    names = {m["symbol"] for m in a.members}
    assert names and names <= set(fund) and all(m["fund_status"] == "pass" for m in a.members)
    assert max(m["weight"] for m in a.members) <= 0.06 + 1e-6
    from research_private.kite.store import IndexRebalance, Session
    with Session() as s:                                                           # hold HOT, bought before the fall
        row = s.get(IndexRebalance, a.id)
        row.members = [*row.members, {**row.members[0], "symbol": "HOT", "weight": 0.04, "entry": float(C["HOT"].iat[-4])}]
        s.commit()
    b = kindex.propose("daily", now=now + dt.timedelta(days=3), prices=(C, V), lows=L, **kw)
    assert b.changes["removed"]["HOT"].startswith(kindex.CRASH) and "HOT" not in {m["symbol"] for m in b.members}
    assert "HOT" in kindex.recent_crashes(now + dt.timedelta(days=30), 60)
    assert "HOT" not in kindex.recent_crashes(now + dt.timedelta(days=90), 60)
    c = kindex.propose("monthly", now=now + dt.timedelta(days=4), prices=(C, V), lows=L, **kw)
    assert "HOT" not in {m["symbol"] for m in c.members}


def test_member_without_data_is_kept_and_flagged_but_never_grows(fresh):
    C, V, sec, facts, bench = market()
    facts = facts.assign(industry=[INDUSTRY[x] for x in sec])
    kindex.update(settings={"min_value_cr": 0.5, "fund_gate": False})
    kw = dict(prices=(C, V), facts=facts, sentiment={}, bench=bench, lows=C * 0.99)
    a = kindex.propose("monthly", fund={s: GOOD for s in C.columns}, **kw)
    calm = [m for m in a.members if m["rank"] <= 20][:3]
    kindex.update(settings={"fund_gate": True})
    lacking = {m["symbol"] for m in calm}
    b = kindex.propose("manual", fund={s: GOOD for s in C.columns if s not in lacking},
                       current_weights={m["symbol"]: 0.02 for m in a.members}, **kw)
    kept = [m for m in b.members if m["symbol"] in lacking]
    assert len(kept) == 3 and all(m["fund_status"] == "no data" and m["weight"] <= 0.02 for m in kept)


def test_nothing_enters_without_fundamentals(fresh):
    C, V, sec, facts, bench = market()
    kindex.update(settings={"min_value_cr": 0.5})
    r = kindex.propose("manual", prices=(C, V), facts=facts, fund={}, sentiment={}, bench=bench)
    assert r.members == [] and r.invested == 0
    assert kindex.summary()["scores"]["gate"]["passed"] == 0


def test_paper_cannot_sell_a_stock_locked_at_its_lower_circuit(fresh):
    from research_private.kite.store import IndexRebalance, Session
    kindex.update(paper={"units": {"X": 1.0}, "cash": 0.0, "last": {"X": 100.0}})
    with Session() as s:
        s.add(IndexRebalance(made_at=dt.datetime(2026, 12, 14, 11, tzinfo=dt.timezone.utc), asof=dt.date(2026, 12, 14), kind="daily",
                             members=[{"symbol": "Y", "weight": 1.0}], changes={}, sectors=[], invested=1.0))
        s.commit()
    kw = dict(bench_closes={"NIFTY 50": 1.0})
    one = kindex.update_nav(dt.date(2026, 12, 15), {"X": 90.0, "Y": 10.0}, locked={"X"}, **kw)
    p = kindex.state()["paper"]
    assert one["nav"] == pytest.approx(90.0) and p["units"]["X"] == pytest.approx(1.0) and p["stuck"] == ["X"]
    assert p["cash"] >= -1e-9 and p["units"].get("Y", 0) == pytest.approx(0.0)
    two = kindex.update_nav(dt.date(2026, 12, 16), {"X": 80.0, "Y": 10.0}, locked=set(), **kw)
    p = kindex.state()["paper"]
    assert 79 < two["nav"] < 80 and "X" not in p["units"] and p["stuck"] == []     # the further fall is booked


class LockedDhan(FakeDhan):
    """X is at its lower circuit; Dhan refuses any price outside the band."""
    refuse = 0

    def quote(self, keys):
        q = super().quote(keys)
        if "NSE:XXX" in q:
            q["NSE:XXX"].update(lower_circuit_limit=60.0, upper_circuit_limit=73.3)
        return q

    def place_order(self, **kw):
        if kw["tradingsymbol"] == "XXX" and not 60.0 <= kw["price"] <= 73.3:
            raise RuntimeError("Dhan DH-906: price outside circuit")
        if self.refuse:
            self.refuse -= 1
            raise RuntimeError("Dhan DH-904: too many requests")
        return super().place_order(**kw)


def _hold(**book):
    from research_private.kite.store import IndexHolding, Session
    with Session() as s:
        for sym, (qty, avg) in book.items():
            s.add(IndexHolding(symbol=sym, qty=qty, avg_price=avg))
        s.commit()


def _drop_account():
    from research_private.kite.store import DhanAccount, Session
    with Session() as s:
        s.query(DhanAccount).filter(DhanAccount.owner_id == 4242).delete()
        s.commit()


def test_locked_stock_is_sold_at_the_circuit_price_and_buys_stay_off(fresh, monkeypatch, tmp_path):
    from research_private.kite import settings as ks
    monkeypatch.setattr(ks, "PRIVATE_DIR", tmp_path)
    aid = _dhan_account(monkeypatch)
    _hold(XXX=(100, 100.0))
    k = LockedDhan({"AAA": 500.0, "BBB": 200.0, "XXX": 60.0}, held={"XXX": 100}, fill=False)
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(9, 0))
    assert pv["token"] and [o["symbol"] for o in pv["orders"]] == ["XXX"]          # the sell isn't held up by the buys
    assert {o["symbol"] for o in pv["skipped"]} == {"AAA", "BBB"} and "off" in pv["skipped"][0]["problems"][0]
    o = pv["orders"][0]
    assert o["locked"] and o["price"] == 60.0 and [b["at"] for b in o["blocks"]] == ["09:16"]
    kindex.confirm_basket(4242, pv["token"], dhan_client=k)
    k.refuse = 1
    assert kindex.execute_due(at(9, 16), {aid: k})["placed"] == 0                  # refused once ...
    assert kindex.execute_due(at(9, 17), {aid: k})["placed"] == 1                  # ... and tried again
    assert k.placed[0]["price"] == 60.0 and k.placed[0]["quantity"] == 100
    kindex.execute_due(at(13, 1), {aid: k})
    assert not k.cancelled and len(k.placed) == 1                                  # keeps its place in the queue
    _drop_account()


def test_a_timeout_is_never_repeated(fresh, monkeypatch, tmp_path):
    from research_private.kite import settings as ks
    monkeypatch.setattr(ks, "PRIVATE_DIR", tmp_path)
    aid = _dhan_account(monkeypatch)
    _hold(XXX=(100, 100.0))
    k = LockedDhan({"AAA": 500.0, "BBB": 200.0, "XXX": 60.0}, held={"XXX": 100})
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(9, 0))
    kindex.confirm_basket(4242, pv["token"], dhan_client=k)
    calls = []
    monkeypatch.setattr(k, "place_order", lambda **kw: calls.append(kw) or (_ for _ in ()).throw(TimeoutError("timed out")))
    for m in (16, 17, 18):
        kindex.execute_due(at(9, m), {aid: k})
    assert len(calls) == 1
    _drop_account()


def test_switching_buys_off_stops_a_confirmed_plan(fresh, monkeypatch, tmp_path):
    from research_private.kite import settings as ks
    from research_private.kite.store import IndexExec, Session
    monkeypatch.setattr(ks, "PRIVATE_DIR", tmp_path)
    aid = _dhan_account(monkeypatch)
    kindex.update(settings={"live_buys": True, "risk_desk": False})
    k = FakeDhan({"AAA": 500.0, "BBB": 200.0}, fill=False)
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(9, 0))
    kindex.confirm_basket(4242, pv["token"], dhan_client=k)
    kindex.execute_due(at(9, 46), {aid: k})
    kindex.update(settings={"live_buys": False})
    kindex.execute_due(at(11, 16), {aid: k})
    assert len(k.placed) == 2 and set(k.cancelled) == {"OID1", "OID2"}
    with Session() as s:
        assert {e.status for e in s.query(IndexExec)} == {"stopped"}
    _drop_account()


def test_fallen_stock_is_not_topped_up(fresh, monkeypatch):
    _dhan_account(monkeypatch)
    _hold(AAA=(240, 500.0))
    kindex.update(capital=200000.0, settings={"live_buys": True, "risk_desk": False})
    k = FakeDhan({"AAA": 300.0, "BBB": 200.0}, held={"AAA": 240})
    pv = kindex.preview_basket(4242, dhan_client=k, now=at(9, 0))
    assert {o["symbol"] for o in pv["orders"] + pv["skipped"]} == {"BBB"}
    _drop_account()


def test_screener_csv_import_feeds_the_gate(fresh):
    from research_private import browser_capture as bc
    from research_private.kite.store import BrowserCapture, Session
    day = dt.date(2026, 12, 30)
    text = ("Name,NSE Code,Return on equity,Return on capital employed,Debt to equity,Pledged percentage,Price to Earning,"
            "Cash from operations last year,Profit after tax last year,Profit after tax preceding year\n"
            'Good Co,CSVGOOD,21.5,25,0.1,0,18,"1,200","1,000",900\nLoss Co,CSVLOSS,14,15,0.2,0,30,50,40,-10\nNo code,,1,1,1,1,1,1,1,1\n')
    out = bc.import_screener_csv(text, day)
    try:
        assert out == {"rows": 2, "missing": []} and bc.import_screener_csv(text, day)["rows"] == 2      # idempotent
        f = kindex.load_fundamentals(["CSVGOOD", "CSVLOSS"], day)
        g = kindex.fundamental_gate(list(f), f, pd.Series(dtype=str), kindex.cfg())
        assert g["CSVGOOD"][0] == "pass" and g["CSVLOSS"][0] == "fail" and f["CSVGOOD"]["cfo_to_profit"] == 1.2
        assert kindex.load_fundamentals(["CSVGOOD"], day + dt.timedelta(days=200)) == {}                 # stale
        with pytest.raises(ValueError):
            bc.import_screener_csv("a,b\n1,2\n")
    finally:
        with Session() as s:
            s.query(BrowserCapture).filter(BrowserCapture.source == "screener-csv").delete()
            s.commit()


def test_backtest_crash_exits_cut_the_loss():
    C, V, sec, facts, bench, L = _crashing([-0.10, -0.10, -0.10, -0.02, -0.02, -0.02, -0.02, -0.02])
    conf = kindex.cfg({"min_value_cr": 0.5, "w_momentum": 1, "w_quality": 0, "w_value": 0, "w_volume": 0, "w_sector": 0,
                       "rules": kindex.RULES, "avoid_sectors": 0, "stretch": 1e9, "entry_stretch": 1e9})
    a = kindex.backtest(C, V, bench, sec, facts, conf, 20, "full", lows=L)
    b = kindex.backtest(C, V, bench, sec, facts, conf, 20, "no_crash_exits", lows=L)
    assert a["crash_exits"] > 0 and b["crash_exits"] == 0
