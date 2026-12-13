"""Market context: indices, VIX, sectors, commodities / USDINR, spillover; point-in-time; sync; group selection."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from research_private import decide, market
from research_private.kite.store import MarketSeries, Session, init_db

DAYS = pd.bdate_range(end="2026-12-09", periods=600)


def make_panel(seed=3):
    rng = np.random.default_rng(seed)
    cols = {}
    for name in market.INDICES + market.SECTORS + market.DRIVERS:
        if name in cols:
            continue
        base = 20.0 if name == "INDIA VIX" else 1000.0
        cols[name] = base * np.exp(np.cumsum(rng.normal(0, 0.012, len(DAYS))))
    return pd.DataFrame(cols, index=DAYS)


def stock_from(pan, seed=4):
    """Moves 1.5x with NIFTY IT and -0.8x with crude, plus its own noise."""
    rng = np.random.default_rng(seed)
    r = 1.5 * np.log(pan["NIFTY IT"]).diff().fillna(0) - 0.8 * np.log(pan["CRUDEOIL"]).diff().fillna(0) \
        + rng.normal(0, 0.006, len(pan))
    return pd.Series(500 * np.exp(np.cumsum(r)), index=pan.index)


def test_each_stock_gets_its_own_sector_commodity_push_and_spillover():
    pan = make_panel()
    close = stock_from(pan)
    f = market.stock_frame(close, pan)
    last = f.iloc[-1]
    it5 = pan["NIFTY IT"].iat[-1] / pan["NIFTY IT"].iat[-6] - 1
    assert last.sec_mom5 == pytest.approx(it5)                               # picked its own sector
    assert last.rs_sec20 == pytest.approx(close.iat[-1] / close.iat[-21] - 1 - (pan["NIFTY IT"].iat[-1] / pan["NIFTY IT"].iat[-21] - 1))
    crude5 = pan["CRUDEOIL"].iat[-1] / pan["CRUDEOIL"].iat[-6] - 1
    assert np.sign(last.cmd_push5) == -np.sign(crude5) or abs(crude5) < 1e-3   # crude up -> pressure down
    # a day the sector jumps 3% and the stock doesn't move: it lagged its driver -> positive spillover gap
    pan2, close2 = pan.copy(), close.copy()
    pan2.iloc[-1, pan2.columns.get_loc("NIFTY IT")] = pan2["NIFTY IT"].iat[-2] * 1.03
    pan2.iloc[-1, pan2.columns.get_loc("CRUDEOIL")] = pan2["CRUDEOIL"].iat[-2]
    close2.iloc[-1] = close2.iat[-2]
    assert market.stock_frame(close2, pan2).spill_gap1.iat[-1] > 0.03       # beta ~1.5 x 3%
    assert set(f.columns) == {c for g in market.PRICE_GROUPS for c in market.GROUPS[g]}
    m = market.market_frame(pan).iloc[-1]
    assert m.mkt_mom5 == pytest.approx(pan["NIFTY 50"].iat[-1] / pan["NIFTY 50"].iat[-6] - 1)


def test_features_are_point_in_time():
    pan = make_panel()
    close = stock_from(pan)
    full = market.stock_frame(close, pan)
    cut = DAYS[450]
    early = market.stock_frame(close[close.index <= cut], pan[pan.index <= cut])
    pd.testing.assert_frame_equal(full.loc[:cut], early, check_freq=False)    # later data changes nothing earlier


class FakeKite:
    def __init__(self, pan):
        self.pan, self.calls = pan, []
        self.tokens = {}

    def instruments(self, ex):
        out = []
        for i, (name, e) in enumerate(market.FUTURES.items()):
            if e == ex:
                for k, exp in enumerate(("2026-12-26", "2027-01-27")):
                    out.append({"instrument_token": 900000 + i * 10 + k, "name": name, "instrument_type": "FUT",
                                "expiry": dt.date.fromisoformat(exp), "exchange": ex, "tradingsymbol": f"{name}{k}"})
                    self.tokens[900000 + i * 10 + k] = name
        return out

    def historical_data(self, token, frm, to, interval, continuous=False):
        self.calls.append((token, continuous))
        name = self.tokens[token]
        s = self.pan[name]
        s = s[(s.index.date >= frm) & (s.index.date <= to)]
        return [{"date": d, "open": v, "high": v, "low": v, "close": v, "volume": 0} for d, v in s.items()]


def test_sync_stores_indices_and_continuous_futures(monkeypatch):
    from research_private.kite import sync as ksync
    init_db()
    pan = make_panel()
    k = FakeKite(pan)
    synced = []
    monkeypatch.setattr(ksync, "sync_history", lambda kite, sym, interval="day", **kw: synced.append(sym) or 1)
    monkeypatch.setattr(ksync, "candles", lambda sym, interval="day", exchange="NSE": pd.DataFrame(
        {"date": pan.index, "close": pan[sym].to_numpy()}))
    with Session() as s:
        s.query(MarketSeries).delete()
        s.commit()
    out = market.sync(k, years=3, today=dt.date(2026, 12, 9))
    assert set(synced) == set(market.INDICES + market.SECTORS)               # every index, as daily candles
    assert out["CRUDEOIL"] > 500 and out["USDINR"] > 500
    assert all(c for _, c in k.calls)                                         # futures asked for continuous data
    assert {t for t, _ in k.calls} == {900000 + i * 10 for i in range(len(market.FUTURES))}   # the near month
    assert market.sync(k, years=3, today=dt.date(2026, 12, 9))["CRUDEOIL"] == 0   # incremental: nothing new
    p = market.panel(refresh=True)
    assert {"NIFTY 50", "INDIA VIX", "GOLD", "USDINR"} <= set(p.columns)
    assert p["GOLD"].iat[-1] == pytest.approx(pan["GOLD"].iat[-1])
    with Session() as s:
        s.query(MarketSeries).delete()
        s.commit()
    market._PANEL.clear()


def test_decision_inputs_include_context_and_missing_values_are_harmless(monkeypatch):
    pan = make_panel()
    close = stock_from(pan)
    monkeypatch.setattr(market, "asof", lambda sym, day, pan=None: market.stock_frame(close, pan_).loc[:pd.Timestamp(day) - pd.Timedelta(days=1)].iloc[-1].dropna().to_dict())
    pan_ = pan
    monkeypatch.setattr(market, "sentiment_asof", lambda sym, day: {"sent": 0.4, "news_n5": 1.0})
    feats = market.features("ITCO", dt.date(2026, 12, 9), {"fund_score": 72})
    assert feats["fund"] == 0.72 and feats["sent"] == 0.4 and not np.isnan(feats["sec_mom5"])
    assert set(market.FEATURES) <= set(feats) and set(market.FEATURES) <= set(decide.FEATURES)
    # the logistic model treats a missing input as average
    rng = np.random.default_rng(1)
    rows = []
    for i in range(400):
        f = {k: float(rng.normal()) for k in decide.FEATURES}
        if i % 2:
            f.update({k: float("nan") for k in market.FEATURES})
        rows.append((f, int(rng.uniform() < 0.4), dt.date(2025, 1, 1) + dt.timedelta(days=i)))
    m = decide.fit("swing", rows)
    p = decide.predict(m, {k: float("nan") for k in decide.FEATURES})
    assert 0 < p < 1 and len(m["features"]) == len(decide.FEATURES)


def test_a_context_group_stays_only_if_it_improves_unseen_forecasts():
    pytest.importorskip("lightgbm")
    from research_private import learn_ml
    rng = np.random.default_rng(5)
    n = 2400
    days = pd.bdate_range(end="2026-11-30", periods=750)
    df = pd.DataFrame({k: rng.normal(0, 1, n) * 0.2 + 0.5 for k in decide.FEATURES})
    df["sec_mom5"] = rng.normal(0, 0.03, n)                                  # the sector's move carries the edge
    df["y"] = (rng.uniform(0, 1, n) < 0.4 + 6 * df.sec_mom5.clip(-0.05, 0.05)).astype(int)
    for k in market.GROUPS["fund_news"]:
        df[k] = np.nan                                                        # no news / fundamentals yet
    df["day"] = rng.choice(days, n)
    df["source"] = np.where(rng.uniform(0, 1, n) < 0.4, "live", "lab")
    df = df.sort_values("day").reset_index(drop=True)
    feats, report = learn_ml.select_groups(df)
    assert report["sector"]["kept"] and "sec_mom5" in feats
    assert not report["fund_news"]["kept"] and report["fund_news"]["note"] == "no data yet"
    assert not report["commodity"]["kept"] and "cmd_push5" not in feats       # pure noise is left out
    assert feats[:13] == decide.BASE_FEATURES


def test_health_lists_every_feed_and_flags_missing_ones():
    market._PANEL.clear()
    rows = market.health()
    feeds = {r["feed"] for r in rows}
    assert "News sentiment (AI)" in feeds and "Market: NIFTY BANK" in feeds and "Market: CRUDEOIL" in feeds
    assert any(r["feed"].startswith(("News headlines", "Public data")) for r in rows)
    assert not next(r for r in rows if r["feed"] == "Market: CRUDEOIL")["ok"]          # nothing synced in tests


def test_sentiment_falls_back_to_word_list_and_records_why(monkeypatch, tmp_path):
    from research_private import llm, sentiment
    from research_private.kite import settings as ks
    monkeypatch.setattr(ks, "PRIVATE_DIR", tmp_path)

    class Broken(llm.Provider):
        def complete_json(self, system, user, max_tokens=2000):
            raise RuntimeError("401 invalid x-api-key")
    llm._OVERRIDE["broken"] = Broken("broken", "v1")
    items = [{"kind": "news", "id": 991, "text": "ACME profit jumps, strong growth", "candidates": ["ACME"],
              "published_at": dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc), "known": {"ACME"}}]
    seen = []

    def pending(provider_id, since, limit=200):
        seen.append(provider_id)
        return [dict(i) for i in items]
    monkeypatch.setattr(sentiment, "pending_items", pending)
    stored = []
    monkeypatch.setattr(sentiment, "score", lambda its, p: (sentiment.LAST_ERRORS.append("broken: RuntimeError: 401")
                                                           or 0) if p.id.startswith("broken") else stored.append(p.id) or 1)
    try:
        n = sentiment.run(provider_name="broken")
    finally:
        llm._OVERRIDE.pop("broken", None)
    st = sentiment.last_status()
    assert n == 1 and [x.split(":")[0] for x in stored] == ["lexicon"] and [x.split(":")[0] for x in seen] == ["broken", "lexicon"]
    assert st["provider"].startswith("lexicon") and "401" in st["note"] and st["with_stocks"] == 1
    sentiment.run(provider_name="nonesuch")                                   # not set up: says so
    assert "word-list" in sentiment.last_status()["note"]


def test_health_explains_missing_feeds(monkeypatch, tmp_path):
    from research_private.kite import settings as ks
    monkeypatch.setattr(ks, "PRIVATE_DIR", tmp_path)
    market._save_errors({"USDINR": "InputException: no CDS access"})
    market._PANEL.clear()
    rows = {r["feed"]: r for r in market.health()}
    assert "no CDS access" in rows["Market: USDINR"]["why"]
    assert rows["News sentiment (AI)"]["why"]
