"""Kamao Index: the owner's own index of ~30 stocks across sectors and sizes, built to beat NIFTY 50.

Owner decisions (Dec 2026): 30 stocks; full reselection monthly (last trading day), exit checks weekly (Friday);
score-weighted; Dhan orders only as a basket the owner previews and confirms in one tap. Paper always runs.

How a stock is scored (percentiles 0-100 across the liquid universe, point-in-time: closes up to that day only)
  momentum 40%   NSE's "normalised momentum score" idea: 6- and 12-month returns divided by 1-year volatility,
                 z-scored and averaged, but skipping the latest month (as MSCI does) to avoid short-term reversal
  quality  30%   ROE, ROCE, low debt/equity (not for lenders), operating cash flow / profit, profit growth, from
                 the companies' own exchange filings (exchange_fundamentals). Missing = neutral 50
  volume   15%   accumulation: 20-day vs 120-day traded value, and volume on up days vs down days (50 days)
  sector   15%   sector rotation: each sector's median 3- and 6-month strength vs the other sectors
Entry needs: enough liquidity, a year of history, price above its 200-day average, a positive 6-month return,
a sector outside the weakest two, and (where known) ROE >= 0, debt/equity <= 2 (non-lenders), cash flow >= 0,
promoter pledge <= 25% and news sentiment above -0.4.
A member leaves when it falls below its 200-day average AND 15% under its 3-month high, drops below rank 2 x N,
or fails the same quality / pledge / liquidity checks. Monthly, members within rank 1.5 x N stay (a buffer, as NSE
uses, to cut turnover and costs).
Sizes (SEBI / AMFI ranks by market cap, as rupee cut-offs editable in settings): large >= ₹1,00,000 cr,
mid >= ₹33,000 cr, small >= ₹5,000 cr, micro below. Default mix of the 30: 12 large, 9 mid, 6 small, 3 micro.
Market cap = shares (equity capital / face value from the filings) x price; without filings, liquidity rank.
Weights: proportional to the score, each between 1.5% and 6%, each sector at most 25%.
Market filter (momentum-crash protection): when NIFTY 50 is below its 200-day average and down over 6 months,
only 70% is invested and the rest stays in cash.
Trading band: a stock that stays in is only resized when its weight is more than 1 point off target (fewer,
larger orders; small drifts aren't worth the charges).
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import re
import secrets
import time

import numpy as np
import pandas as pd

log = logging.getLogger("kindex")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

DEFAULTS = {
    "w_momentum": 0.40, "w_quality": 0.30, "w_volume": 0.15, "w_sector": 0.15,
    "large_cr": 100000.0, "mid_cr": 33000.0, "small_cr": 5000.0,
    "mix": {"large": 12, "mid": 9, "small": 6, "micro": 3},
    "max_weight": 0.06, "min_weight": 0.015, "sector_cap": 0.25, "max_per_sector": 5,
    "min_value_cr": 2.0, "avoid_sectors": 2, "buffer": 1.5, "exit_rank": 2.0,
    "drawdown_exit": 0.15, "max_pledge": 25.0, "min_sentiment": -0.4,
    "market_filter": True, "defensive_invested": 0.70,
    "trade_band": 0.01,      # a kept stock is only traded when its weight is off by more than 1% of the index
}
BUCKETS = ("large", "mid", "small", "micro")
SLIP = 0.001                                         # per side, on top of Zerodha-schedule delivery charges

SECTORS = [   # (broad sector, keywords in the exchange's industry name), checked in this order
    ("Financials", ["bank", "financ", "nbfc", "insurance", "capital market", "asset management", "broking",
                    "lending", "credit", "exchange"]),
    ("IT", ["software", "information technology", "it enabled", "computer", "it services", "technology services"]),
    ("Healthcare", ["pharma", "drug", "hospital", "healthcare", "health care", "diagnostic", "medical", "biotech"]),
    ("Auto", ["auto", "tyre", "tire", "vehicle", "two wheeler", "tractor"]),
    ("FMCG", ["fmcg", "food", "beverage", "tobacco", "personal care", "household", "consumer staple", "dairy",
              "sugar", "tea", "edible oil"]),
    ("Consumer", ["retail", "apparel", "textile", "garment", "jewel", "footwear", "durable", "leisure", "hotel",
                  "restaurant", "media", "entertainment", "consumer", "education", "e-commerce"]),
    ("Metals", ["steel", "iron", "metal", "alumin", "mining", "copper", "zinc", "mineral", "coal"]),
    ("Energy", ["oil", "gas", "refiner", "petroleum", "petrochem", "lubricant"]),
    ("Power", ["power", "electricity", "utilit", "renewable", "solar", "wind"]),
    ("Chemicals", ["chemical", "fertili", "agro", "pesticide", "paint", "plastic", "polymer"]),
    ("Materials", ["cement", "building material", "glass", "ceramic", "paper", "packaging", "wood", "pipe"]),
    ("Realty", ["realty", "real estate", "housing", "property", "residential", "commercial projects"]),
    ("Capital Goods", ["capital goods", "engineering", "electrical equipment", "machinery", "defence", "aerospace",
                       "industrial", "cable", "equipment", "heavy electrical", "compressor", "bearing"]),
    ("Infrastructure", ["construction", "infrastructure", "infra", "road", "port", "airport"]),
    ("Telecom", ["telecom", "communication"]),
    ("Logistics", ["logistic", "shipping", "airline", "aviation", "transport", "railway", "courier"]),
]


def sector_of(industry: str | None) -> str:
    s = (industry or "").lower()
    for name, words in SECTORS:
        if any(w in s for w in words):
            return name
    return "Others"


def cfg(state_settings: dict | None = None) -> dict:
    out = {**DEFAULTS, **(state_settings or {})}
    out["mix"] = {**DEFAULTS["mix"], **((state_settings or {}).get("mix") or {})}
    return out


# ------------------------------------------------------------------ data
def company_facts(symbols: list[str]) -> pd.DataFrame:
    """industry, shares (crore), promoter pledge %, per symbol, from the members' site database (exchange data)."""
    out = pd.DataFrame(index=pd.Index(symbols, name="symbol"), columns=["industry", "shares_cr", "pledged"], dtype=object)
    try:
        from sqlalchemy import select
        from invplat.db import Company, Financial, Session as Pub, Shareholding
        with Pub() as s:
            comp = dict(s.execute(select(Company.nse_symbol, Company.isin).where(Company.nse_symbol.in_(symbols))).all())
            for sym, ind in s.execute(select(Company.nse_symbol, Company.industry).where(Company.nse_symbol.in_(symbols))):
                out.at[sym, "industry"] = ind
            isins = {v: k for k, v in comp.items()}
            rows = s.execute(select(Financial.isin, Financial.period_end, Financial.line_item, Financial.value)
                             .where(Financial.isin.in_(list(isins)),
                                    Financial.line_item.in_(("equity_capital", "face_value")))).all()
            last: dict = {}
            for isin, end, item, v in rows:
                if v and (isin, item) not in last or (v and end > last[(isin, item)][0]):
                    last[(isin, item)] = (end, v)
            for isin, sym in isins.items():
                cap, fv = last.get((isin, "equity_capital")), last.get((isin, "face_value"))
                if cap and fv and fv[1] > 0:
                    out.at[sym, "shares_cr"] = cap[1] / fv[1]
            for isin, q, pl in s.execute(select(Shareholding.isin, Shareholding.quarter_end, Shareholding.pledged)
                                         .where(Shareholding.isin.in_(list(isins))).order_by(Shareholding.quarter_end)):
                out.at[isins[isin], "pledged"] = pl
    except Exception as e:                                  # public DB not reachable (dev / tests): price-only
        log.info("company facts unavailable: %s", e)
    return out


def load_prices(symbols: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Daily close and volume matrices (dates x symbols) from the stored Kite candles."""
    from .kite.sync import candles
    closes, vols = {}, {}
    for sym in dict.fromkeys(symbols):
        try:
            c = candles(sym, "day")
        except KeyError:
            continue
        if len(c) >= 150:
            idx = pd.to_datetime(c.date).dt.normalize()
            closes[sym] = pd.Series(c.close.to_numpy(float), index=idx)
            vols[sym] = pd.Series(c.volume.to_numpy(float), index=idx)
    C, V = pd.DataFrame(closes), pd.DataFrame(vols)
    C = C[~C.index.duplicated(keep="last")].sort_index()
    V = V[~V.index.duplicated(keep="last")].reindex(C.index)
    return C, V


def bench_series(name: str = "NIFTY 50") -> pd.Series:
    from .kite.sync import candles
    try:
        c = candles(name, "day")
    except KeyError:
        return pd.Series(dtype=float)
    s = pd.Series(c.close.to_numpy(float), index=pd.to_datetime(c.date).dt.normalize())
    return s[~s.index.duplicated(keep="last")].sort_index()


def universe() -> list[str]:
    from . import scanner
    from .kite.store import IndexRebalance, Session, init_db
    from sqlalchemy import select
    init_db()
    syms = list(scanner.saved_universe())
    with Session() as s:
        last = s.scalars(select(IndexRebalance).order_by(IndexRebalance.made_at.desc()).limit(1)).first()
    if last:
        syms += [m["symbol"] for m in last.members]
    return list(dict.fromkeys(syms))


# ------------------------------------------------------------------ factors
class Factors:
    """Every price factor for every symbol and date, computed once (each row uses data up to that date only)."""

    def __init__(self, C: pd.DataFrame, V: pd.DataFrame):
        self.C, self.V = C, V
        R = C.pct_change(fill_method=None)
        vol = R.rolling(252, min_periods=200).std() * math.sqrt(252)
        self.m6 = (C.shift(21) / C.shift(147) - 1) / vol
        self.m12 = (C.shift(21) / C.shift(273) - 1) / vol
        self.r6 = C.shift(21) / C.shift(147) - 1
        TV = C * V
        self.liq = TV.rolling(20, min_periods=15).median()
        self.vt = TV.rolling(20, min_periods=15).mean() / TV.rolling(120, min_periods=90).mean()
        up = V.where(R > 0, 0.0).rolling(50, min_periods=40).sum()
        dn = V.where(R < 0, 0.0).rolling(50, min_periods=40).sum()
        self.ud = np.log((up + 1) / (dn + 1))
        self.sma200 = C.rolling(200, min_periods=180).mean()
        self.hi63 = C.rolling(63, min_periods=40).max()
        self.r3s = C / C.shift(63) - 1
        self.r6s = C / C.shift(126) - 1


def _z(x: pd.Series) -> pd.Series:
    sd = x.std()
    return (x - x.mean()) / sd if sd and sd > 0 else x * 0


def _pct(x: pd.Series) -> pd.Series:
    return x.rank(pct=True) * 100


def score_day(f: Factors, i: int, sectors: pd.Series, conf: dict, quality: pd.Series | None = None,
              min_value_cr: float | None = None) -> tuple[pd.DataFrame, list[dict]]:
    """Scores on row i of the price matrices. Returns (table per eligible-for-scoring symbol, sector table)."""
    row = lambda m: m.iloc[i]
    liq_min = (conf["min_value_cr"] if min_value_cr is None else min_value_cr) * 1e7
    ok = row(f.liq).ge(liq_min) & row(f.m12).notna() & row(f.m6).notna()
    t = pd.DataFrame({"close": row(f.C), "liq": row(f.liq), "r6": row(f.r6), "sma200": row(f.sma200),
                      "hi63": row(f.hi63), "m6": row(f.m6), "m12": row(f.m12), "vt": row(f.vt),
                      "ud": row(f.ud), "r3s": row(f.r3s), "r6s": row(f.r6s)})[ok]
    if t.empty:
        return t, []
    wz = 0.5 * _z(t.m6) + 0.5 * _z(t.m12)
    t["nms"] = np.where(wz >= 0, 1 + wz, 1 / (1 - wz))
    t["momentum"] = _pct(t.nms)
    t["volume"] = _pct(0.5 * _z(t.vt.fillna(t.vt.median())) + 0.5 * _z(t.ud.fillna(0)))
    t["sector"] = sectors.reindex(t.index).fillna("Others")
    t["_s3"], t["_s6"] = _pct(t.r3s.fillna(t.r3s.median())), _pct(t.r6s.fillna(t.r6s.median()))
    sec = t.groupby("sector").agg(n=("close", "size"), s3=("_s3", "median"), s6=("_s6", "median"))
    sec["strength"] = 0.5 * sec.s3 + 0.5 * sec.s6
    sec.loc[sec.n < 3, "strength"] = np.nan
    sec["rank_pct"] = sec.strength.rank(pct=True) * 100
    ranked = sec.dropna(subset=["strength"]).sort_values("strength", ascending=False)
    avoid = set(ranked.index[-conf["avoid_sectors"]:]) if conf["avoid_sectors"] and len(ranked) > 4 else set()
    top = set(ranked.index[: max(1, len(ranked) // 3)])
    t["sector_score"] = t.sector.map(sec.rank_pct).fillna(50.0)
    t["quality"] = (quality.reindex(t.index) if quality is not None else pd.Series(np.nan, index=t.index)).fillna(50.0)
    t["score"] = (conf["w_momentum"] * t.momentum + conf["w_quality"] * t.quality + conf["w_volume"] * t.volume
                  + conf["w_sector"] * t.sector_score)
    t["rank"] = t.score.rank(ascending=False, method="first").astype(int)
    t["avoid_sector"] = t.sector.isin(avoid)
    t["trend_ok"] = t.close > t.sma200
    t["exit_price"] = (t.close < t.sma200) & (t.close < t.hi63 * (1 - conf["drawdown_exit"]))
    table = [{"sector": k, "stocks": int(v.n), "strength": None if pd.isna(v.strength) else round(float(v.strength), 1),
              "status": "avoid" if k in avoid else ("overweight" if k in top else "neutral")}
             for k, v in sec.sort_values("strength", ascending=False).iterrows()]
    return t.drop(columns=["_s3", "_s6"]), table


def quality_scores(fund: dict[str, dict], sectors: pd.Series) -> tuple[pd.Series, pd.Series]:
    """(quality percentile, guard passed) from exchange-filing ratios; unknown = neutral and allowed."""
    if not fund:
        return pd.Series(dtype=float), pd.Series(dtype=bool)
    f = pd.DataFrame.from_dict(fund, orient="index")
    for c in ("roe", "roce", "debt_to_equity", "cfo_to_profit", "profit_growth_1y"):
        if c not in f:
            f[c] = np.nan
    lender = sectors.reindex(f.index).eq("Financials")
    parts = pd.DataFrame({
        "roe": _pct(f.roe.clip(-50, 60)), "roce": _pct(f.roce.clip(-50, 80)).where(~lender),
        "lev": _pct(-f.debt_to_equity.clip(0, 5)).where(~lender), "cfo": _pct(f.cfo_to_profit.clip(-2, 3)),
        "growth": _pct(f.profit_growth_1y.clip(-100, 200))})
    q = parts.mean(axis=1, skipna=True)
    guard = ~((f.roe < 0) | ((f.debt_to_equity > 2) & ~lender) | (f.cfo_to_profit < 0))
    return q, guard


def bucket_of(mcap_cr: float | None, liq_rank: int, conf: dict) -> str:
    if mcap_cr is None or not np.isfinite(mcap_cr):
        return "large" if liq_rank <= 100 else "mid" if liq_rank <= 250 else "small" if liq_rank <= 500 else "micro"
    return ("large" if mcap_cr >= conf["large_cr"] else "mid" if mcap_cr >= conf["mid_cr"]
            else "small" if mcap_cr >= conf["small_cr"] else "micro")


def select(t: pd.DataFrame, current: list[str], n: int, conf: dict, mode: str = "monthly",
           blocked: set[str] | None = None) -> tuple[list[str], dict]:
    """Pick n symbols. Members stay unless an exit rule fires (weekly) or they fall outside the buffer (monthly);
    the free places go to the best eligible stocks, filling each size bucket's quota and at most max_per_sector."""
    blocked = blocked or set()
    reasons: dict = {"removed": {}, "added": {}}
    exit_rank, buf = int(round(conf["exit_rank"] * n)), int(round(conf["buffer"] * n))
    keep = []
    for s in current:
        if s not in t.index:
            reasons["removed"][s] = "no longer liquid or no data"
        elif s in blocked:
            reasons["removed"][s] = "failed the quality, pledge or news check"
        elif bool(t.at[s, "exit_price"]):
            reasons["removed"][s] = f"below its 200-day average and {conf['drawdown_exit']:.0%}+ under its 3-month high"
        elif t.at[s, "rank"] > exit_rank:
            reasons["removed"][s] = f"rank {t.at[s, 'rank']} is beyond {exit_rank}"
        elif mode == "monthly" and t.at[s, "rank"] > buf:
            reasons["removed"][s] = f"rank {t.at[s, 'rank']} is outside the buffer ({buf})"
        else:
            keep.append(s)
    quota = dict(conf["mix"])
    total = sum(quota.values()) or n
    quota = {b: int(round(v * n / total)) for b, v in quota.items()}
    used = {b: 0 for b in BUCKETS}
    per_sector: dict[str, int] = {}
    for s in keep:
        used[t.at[s, "bucket"]] += 1
        per_sector[t.at[s, "sector"]] = per_sector.get(t.at[s, "sector"], 0) + 1
    eligible = t[t.trend_ok & (t.r6 > 0) & ~t.avoid_sector & ~t.index.isin(blocked) & ~t.index.isin(keep)]
    eligible = eligible.sort_values("score", ascending=False)
    picked = list(keep)
    for strict in (True, False):                       # second pass: a bucket that can't fill gives its places away
        for s, r in eligible.iterrows():
            if len(picked) >= n:
                break
            if s in picked or per_sector.get(r.sector, 0) >= conf["max_per_sector"]:
                continue
            if strict and used[r.bucket] >= quota.get(r.bucket, 0):
                continue
            picked.append(s)
            used[r.bucket] += 1
            per_sector[r.sector] = per_sector.get(r.sector, 0) + 1
            reasons["added"][s] = f"rank {r['rank']}, score {r.score:.0f} ({r.bucket}, {r.sector})"
    return picked, reasons


def weights(t: pd.DataFrame, picked: list[str], conf: dict) -> pd.Series:
    """Score-weighted, each stock within [min, max] and each sector at most sector_cap."""
    if not picked:
        return pd.Series(dtype=float)
    w = t.loc[picked, "score"].clip(lower=1.0)
    w = w / w.sum()
    sec = t.loc[picked, "sector"]
    lo, hi, cap = conf["min_weight"], conf["max_weight"], conf["sector_cap"]
    lo = min(lo, 1 / len(w))
    hi = max(hi, 1 / len(w))
    for _ in range(50):
        w = w.clip(lo, hi)
        for sname, ws in w.groupby(sec):
            if ws.sum() > cap + 1e-9:
                w.loc[ws.index] = ws * cap / ws.sum()
        w = w / w.sum()
        if w.max() <= hi + 1e-6 and w.min() >= lo - 1e-6 and all(w.groupby(sec).sum() <= cap + 1e-6):
            break
    return w


def market_invested(bench: pd.Series, day: pd.Timestamp, conf: dict) -> float:
    if not conf["market_filter"] or bench is None or bench.empty:
        return 1.0
    b = bench[bench.index <= day]
    if len(b) < 200:
        return 1.0
    weak = b.iat[-1] < b.iloc[-200:].mean() and len(b) > 126 and b.iat[-1] < b.iat[-127]
    return conf["defensive_invested"] if weak else 1.0


def mcaps(t: pd.DataFrame, facts: pd.DataFrame) -> pd.Series:
    sh = pd.to_numeric(facts.shares_cr.reindex(t.index), errors="coerce") if "shares_cr" in facts else None
    return t.close * sh if sh is not None else pd.Series(np.nan, index=t.index)


def attach_buckets(t: pd.DataFrame, facts: pd.DataFrame, conf: dict) -> pd.DataFrame:
    t = t.copy()
    t["mcap_cr"] = mcaps(t, facts)
    lr = t.liq.rank(ascending=False, method="first")
    t["bucket"] = [bucket_of(m if pd.notna(m) else None, int(r), conf) for m, r in zip(t.mcap_cr, lr)]
    return t


# ------------------------------------------------------------------ live proposal
def _state():
    from .kite.store import IndexState, Session, init_db
    init_db()
    with Session() as s:
        st = s.get(IndexState, 1)
        if not st:
            st = IndexState(id=1, settings={}, paper={})
            s.add(st)
            s.commit()
            st = s.get(IndexState, 1)
        return st


def state() -> dict:
    st = _state()
    return {"capital": st.capital, "size": st.size, "settings": cfg(st.settings), "paper": st.paper or {},
            "backtest": st.backtest, "updated_at": st.updated_at}


def update(**kw) -> None:
    from .kite.store import IndexState, Session
    _state()
    with Session() as s:
        st = s.get(IndexState, 1)
        for k, v in kw.items():
            if k == "settings":
                st.settings = {**(st.settings or {}), **v}
            else:
                setattr(st, k, v)
        st.updated_at = dt.datetime.now(dt.timezone.utc)
        s.commit()


def latest_rebalance():
    from sqlalchemy import select as sql
    from .kite.store import IndexRebalance, Session, init_db
    init_db()
    with Session() as s:
        return s.scalars(sql(IndexRebalance).order_by(IndexRebalance.made_at.desc()).limit(1)).first()


def propose(kind: str = "monthly", now: dt.datetime | None = None, prices=None, facts: pd.DataFrame | None = None,
            fund: dict | None = None, sentiment: dict | None = None, bench: pd.Series | None = None):
    """Score today, select, weight, and store a proposal (weekly: only when a member has to leave)."""
    from .kite.store import IndexRebalance, Session
    now = now or dt.datetime.now(dt.timezone.utc)
    st = state()
    conf, n = st["settings"], st["size"]
    last = latest_rebalance()
    current = [m["symbol"] for m in last.members] if last else []
    if prices is None:
        prices = load_prices(universe())
    C, V = prices
    if C.empty:
        raise RuntimeError("No daily candles yet: log in to Zerodha so the scan universe and history download")
    facts = company_facts(list(C.columns)) if facts is None else facts
    sectors = facts.industry.map(sector_of) if "industry" in facts else pd.Series(dtype=str)
    if fund is None:
        from . import exchange_fundamentals
        fund = exchange_fundamentals.for_symbols(list(C.columns))
    q, guard = quality_scores(fund or {}, sectors)
    if sentiment is None:
        try:
            from . import sentiment as sm
            lt = sm.latest(list(C.columns))
            sentiment = dict(zip(lt.symbol, lt.sent)) if len(lt) else {}
        except Exception:
            sentiment = {}
    f = Factors(C, V)
    t, sector_table = score_day(f, len(C) - 1, sectors, conf, q)
    if t.empty:
        raise RuntimeError("Not enough history to score: the index needs about 13 months of daily candles")
    t = attach_buckets(t, facts, conf)
    pledged = pd.to_numeric(facts.pledged.reindex(t.index), errors="coerce") if "pledged" in facts else None
    blocked = set(guard[~guard].index) & set(t.index)
    if pledged is not None:
        blocked |= set(pledged[pledged > conf["max_pledge"]].index)
    blocked |= {s for s, v in (sentiment or {}).items() if v is not None and v < conf["min_sentiment"] and s in t.index}
    picked, why = select(t, current, n, conf, kind if kind in ("monthly", "weekly") else "monthly", blocked)
    if kind == "weekly" and not why["removed"]:
        return None
    w = weights(t, picked, conf)
    bench = bench_series() if bench is None else bench
    inv = market_invested(bench, C.index[-1], conf)
    members = []
    for s in w.sort_values(ascending=False).index:
        r = t.loc[s]
        members.append({"symbol": s, "weight": round(float(w[s]), 4), "score": round(float(r.score), 1),
                        "momentum": round(float(r.momentum), 1), "quality": round(float(r.quality), 1),
                        "volume": round(float(r.volume), 1), "sector_score": round(float(r.sector_score), 1),
                        "rank": int(r["rank"]), "sector": r.sector, "bucket": r.bucket,
                        "mcap_cr": None if pd.isna(r.mcap_cr) else round(float(r.mcap_cr)),
                        "close": round(float(r.close), 2), "industry": facts.industry.get(s) if "industry" in facts else None,
                        "fundamentals": s in (fund or {}), "reason": why["added"].get(s, "kept")})
    with Session() as s:
        row = IndexRebalance(made_at=now, asof=C.index[-1].date(), kind=kind, members=members,
                             changes={"added": why["added"], "removed": why["removed"]}, sectors=sector_table,
                             invested=inv)
        s.add(row)
        s.commit()
        return s.get(IndexRebalance, row.id)


# ------------------------------------------------------------------ paper book
def one_side_cost(value: float) -> float:
    from . import costs
    return costs.round_trip(value, value, "CNC") / (2 * value) + SLIP if value > 0 else 0.0


def update_nav(day: dt.date | None = None, closes: dict | None = None, bench_close: float | None = None) -> dict:
    """Value the paper book at today's close; adopt a waiting proposal at this close (a day after it was made)."""
    from sqlalchemy import select as sql
    from .kite.store import IndexNav, IndexRebalance, Session
    day = day or dt.datetime.now(IST).date()
    st = state()
    paper = dict(st["paper"] or {})
    units, cash = dict(paper.get("units") or {}), float(paper.get("cash", 100.0))
    with Session() as s:
        waiting = s.scalars(sql(IndexRebalance).where(IndexRebalance.paper_on.is_(None), IndexRebalance.asof < day)
                            .order_by(IndexRebalance.made_at.desc()).limit(1)).first()
    syms = set(units) | ({m["symbol"] for m in waiting.members} if waiting else set())
    if closes is None:
        from .kite.sync import candles
        closes = {}
        for sym in syms:
            try:
                c = candles(sym, "day")
                c = c[pd.to_datetime(c.date).dt.date <= day]
                if len(c):
                    closes[sym] = float(c.close.iat[-1])
            except KeyError:
                pass
    nav = cash + sum(u * closes.get(sym, paper.get("last", {}).get(sym, 0.0)) for sym, u in units.items())
    if waiting:
        target = {m["symbol"]: m["weight"] * waiting.invested * nav for m in waiting.members if closes.get(m["symbol"])}
        now_val = {sym: u * closes.get(sym, 0.0) for sym, u in units.items()}
        for sym in list(target):
            if sym in now_val and abs(target[sym] - now_val[sym]) < st["settings"]["trade_band"] * nav:
                target[sym] = now_val[sym]
        traded = sum(abs(target.get(sym, 0.0) - now_val.get(sym, 0.0)) for sym in set(target) | set(now_val))
        nav -= traded * one_side_cost(st["capital"] / max(len(target), 1))
        units = {sym: v / closes[sym] for sym, v in target.items()}
        cash = nav - sum(target.values())
        with Session() as s:
            s.get(IndexRebalance, waiting.id).paper_on = day
            s.commit()
    if bench_close is None:
        b = bench_series()
        b = b[b.index.date <= day]
        bench_close = float(b.iat[-1]) if len(b) else None
    start_b = paper.get("bench_start") or bench_close
    paper.update(units=units, cash=cash, last={**paper.get("last", {}), **closes}, bench_start=start_b,
                 start=paper.get("start") or day.isoformat())
    update(paper=paper)
    bench_val = 100 * bench_close / start_b if bench_close and start_b else None
    with Session() as s:
        row = s.scalar(sql(IndexNav).where(IndexNav.day == day)) or IndexNav(day=day)
        row.nav, row.bench = round(nav, 4), None if bench_val is None else round(bench_val, 4)
        s.add(row)
        s.commit()
    return {"day": day.isoformat(), "nav": nav, "bench": bench_val, "adopted": waiting.id if waiting else None}


def is_month_end(day: dt.date) -> bool:
    nxt = day + dt.timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += dt.timedelta(days=1)
    return nxt.month != day.month


# ------------------------------------------------------------------ backtest
def backtest(C: pd.DataFrame, V: pd.DataFrame, bench: pd.Series, sectors: pd.Series, facts: pd.DataFrame,
             conf: dict, n: int = 30, variant: str = "full") -> dict:
    """Monthly reselection + weekly exits on stored candles; trades at the NEXT day's close, with delivery charges
    and slippage. Price factors only (quality = neutral: past filings aren't point-in-time here)."""
    conf = dict(conf)
    if variant == "no_rotation":
        conf.update(w_sector=0.0, avoid_sectors=0)
    if variant == "no_filter":
        conf.update(market_filter=False)
    f = Factors(C, V)
    dates = C.index
    start = next((i for i in range(len(dates)) if f.m12.iloc[i].notna().sum() >= max(30, n)), None)
    if start is None or len(dates) - start < 60:
        return {"error": "not enough history (needs ~13 months of warm-up plus at least 3 months to test)"}
    nav, cash, units, members = 1.0, 1.0, {}, []
    pending = None
    out_nav, turnover, trades = [], 0.0, 0
    for i in range(start, len(dates)):
        day = dates[i]
        px = C.iloc[i]
        value = cash + sum(u * (px[s] if pd.notna(px[s]) else 0.0) for s, u in units.items())
        if pending is not None:
            target = {s: w * pending[1] * value for s, w in pending[0].items() if pd.notna(px.get(s))}
            cur = {s: u * px[s] for s, u in units.items() if pd.notna(px[s])}
            for s_ in list(target):                        # inside the band: leave it as it is
                if s_ in cur and abs(target[s_] - cur[s_]) < conf["trade_band"] * value:
                    target[s_] = cur[s_]
            traded = sum(abs(target.get(s, 0) - cur.get(s, 0)) for s in set(target) | set(cur))
            value -= traded * one_side_cost(500000 / max(len(target), 1))
            turnover += traded / max(value, 1e-9)
            trades += sum(1 for s in set(target) | set(cur) if abs(target.get(s, 0) - cur.get(s, 0)) > 1e-9)
            units = {s: v / px[s] for s, v in target.items()}
            cash = value - sum(target.values())
            pending = None
        out_nav.append((day, value))
        week_end = i + 1 < len(dates) and dates[i + 1].isocalendar()[1] != day.isocalendar()[1]
        month_end = i + 1 < len(dates) and dates[i + 1].month != day.month
        if not (month_end or (week_end and members)):
            continue
        t, _ = score_day(f, i, sectors, conf)
        if t.empty:
            continue
        t = attach_buckets(t, facts, conf)
        mode = "monthly" if month_end or not members else "weekly"
        picked, why = select(t, members, n, conf, mode)
        if mode == "weekly" and not why["removed"]:
            continue
        members = picked
        pending = (weights(t, picked, conf).to_dict(), market_invested(bench, day, conf))
    s = pd.Series({d: v for d, v in out_nav})
    years = max((s.index[-1] - s.index[0]).days / 365.25, 1e-9)
    b = bench.reindex(s.index).ffill() if bench is not None and len(bench) else None
    ew = (C.loc[s.index].pct_change(fill_method=None).where(f.liq.loc[s.index] >= conf["min_value_cr"] * 1e7)
          .mean(axis=1).fillna(0) + 1).cumprod()
    return {"variant": variant, "start": str(s.index[0].date()), "end": str(s.index[-1].date()), "years": round(years, 2),
            **_metrics(s, b), "turnover_per_year": round(float(turnover / years), 2), "trades": int(trades),
            "benchmark": _metrics(b, None) if b is not None and b.notna().any() else None,
            "equal_weight_universe": _metrics(ew, None),
            "curve": [{"d": str(d.date()), "nav": round(float(v / s.iat[0] * 100), 2),
                       "bench": None if b is None or pd.isna(b.get(d)) else round(float(b[d] / b.dropna().iat[0] * 100), 2)}
                      for d, v in s.iloc[::5].items()]}


def _metrics(s: pd.Series | None, b: pd.Series | None) -> dict:
    if s is None:
        return {}
    s = s.dropna()
    if len(s) < 2:
        return {}
    years = max((s.index[-1] - s.index[0]).days / 365.25, 1e-9)
    r = s.pct_change().dropna()
    dd = (s / s.cummax() - 1).min()
    out = {"cagr": round(float((s.iat[-1] / s.iat[0]) ** (1 / years) - 1), 4),
           "volatility": round(float(r.std() * math.sqrt(252)), 4), "max_drawdown": round(float(dd), 4),
           "sharpe": round(float((r.mean() * 252 - 0.065) / (r.std() * math.sqrt(252))), 2) if r.std() > 0 else None}
    if b is not None:
        bm = b.dropna().resample("ME").last().pct_change().dropna()
        sm = s.resample("ME").last().pct_change().dropna()
        both = pd.concat([sm, bm], axis=1, join="inner").dropna()
        if len(both):
            out["months_beating_benchmark"] = round(float((both.iloc[:, 0] > both.iloc[:, 1]).mean()), 2)
    return out


def run_backtest(n: int | None = None) -> dict:
    st = state()
    n = n or st["size"]
    C, V = load_prices(universe())
    facts = company_facts(list(C.columns))
    sectors = facts.industry.map(sector_of) if "industry" in facts else pd.Series(dtype=str)
    bench = bench_series()
    res = {v: backtest(C, V, bench, sectors, facts, st["settings"], n, v) for v in ("full", "no_rotation", "no_filter")}
    res["note"] = ("Price factors only (momentum, volume, sector rotation, market filter): quality is left neutral "
                   "because past filings aren't stored point-in-time. Today's liquid stocks only, so delisted losers "
                   "are missing (survivorship bias flatters the result). Charges: Zerodha delivery schedule + 0.1% "
                   "slippage per side; trades at the next day's close.")
    res["at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    update(backtest=res)
    return res


# ------------------------------------------------------------------ history backfill (needs a Kite session)
def backfill(kite, symbols: list[str], days: int = 1080) -> int:
    """Daily candles back to `days` ago for the index universe (the scan keeps ~2 years; the backtest wants 3)."""
    from sqlalchemy import func, select as sql
    from .kite.store import Candle, Session
    from .kite.sync import sync_history, token_for
    start = dt.date.today() - dt.timedelta(days=days)
    n = 0
    for sym in symbols:
        try:
            tok = token_for(sym)
        except KeyError:
            continue
        with Session() as s:
            first = s.scalar(sql(func.min(Candle.ts)).where(Candle.instrument_token == tok, Candle.interval == "day"))
        try:
            if first is None:
                n += sync_history(kite, sym, "day", start=start)
            elif first.date() > start + dt.timedelta(days=7):
                rows = kite.historical_data(tok, start, first.date() - dt.timedelta(days=1), "day")
                with Session() as s:
                    for r in rows:
                        ts = pd.Timestamp(r["date"]).tz_localize(None).to_pydatetime() if pd.Timestamp(r["date"]).tzinfo \
                            else pd.Timestamp(r["date"]).to_pydatetime()
                        s.add(Candle(instrument_token=tok, interval="day", ts=ts, open=r["open"], high=r["high"],
                                     low=r["low"], close=r["close"], volume=r.get("volume", 0)))
                        n += 1
                    s.commit()
        except Exception as e:
            log.info("backfill %s: %s", sym, e)
        time.sleep(0.35)                                   # Kite: 3 history calls a second
    return n


# ------------------------------------------------------------------ Dhan basket (preview -> one-tap confirm)
BASKET_TTL_S = 300
_BASKETS: dict[str, dict] = {}


class BasketRefused(Exception):
    pass


def _tick(p: float) -> float:
    return round(round(p / 0.05) * 0.05, 2)


def plan(target: list[dict], capital: float, invested: float, book: dict[str, int], held: dict[str, int],
         ltp: dict[str, float], band: float = 0.0) -> list[dict]:
    """Orders that move the index's own Dhan book to the target. Sells first (never more than the book or what
    Dhan shows held), then buys. Quantities round down; a stock whose price exceeds its slice is skipped."""
    want = {}
    for m in target:
        p = ltp.get(m["symbol"])
        if p and p > 0:
            want[m["symbol"]] = int(capital * invested * m["weight"] // p)
    orders = []
    for sym in sorted(set(book) | set(want)):
        have, need, p = int(book.get(sym, 0)), int(want.get(sym, 0)), ltp.get(sym)
        if not p:
            continue
        if have and need and abs(need - have) * p < band * capital:      # a kept stock inside the band
            continue
        if need < have:
            q = min(have - need, int(held.get(sym, 0)))
            if q > 0:
                orders.append({"symbol": sym, "side": "SELL", "qty": q, "price": _tick(p * 0.995), "ltp": p})
        elif need > have:
            orders.append({"symbol": sym, "side": "BUY", "qty": need - have, "price": _tick(p * 1.005), "ltp": p})
    return sorted(orders, key=lambda o: (o["side"] != "SELL", -o["qty"] * o["price"]))


def _book() -> dict[str, int]:
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding, Session, init_db
    init_db()
    with Session() as s:
        return {h.symbol: h.qty for h in s.scalars(sql(IndexHolding)) if h.qty}


def preview_basket(user_id: int, dhan_client=None, now: dt.datetime | None = None) -> dict:
    """Checks every order with the same risk rules as a manual order; sends nothing."""
    from . import trading
    from .trading import Ticket
    last = latest_rebalance()
    if not last:
        raise BasketRefused("No index yet: build the first one on this page")
    try:
        acct = trading._account_for(user_id, "dhan")
    except trading.TradeRefused as e:
        raise BasketRefused(f"{e}: link it in Family & limits") from e
    if not trading.orders_allowed("dhan"):
        raise BasketRefused("Dhan trading is switched off on this server (DHAN_ALLOW_ORDERS=0)")
    if not acct.trading_enabled:
        raise BasketRefused("Trading isn't enabled for your Dhan account yet (Family & limits)")
    try:
        k = dhan_client or trading.client("dhan", acct.id)
    except Exception as e:
        raise BasketRefused(str(e)) from e
    st = state()
    syms = sorted({m["symbol"] for m in last.members} | set(_book()))
    try:
        q = k.quote([f"NSE:{s}" for s in syms])
    except Exception as e:
        raise BasketRefused(f"No prices from Zerodha ({e}). Log in for market data on Home") from e
    ltp = {key.split(":", 1)[1]: float(v.get("last_price") or 0) for key, v in q.items()}
    held = {h["tradingsymbol"]: int(h["quantity"]) for h in k.holdings()}
    try:
        equity = float(k.margins().get("equity", {}).get("net", 0) or 0)
    except Exception as e:
        raise BasketRefused(f"Dhan didn't return your funds ({e}); log in to Dhan again from Home") from e
    orders = plan(last.members, st["capital"], last.invested, _book(), held, ltp, st["settings"]["trade_band"])
    buy_value = sum(o["qty"] * o["price"] for o in orders if o["side"] == "BUY")
    sell_value = sum(o["qty"] * o["price"] for o in orders if o["side"] == "SELL")
    problems = []
    if buy_value > equity + sell_value * 0.8:
        problems.append(f"Buys need ₹{buy_value:,.0f}; available ₹{equity:,.0f} + about 80% of today's sales")
    if trading._orders_today(acct.id, "dhan") + len(orders) > acct.max_orders_per_day:
        problems.append(f"{len(orders)} orders would pass your daily limit of {acct.max_orders_per_day} "
                        "(raise it in Family & limits, or rebalance over two days)")
    for o in orders:
        t = Ticket(symbol=o["symbol"], side=o["side"], qty=o["qty"], order_type="LIMIT", price=o["price"],
                   product="CNC", source=f"index:{last.id}")
        quote = q.get(f"NSE:{o['symbol']}", {})
        o["problems"] = [p for p in trading.risk_problems(t, acct, quote, equity, now, held=held.get(o["symbol"], 0))
                         if not p.startswith("Daily order limit")]
    token = None
    if orders and not problems and not any(o["problems"] for o in orders):
        token = secrets.token_urlsafe(24)
        _BASKETS[token] = {"user_id": user_id, "account_id": acct.id, "rebalance_id": last.id, "orders": orders,
                           "exp": time.time() + BASKET_TTL_S,
                           "variety": "regular" if trading.market_open(now) else "amo"}
    trading._audit(user_id, acct.id, "preview", {"basket": last.id, "orders": len(orders)},
                   {"problems": problems}, f"index:{last.id}", "dhan")
    return {"orders": orders, "problems": problems, "equity": equity, "buy_value": buy_value, "sell_value": sell_value,
            "token": token, "rebalance": last.id, "capital": st["capital"], "invested": last.invested,
            "variety": "regular" if trading.market_open(now) else "amo"}


def confirm_basket(user_id: int, token: str, dhan_client=None) -> dict:
    """Place the previewed basket (single-use token, same person, 5 minutes). Sells first, under 5 orders/second."""
    from .kite.store import DhanAccount, IndexOrder, IndexRebalance, Session
    from . import trading
    b = _BASKETS.pop(token, None)
    if not b or b["user_id"] != user_id or b["exp"] < time.time():
        raise BasketRefused("This basket expired or isn't yours: preview it again")
    with Session() as s:
        live = s.get(DhanAccount, b["account_id"])
    if not trading.orders_allowed("dhan") or not live or not live.trading_enabled:
        raise BasketRefused("Trading was switched off after the preview; nothing was sent")
    k = dhan_client or trading.client("dhan", b["account_id"], allow_orders=True)
    placed, failed = 0, 0
    for o in b["orders"]:
        params = dict(variety=b["variety"], exchange="NSE", tradingsymbol=o["symbol"], transaction_type=o["side"],
                      quantity=o["qty"], product="CNC", order_type="LIMIT", price=o["price"], validity="DAY",
                      tag="kamao-index")
        row = IndexOrder(rebalance_id=b["rebalance_id"], placed_at=dt.datetime.now(dt.timezone.utc), symbol=o["symbol"],
                         side=o["side"], qty=o["qty"], price=o["price"])
        try:
            row.order_id = str(k.place_order(**params))
            placed += 1
            trading._audit(user_id, b["account_id"], "place", params, {"order_id": row.order_id},
                           f"index:{b['rebalance_id']}", "dhan")
        except Exception as e:
            row.status, row.note = "ERROR", str(e)[:300]
            failed += 1
            trading._audit(user_id, b["account_id"], "error", params, {"error": str(e)}, f"index:{b['rebalance_id']}", "dhan")
        with Session() as s:
            s.add(row)
            s.commit()
        time.sleep(0.2)
    with Session() as s:
        s.get(IndexRebalance, b["rebalance_id"]).basket_at = dt.datetime.now(dt.timezone.utc)
        s.commit()
    return {"placed": placed, "failed": failed}


def poll_orders(dhan_client=None, owner_id: int | None = None) -> int:
    """Book fills into the index's own holdings (every few minutes in market hours)."""
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding, IndexOrder, Session
    from . import dhan, trading
    with Session() as s:
        open_ = list(s.scalars(sql(IndexOrder).where(IndexOrder.booked.is_(False), IndexOrder.order_id.is_not(None),
                                                     IndexOrder.status.in_(("OPEN", "PARTIAL")))))
    if not open_:
        return 0
    k = dhan_client
    if k is None:
        acct = dhan.account_for(owner_id) if owner_id else None
        if not acct:
            return 0
        k = trading.client("dhan", acct.id)
    n = 0
    for o in open_:
        state_, filled = trading._order_state(k, o.order_id)
        with Session() as s:
            row = s.get(IndexOrder, o.id)
            if state_ == "COMPLETE" or state_ in ("REJECTED", "CANCELLED"):
                row.status, row.filled = state_, filled or (row.qty if state_ == "COMPLETE" else filled)
                if row.filled:
                    h = s.scalar(sql(IndexHolding).where(IndexHolding.symbol == row.symbol)) or IndexHolding(symbol=row.symbol, qty=0, avg_price=0.0)
                    if row.side == "BUY":
                        cost = h.avg_price * h.qty + (row.price or 0) * row.filled
                        h.qty += row.filled
                        h.avg_price = cost / h.qty if h.qty else 0.0
                    else:
                        h.qty = max(0, h.qty - row.filled)
                    s.add(h)
                row.booked = True
                n += 1
            s.commit()
    return n


def summary() -> dict:
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding, IndexNav, IndexOrder, IndexRebalance, Session, init_db
    init_db()
    st = state()
    with Session() as s:
        rebs = list(s.scalars(sql(IndexRebalance).order_by(IndexRebalance.made_at.desc()).limit(12)))
        navs = list(s.scalars(sql(IndexNav).order_by(IndexNav.day)))
        book = list(s.scalars(sql(IndexHolding).where(IndexHolding.qty > 0)))
        orders = list(s.scalars(sql(IndexOrder).order_by(IndexOrder.placed_at.desc()).limit(40)))
    cur = rebs[0] if rebs else None
    by = lambda key: (pd.DataFrame(cur.members).groupby(key).weight.sum().sort_values(ascending=False).round(4).to_dict()
                      if cur and cur.members else {})
    return {"state": st, "current": cur, "history": rebs, "nav": navs, "book": book, "orders": orders,
            "by_sector": by("sector"), "by_bucket": by("bucket")}
