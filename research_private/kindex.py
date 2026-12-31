"""Kamao Index: the owner's own index of ~30 stocks across sectors and sizes, built to beat NIFTY 50.

Owner decisions (Dec 2026): 30 stocks; full reselection monthly (last trading day), exit checks weekly (Friday);
score-weighted; Dhan orders only as a basket the owner previews and confirms in one tap. Paper always runs.

Fundamentals first (owner decision, 30 Dec 2026, after momentum picks lost 40% on successive lower circuits):
  1. Entry gate. A stock enters only with complete, recent fundamentals that pass every minimum: ROE and ROCE >= 12%,
     debt/equity <= 1, positive operating cash flow, two profitable years, promoter pledge <= 5% (lenders: ROE, profit
     and pledge only). Missing data is a "no", never neutral. Sources: exchange filings, else the owner's Screener
     export / browser capture (at most 120 days old). Fewer than N passing stocks means fewer stocks and more cash.
  2. Score (percentiles 0-100): quality 45% (ROE, ROCE, low debt, cash flow / profit, profit growth), value 20%
     (earnings yield, against the market and its own sector), momentum 20% (6- and 12-month return over volatility,
     skipping the latest month), sector rotation 10%, volume 5%.
  3. Price checks for entry: liquid, a year of history, above the 200-day average, positive 6-month return, not in the
     two weakest sectors, less than 25% above the 50-day average, within 15% of the 3-month high, news above -0.4.
Crash exits, checked every day whatever the rank: 15% under cost, 20% under the 3-month high, or a close at the lower
circuit. The stock can't come back for 60 days. A fall that matches a split / bonus ratio is flagged, not sold.
A member also leaves when it is below its 200-day average and 15% under its 3-month high, drops below rank 2 x N, or
fails a severe check (loss, debt/equity over 2, negative cash flow, pledge over 25%); at the monthly rebuild also when
it fails an entry minimum. Members with missing data are kept but flagged and never topped up.
Only companies are scored: ETFs, liquid / debt funds and index trackers are left out.
Sizes (SEBI / AMFI ranks by market cap, as rupee cut-offs editable in settings): large >= ₹1,00,000 cr,
mid >= ₹33,000 cr, small >= ₹5,000 cr, micro below. Default mix of the 30: 12 large, 9 mid, 6 small, 3 micro.
Market cap = shares (equity capital / face value from the filings) x price; without filings, liquidity rank.
Weights: proportional to the score, each between 1.5% and 6% (micro caps at most 2%), each sector at most 25%. What
the caps leave over stays in cash.
Market filter (momentum-crash protection): when NIFTY 50 is below its 200-day average and down over 6 months,
only 70% is invested and the rest stays in cash.
Risk desk (riskdesk.py): weights are cut, never raised, until a bad day costs at most 3%, stocks that move together add
up to at most 25%, the three largest locked at their lower circuits would cost at most 8%, and each can be sold in a day.
A possible trap (crowding.py, 50+ of 100) can't enter; one already held stays, with a warning.
Trading band: a stock that stays in is only resized when its weight is more than 1 point off target (fewer,
larger orders; small drifts aren't worth the charges).
Daily (owner decision, Dec 2026): every stock is scored after each close; exit rules and profit booking run daily,
the full rebuild stays monthly. Profit booking: a stock that has grown to 1.5x its target weight is trimmed back to
target, and one 25%+ above its 50-day average has a third booked (once per rebuild); the cash waits for the next
rebuild. Tracked against NIFTY 50, NIFTY 500, SENSEX and BSE 500.
Execution (owner decision, Dec 2026): a confirmed basket is worked in blocks of about ₹15,000 at 09:45, 11:15,
13:00 and 14:50: early blocks bid a little below the market (sell a little above), the last one crosses to finish.
Buys never above 1.5% over the price at confirmation; rebalance / profit sells never below 1.5% under it; exit
sells have no floor but are always priced inside the day's circuit band; a stock locked at its lower circuit gets one
order at the circuit price from the open, to keep its place in the queue. A stock already held is never topped up when
it is 10%+ under cost. Dhan buys are off until the owner switches them on (live_buys); sells always work. Unfilled blocks roll into the next; whatever is left at the close is cancelled, not chased.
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
    "w_quality": 0.45, "w_value": 0.20, "w_momentum": 0.20, "w_sector": 0.10, "w_volume": 0.05,
    "live_buys": False,      # real Dhan buys: off until the owner switches them on (sells always work)
    "fund_gate": True, "min_roe": 12.0, "min_roce": 12.0, "max_de": 1.0, "entry_pledge": 5.0,
    "stop_cost": 0.15, "stop_peak": 0.20, "ban_days": 60,      # crash exits, whatever the rank
    "entry_stretch": 1.25, "entry_peak": 0.15, "micro_max": 0.02, "no_add_loss": 0.10,
    "large_cr": 100000.0, "mid_cr": 33000.0, "small_cr": 5000.0,
    "mix": {"large": 12, "mid": 9, "small": 6, "micro": 3},
    "max_weight": 0.06, "min_weight": 0.015, "sector_cap": 0.25, "max_per_sector": 5,
    "min_value_cr": 2.0, "avoid_sectors": 2, "buffer": 1.5, "exit_rank": 2.0,
    "drawdown_exit": 0.15, "max_pledge": 25.0, "min_sentiment": -0.4,
    "market_filter": True, "defensive_invested": 0.70,
    "trade_band": 0.01,      # a kept stock is only traded when its weight is off by more than 1% of the index
    "exit_check": "daily",   # exit rules and profit booking checked after every close (rebuild stays monthly)
    "profit_over": 0.5,      # profit booking: a stock grown 50% above its target weight is trimmed back to target
    "stretch": 1.25,         # profit booking: 25%+ above its 50-day average -> book a third (once per rebuild)
    "book_fraction": 1 / 3,
    "block_times": ["09:45", "11:15", "13:00", "14:50"],   # orders are worked in blocks at these times (IST)
    "block_value": 15000.0,  # about this many rupees per block (1-4 blocks per stock)
    "buy_cap": 0.015,        # never pay more than 1.5% above the price at confirmation
    "sell_floor": 0.015,     # profit-booking / rebalance sells never below 1.5% under it (exits have no floor)
    "risk_desk": True, "risk_bad_day": 0.03,    # riskdesk.py: a bad day (worst 1 in 40) may cost at most 3% of the index
    "min_vol": 0.12,         # a stock moving less than 12% a year is a fund-like instrument, not a company
}
RULES = "fundamentals-1"
CRASH = "crash exit: "
BENCHES = [("NIFTY 50", "NSE", "NIFTY 50"), ("NIFTY 500", "NSE", "NIFTY 500"), ("SENSEX", "BSE", "SENSEX"),
           ("BSE 500", "BSE", "BSE500")]                     # (shown as, exchange, Kite trading symbol)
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


_LENDER_NAME = re.compile(r"\b(bank|finance|financial|insurance|fincorp|finserv|finvest|housing finance)\b", re.I)


def sector_of(industry) -> str:
    """Broad sector from the exchange's industry name; anything that isn't a name (missing, NaN) is "Others"."""
    s = industry.lower() if isinstance(industry, str) else ""
    for name, words in SECTORS:
        if any(w in s for w in words):
            return name
    return "Others"


def cfg(state_settings: dict | None = None) -> dict:
    saved = dict(state_settings or {})
    if saved.get("rules") != RULES:      # score weights saved for the old momentum-first rules don't carry over
        saved = {k: v for k, v in saved.items() if not k.startswith("w_")}
    out = {**DEFAULTS, **saved}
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
            for sym, ind, name in s.execute(select(Company.nse_symbol, Company.industry, Company.name)
                                            .where(Company.nse_symbol.in_(symbols))):
                out.at[sym, "industry"] = ind or ("Financial Services" if _LENDER_NAME.search(name or "") else None)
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


def load_lows(symbols: list[str], index: pd.DatetimeIndex) -> pd.DataFrame:
    from .kite.sync import candles
    lows = {}
    for sym in symbols:
        try:
            c = candles(sym, "day")
        except KeyError:
            continue
        x = pd.Series(c.low.to_numpy(float), index=pd.to_datetime(c.date).dt.normalize())
        lows[sym] = x[~x.index.duplicated(keep="last")]
    return pd.DataFrame(lows).reindex(index)


def circuit_closes(C: pd.DataFrame, L: pd.DataFrame | None) -> pd.DataFrame:
    """True where a stock closed at its lower circuit: down one of the exchange's bands and at the day's low."""
    if L is None or L.empty:
        return pd.DataFrame(False, index=C.index, columns=C.columns)
    R, L = C.pct_change(fill_method=None), L.reindex(index=C.index, columns=C.columns)
    band = pd.DataFrame(False, index=C.index, columns=C.columns)
    for b in (0.05, 0.10, 0.20):
        band |= (R + b).abs() <= 0.0025
    return band & (C <= L * 1.0005)


_SPLITS = (2 / 3, 1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 10)


def looks_like_split(c: pd.Series) -> bool:
    """A one-day fall in the last three months that matches a split / bonus ratio (stored candles may be unadjusted)."""
    q = (c / c.shift(1)).tail(63).dropna()
    return bool(any(((q / x - 1).abs() <= 0.03).any() for x in _SPLITS))


def crash_exits(C: pd.DataFrame, i: int, symbols, entry: dict[str, float], conf: dict,
                locked: pd.DataFrame | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """({symbol: why it must leave now}, {symbol: why the fall needs a manual look}) on row i."""
    out, check = {}, {}
    for s_ in symbols:
        if s_ not in C.columns:
            continue
        c = C[s_].iloc[max(0, i - 63):i + 1].dropna()
        if c.empty:
            continue
        px, hi, cost = float(c.iat[-1]), float(c.tail(63).max()), entry.get(s_)
        why = None
        if locked is not None and s_ in locked.columns and bool(locked[s_].iat[i]):
            why = "closed at its lower circuit"
        elif cost and px <= cost * (1 - conf["stop_cost"]):
            why = f"{px / cost - 1:.0%} against cost ₹{cost:,.2f}"
        elif px <= hi * (1 - conf["stop_peak"]):
            why = f"{px / hi - 1:.0%} from its 3-month high"
        if why and looks_like_split(c):
            check[s_] = f"{why}, but the fall matches a split or bonus: check it by hand"
        elif why:
            out[s_] = CRASH + why
    return out, check


def bench_series(name: str = "NIFTY 50", exchange: str = "NSE") -> pd.Series:
    from .kite.sync import candles
    try:
        c = candles(name, "day", exchange)
    except KeyError:
        return pd.Series(dtype=float)
    s = pd.Series(c.close.to_numpy(float), index=pd.to_datetime(c.date).dt.normalize())
    return s[~s.index.duplicated(keep="last")].sort_index()


def benches() -> dict[str, pd.Series]:
    return {label: bench_series(sym, ex) for label, ex, sym in BENCHES}


def sync_benchmarks(kite, years: int = 3) -> dict[str, int]:
    """Daily candles for the NSE and BSE indices the Kamao Index is tracked against."""
    from .kite.sync import sync_history
    out = {}
    for label, ex, sym in BENCHES:
        try:
            out[label] = sync_history(kite, sym, "day", exchange=ex, start=dt.date.today() - dt.timedelta(days=365 * years))
        except Exception as e:
            log.info("benchmark %s: %s", label, e)
            out[label] = -1
    return out


_FUND_NAME = re.compile(r"\bETF\b|BEES|\bFUND\b|\bINDEX\b|LIQUID|\bGILT\b|\bBOND\b|\bSDL\b|MONEY MARKET|OVERNIGHT")
NOT_A_COMPANY = re.compile(r"^\d+(GS|G[A-Z]|[A-Z]{2})\d+|^SGB|-(GB|GS|SG|IV|RR|N\d|[A-Z]\d)$|^(GOLD|SILVER)\d*$|^[A-Z]*BBETF")   # bonds, trusts
_FUND_SYMBOL = re.compile(r"(BEES|ETF|IETF|LIQUID|GILT)$|^(LIQUID|GOLD|SILVER)(BEES|ETF|CASE|IETF|ADD)|CASE$")


def equities_only(symbols: list[str]) -> list[str]:
    """Companies only: ETFs, liquid / debt funds and index trackers are dropped. A symbol must be in the exchange's
    company list (when it's loaded) and its Kite name must not read like a fund. Liquid ETFs barely move, so their
    risk-adjusted momentum looks enormous; without this filter they fill the index."""
    from sqlalchemy import select as sql
    from .kite.store import Instrument, Session
    with Session() as s:
        names = dict(s.execute(sql(Instrument.tradingsymbol, Instrument.name)
                               .where(Instrument.exchange == "NSE", Instrument.tradingsymbol.in_(symbols))).all())
    companies: set[str] = set()
    try:
        from invplat.db import Company, Session as Pub
        with Pub() as s:
            companies = {x for (x,) in s.execute(sql(Company.nse_symbol).where(Company.nse_symbol.is_not(None)))}
    except Exception as e:
        log.info("company list unavailable: %s", e)
    use_list = len(companies) >= 500
    out = []
    for sym in symbols:
        if _FUND_SYMBOL.search(sym) or _FUND_NAME.search((names.get(sym) or "").upper()):
            continue
        if use_list and sym not in companies:
            continue
        out.append(sym)
    return out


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
    return equities_only(list(dict.fromkeys(syms)))


# ------------------------------------------------------------------ factors
class Factors:
    """Every price factor for every symbol and date, computed once (each row uses data up to that date only)."""

    def __init__(self, C: pd.DataFrame, V: pd.DataFrame):
        self.C, self.V = C, V
        R = C.pct_change(fill_method=None)
        vol = R.rolling(252, min_periods=200).std() * math.sqrt(252)
        self.vol = vol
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
        self.sma50 = C.rolling(50, min_periods=40).mean()
        self.hi63 = C.rolling(63, min_periods=40).max()
        self.r3s = C / C.shift(63) - 1
        self.r6s = C / C.shift(126) - 1


def _z(x: pd.Series) -> pd.Series:
    sd = x.std()
    return (x - x.mean()) / sd if sd and sd > 0 else x * 0


def _pct(x: pd.Series) -> pd.Series:
    return x.rank(pct=True) * 100


def score_day(f: Factors, i: int, sectors: pd.Series, conf: dict, quality: pd.Series | None = None,
              value: pd.Series | None = None, min_value_cr: float | None = None) -> tuple[pd.DataFrame, list[dict]]:
    """Scores on row i of the price matrices. Returns (table per eligible-for-scoring symbol, sector table)."""
    row = lambda m: m.iloc[i]
    liq_min = (conf["min_value_cr"] if min_value_cr is None else min_value_cr) * 1e7
    ok = (row(f.liq).ge(liq_min) & row(f.m12).notna() & row(f.m6).notna()
          & row(f.vol).ge(conf.get("min_vol", 0.0)))          # fund-like instruments aren't scored at all
    t = pd.DataFrame({"close": row(f.C), "liq": row(f.liq), "r6": row(f.r6), "sma200": row(f.sma200),
                      "stretch": row(f.C) / row(f.sma50), "vol": row(f.vol),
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
    t["value"] = (value.reindex(t.index) if value is not None else pd.Series(np.nan, index=t.index)).fillna(
        50.0 if value is None else 0.0)                       # no earnings figure: no value points
    t["score"] = (conf["w_value"] * t.value + conf["w_momentum"] * t.momentum + conf["w_quality"] * t.quality + conf["w_volume"] * t.volume
                  + conf["w_sector"] * t.sector_score)
    t["rank"] = t.score.rank(ascending=False, method="first").astype(int)
    t["avoid_sector"] = t.sector.isin(avoid)
    t["trend_ok"] = ((t.close > t.sma200) & ~(t.stretch >= conf["entry_stretch"])
                     & (t.close >= t.hi63 * (1 - conf["entry_peak"])))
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


def _have(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def fundamental_gate(symbols, fund: dict[str, dict], sectors: pd.Series, conf: dict) -> dict[str, tuple[str, str]]:
    """{symbol: ("pass" | "fail" | "no data", why)}. Any missing figure is "no data", never a pass; a figure that is
    known and too weak is a "fail" even when others are missing."""
    out = {}
    for s_ in symbols:
        f = (fund or {}).get(s_) or {}
        lender = sectors.get(s_) == "Financials"
        bad, miss = [], []

        def need(key, ok, label):
            v = f.get(key)
            if not _have(v):
                miss.append(label.split(" {")[0])
            elif not ok(v):
                bad.append(label.format(v=v))
        need("roe", lambda v: v >= conf["min_roe"], "ROE {v:.0f}%")
        if not lender:
            need("roce", lambda v: v >= conf["min_roce"], "ROCE {v:.0f}%")
            need("debt_to_equity", lambda v: 0 <= v <= conf["max_de"], "debt/equity {v:.1f}")
            need("cfo_to_profit", lambda v: v > 0, "operating cash flow {v:.1f}x profit")
        need("pledged_pct", lambda v: v <= conf["entry_pledge"], "promoter pledge {v:.0f}%")
        if _have(f.get("profit_years")) and f["profit_years"] >= 2:
            if f.get("loss_years"):
                bad.append("a loss in the last two years")
        elif _have(f.get("profit_growth_3y")):
            if f["profit_growth_3y"] <= 0:
                bad.append("profit is lower than three years ago")
        else:
            miss.append("two years of profit")
        if f.get("conflict"):                       # two sources disagree: neither counts until that's settled
            out[s_] = ("no data", "sources disagree: " + str(f["conflict"]))
            continue
        out[s_] = (("fail", "below the minimum: " + ", ".join(bad)) if bad
                   else ("no data", "missing: " + ", ".join(miss)) if miss else ("pass", "passes every minimum"))
    return out


def value_scores(close: pd.Series, fund: dict[str, dict], shares_cr: pd.Series | None, sectors: pd.Series) -> pd.Series:
    """Earnings yield percentile: half against every stock, half against its own sector. Losses score 0."""
    ey = {}
    for s_ in close.index:
        f = (fund or {}).get(s_) or {}
        sh = None if shares_cr is None else shares_cr.get(s_)
        profit = f["net_profit_ttm"] if _have(f.get("net_profit_ttm")) else f.get("net_profit_fy")
        if _have(profit) and _have(sh) and sh > 0 and close[s_] > 0:      # Kamao's own P/E, last twelve months
            ey[s_] = profit / (sh * close[s_])
        elif _have(f.get("pe")) and f["pe"] != 0:
            ey[s_] = 1 / f["pe"]
    x = pd.Series(ey, dtype=float)
    if x.empty:
        return x
    sec = sectors.reindex(x.index).fillna("Others")
    return (0.5 * _pct(x) + 0.5 * x.groupby(sec).rank(pct=True) * 100).where(x > 0, 0.0)


def load_fundamentals(symbols: list[str], today: dt.date | None = None) -> dict[str, dict]:
    """Exchange filings, then the companies' own sites, then an uploaded workbook, then an optional Screener export.
    Stale figures are dropped. pledged_pct: promoter shares pledged or encumbered, from a pattern under 200 days old."""
    from . import exchange_fundamentals
    from sqlalchemy import select as sql
    from .kite.store import BrowserCapture, Session
    today = today or dt.date.today()
    out: dict[str, dict] = {}
    with Session() as s:
        for sym, data in s.execute(sql(BrowserCapture.symbol, BrowserCapture.data)
                                   .where(BrowserCapture.symbol.in_(symbols),
                                          BrowserCapture.captured_on >= today - dt.timedelta(days=120))
                                   .order_by(BrowserCapture.captured_on)):
            out.setdefault(sym, {}).update({k: v for k, v in (data or {}).items() if _have(v)})
    for sym, f in exchange_fundamentals.for_symbols(symbols).items():
        fy = f.get("fy_end")
        if fy and (today - dt.date.fromisoformat(fy)).days <= 550:
            out.setdefault(sym, {}).update({k: v for k, v in f.items() if _have(v)})
            out[sym]["fy_end"] = fy
        if f.get("ttm_end") and (today - dt.date.fromisoformat(f["ttm_end"])).days > 200:
            out.get(sym, {}).pop("net_profit_ttm", None)
        for k in ("conflict", "sources", "results_date"):
            if f.get(k):
                out.setdefault(sym, {})[k] = f[k]
    for sym, (q, pledged, src) in pledges(symbols, today).items():
        out.setdefault(sym, {}).update(pledged_pct=pledged, pledge_date=q.isoformat(), pledge_source=src)
    return out


def pledges(symbols: list[str], today: dt.date) -> dict[str, tuple[dt.date, float, str]]:
    """{symbol: (quarter, % of promoters' shares encumbered, source)}: NSE's pattern, else the company's own if newer."""
    from . import ir_reader, sheet
    out: dict[str, tuple[dt.date, float, str]] = {}
    for sym, f in sheet.holdings(symbols).items():
        if _have(f.get("pledged")):
            out[sym] = (dt.date.fromisoformat(f["quarter_end"]), float(f["pledged"]), "spreadsheet")
    for sym, f in ir_reader.holdings(symbols).items():
        q = dt.date.fromisoformat(f["quarter_end"])
        if _have(f.get("pledged")) and (sym not in out or q >= out[sym][0]):
            out[sym] = (q, float(f["pledged"]), "company site")
    try:
        from sqlalchemy import select as sql
        from invplat.db import Company, Session as Pub, Shareholding
        with Pub() as s:
            for sym, q, pl in s.execute(sql(Company.nse_symbol, Shareholding.quarter_end, Shareholding.pledged)
                                        .join(Company, Company.isin == Shareholding.isin)
                                        .where(Company.nse_symbol.in_(list(symbols))).order_by(Shareholding.quarter_end)):
                if pl is not None and (sym not in out or q >= out[sym][0]):
                    out[sym] = (q, float(pl), "NSE")
    except Exception as e:
        log.info("shareholding unavailable: %s", e)
    return {k: v for k, v in out.items() if (today - v[0]).days <= 200}


def bucket_of(mcap_cr: float | None, liq_rank: int, conf: dict) -> str:
    if mcap_cr is None or not np.isfinite(mcap_cr):
        return "large" if liq_rank <= 100 else "mid" if liq_rank <= 250 else "small" if liq_rank <= 500 else "micro"
    return ("large" if mcap_cr >= conf["large_cr"] else "mid" if mcap_cr >= conf["mid_cr"]
            else "small" if mcap_cr >= conf["small_cr"] else "micro")


def select(t: pd.DataFrame, current: list[str], n: int, conf: dict, mode: str = "monthly",
           blocked: set[str] | None = None, allowed: set[str] | None = None, crash: dict[str, str] | None = None,
           banned: set[str] | None = None, failed: dict[str, str] | None = None,
           unverified: set[str] | None = None) -> tuple[list[str], dict]:
    """Pick n symbols. Members stay unless an exit rule fires (weekly) or they fall outside the buffer (monthly);
    the free places go to the best eligible stocks, filling each size bucket's quota and at most max_per_sector.
    allowed: the stocks that passed the fundamentals gate (None: no gate). crash: members that must leave now.
    banned: recent crash exits. failed: members under an entry minimum (they leave at the monthly rebuild).
    unverified: members with missing data; their rank means nothing, so it can't remove them."""
    unverified = unverified or set()
    blocked, crash, banned, failed = blocked or set(), crash or {}, banned or set(), failed or {}
    reasons: dict = {"removed": {}, "added": {}}
    exit_rank, buf = int(round(conf["exit_rank"] * n)), int(round(conf["buffer"] * n))
    keep = []
    for s in current:
        if s in crash:
            reasons["removed"][s] = crash[s]
        elif s not in t.index:
            reasons["removed"][s] = "not scored: an ETF or fund, no longer liquid, or no data"
        elif s in blocked:
            reasons["removed"][s] = "failed the quality, pledge or news check"
        elif bool(t.at[s, "exit_price"]):
            reasons["removed"][s] = f"below its 200-day average and {conf['drawdown_exit']:.0%}+ under its 3-month high"
        elif s not in unverified and t.at[s, "rank"] > exit_rank:
            reasons["removed"][s] = f"rank {t.at[s, 'rank']} is beyond {exit_rank}"
        elif mode == "monthly" and s in failed:
            reasons["removed"][s] = failed[s]
        elif mode == "monthly" and s not in unverified and t.at[s, "rank"] > buf:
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
    eligible = t[t.trend_ok & (t.r6 > 0) & ~t.avoid_sector & ~t.index.isin(blocked) & ~t.index.isin(keep)
                 & ~t.index.isin(set(crash) | banned)]
    if allowed is not None:
        eligible = eligible[eligible.index.isin(allowed)]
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


def weights(t: pd.DataFrame, picked: list[str], conf: dict, total: float = 1.0) -> pd.Series:
    """Score-weighted shares of the whole index that add up to `total`, or less when the caps bind: each stock at most
    max_weight (micro caps micro_max), each sector at most sector_cap. The rest is cash: caps are never stretched."""
    if not picked or total <= 0:
        return pd.Series(dtype=float)
    base = t.loc[picked, "score"].clip(lower=1.0)
    sec = t.loc[picked, "sector"]
    hi = pd.Series(conf["max_weight"], index=picked)
    if "bucket" in t:
        hi[t.loc[picked, "bucket"].eq("micro")] = min(conf["max_weight"], conf["micro_max"])
    lo = min(conf["min_weight"], total / len(picked))
    w = pd.Series(0.0, index=picked)
    for _ in range(200):                               # hand out what's left to whoever still has room
        left = total - w.sum()
        room = (hi - w).clip(lower=0) * sec.map(w.groupby(sec).sum() < conf["sector_cap"] - 1e-9)
        if left < 1e-9 or room.sum() < 1e-9:
            break
        share = base.where(room > 0, 0.0)
        w = pd.concat([w + left * share / share.sum(), hi], axis=1).min(axis=1).clip(lower=lo)
        w = pd.concat([w, hi], axis=1).min(axis=1)
        tot = w.groupby(sec).transform("sum")
        w = w * (conf["sector_cap"] / tot).clip(upper=1.0)
        if w.sum() > total:
            w = w * total / w.sum()
    return w


def profit_trims(t: pd.DataFrame, current: dict[str, float], target: dict[str, float], conf: dict,
                 booked: set[str] | None = None) -> dict[str, tuple[float, str]]:
    """{symbol: (new target weight, reason)} for members to book profit in. current / target are fractions of
    the whole index (cash included)."""
    booked = booked or set()
    out = {}
    for s_, tw in target.items():
        cw = current.get(s_, 0.0)
        if tw <= 0 or s_ not in t.index:
            continue
        if cw > tw * (1 + conf["profit_over"]):
            out[s_] = (tw, f"grew to {cw:.1%} of the index (target {tw:.1%}): trimmed back to target")
        elif s_ not in booked and pd.notna(t.at[s_, "stretch"]) and t.at[s_, "stretch"] >= conf["stretch"]:
            out[s_] = (min(cw, tw) * (1 - conf["book_fraction"]),
                       f"{t.at[s_, 'stretch'] - 1:.0%} above its 50-day average: booked {conf['book_fraction']:.0%}")
    return out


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
            "backtest": st.backtest, "scores": st.scores, "updated_at": st.updated_at}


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


def _member(s_, r, weight, facts, fund, reason, booked=False, entry=None, gate=None, alert=None):
    return {"symbol": s_, "weight": round(float(weight), 4), "score": round(float(r.score), 1),
            "momentum": round(float(r.momentum), 1), "quality": round(float(r.quality), 1),
            "value": round(float(r.value), 1), "entry": round(float(entry or r.close), 2),
            "fund_status": gate[0] if gate else None, "fund_why": gate[1] if gate else None, "alert": alert,
            "volume": round(float(r.volume), 1), "sector_score": round(float(r.sector_score), 1),
            "rank": int(r["rank"]), "sector": r.sector, "bucket": r.bucket,
            "mcap_cr": None if pd.isna(r.mcap_cr) else round(float(r.mcap_cr)),
            "close": round(float(r.close), 2), "industry": _text(facts.industry.get(s_)) if "industry" in facts else None,
            "fundamentals": s_ in (fund or {}), "reason": reason, "booked": booked}


def _text(v) -> str | None:
    return v if isinstance(v, str) and v.strip() else None


def paper_weights(closes: dict[str, float]) -> dict[str, float]:
    """The paper book's weights today (fractions of the whole index, cash included)."""
    p = state()["paper"] or {}
    units = p.get("units") or {}
    vals = {s_: u * closes.get(s_, (p.get("last") or {}).get(s_, 0.0)) for s_, u in units.items()}
    nav = float(p.get("cash", 0.0)) + sum(vals.values())
    return {s_: v / nav for s_, v in vals.items()} if nav > 0 else {}


def recent_crashes(now: dt.datetime, days: int) -> set[str]:
    """Stocks that left on a crash exit in the last `days` days: they can't come back yet."""
    from sqlalchemy import select as sql
    from .kite.store import IndexRebalance, Session
    with Session() as s:
        rows = s.scalars(sql(IndexRebalance).where(IndexRebalance.made_at >= now - dt.timedelta(days=days))).all()
        return {sym for x in rows for sym, why in ((x.changes or {}).get("removed") or {}).items()
                if str(why).startswith(CRASH)}


def propose(kind: str = "monthly", now: dt.datetime | None = None, prices=None, facts: pd.DataFrame | None = None,
            fund: dict | None = None, sentiment: dict | None = None, bench: pd.Series | None = None,
            current_weights: dict | None = None, lows: pd.DataFrame | None = None):
    """Score today and store a proposal. monthly / manual: full rebuild. daily: only when a member must leave
    (exit rules) or profit is booked; kept members keep their weights. Member weights are fractions of the
    whole index; what they don't add up to is cash. Today's scores are saved either way."""
    from .kite.store import IndexRebalance, Session
    now = now or dt.datetime.now(dt.timezone.utc)
    st = state()
    conf, n = st["settings"], st["size"]
    last = latest_rebalance()
    current = [m["symbol"] for m in last.members] if last else []
    if prices is None:
        prices = load_prices(universe())
        if lows is None:
            lows = load_lows(current, prices[0].index)
    C, V = prices
    if C.empty:
        raise RuntimeError("No daily candles yet: log in to Zerodha so the scan universe and history download")
    facts = company_facts(list(C.columns)) if facts is None else facts
    sectors = facts.industry.map(sector_of) if "industry" in facts else pd.Series(dtype=str)
    if fund is None:
        fund = load_fundamentals(list(C.columns), now.astimezone(IST).date())
        facts = facts.drop(columns="pledged", errors="ignore")      # load_fundamentals has it, dated and checked
    fund = {k: dict(v) for k, v in (fund or {}).items()}
    if "pledged" in facts:                              # given by the caller (tests, imports)
        for s_, v in pd.to_numeric(facts.pledged, errors="coerce").dropna().items():
            fund.setdefault(s_, {})["pledged_pct"] = float(v)
    q, guard = quality_scores(fund or {}, sectors)
    if sentiment is None:
        try:
            from . import sentiment as sm
            lt = sm.latest(list(C.columns))
            sentiment = dict(zip(lt.symbol, lt.sent)) if len(lt) else {}
        except Exception:
            sentiment = {}
    f = Factors(C, V)
    shares = pd.to_numeric(facts.shares_cr, errors="coerce") if "shares_cr" in facts else None
    val = value_scores(C.iloc[-1].dropna(), fund, shares, sectors)
    t, sector_table = score_day(f, len(C) - 1, sectors, conf, q.reindex(C.columns).fillna(0.0), val)
    if t.empty:
        raise RuntimeError("Not enough history to score: the index needs about 13 months of daily candles")
    t = attach_buckets(t, facts, conf)
    blocked = set(guard[~guard].index) & set(t.index)
    blocked |= {s_ for s_ in t.index if (fund.get(s_, {}).get("pledged_pct") or 0) > conf["max_pledge"]}
    blocked |= {s for s, v in (sentiment or {}).items() if v is not None and v < conf["min_sentiment"] and s in t.index}
    daily = kind in ("daily", "weekly") and last is not None
    gate = fundamental_gate(list(dict.fromkeys([*t.index, *current])), fund, sectors, conf)
    prev = {m["symbol"]: m for m in last.members} if last else {}
    cost = book_costs()
    entry = {s_: cost.get(s_) or m.get("entry") or m.get("close") for s_, m in prev.items()}
    crash, check = crash_exits(C, len(C) - 1, current, entry, conf, circuit_closes(C, lows))
    allowed = {s_ for s_, g in gate.items() if g[0] == "pass"} if conf["fund_gate"] else None
    failed = {s_: gate[s_][1] for s_ in current if gate[s_][0] == "fail"} if conf["fund_gate"] else {}
    from . import crowding, riskdesk
    near = t[t.index.isin(allowed)] if allowed is not None else t
    near = list(near.nlargest(4 * n, "score").index)
    traps = crowding.check(list(dict.fromkeys([*near, *current])), now.astimezone(IST).date())
    for s_ in current:
        if traps[s_].score >= crowding.WARN:
            check[s_] = "; ".join(x for x in (check.get(s_), f"crowding {traps[s_].score}/100: " + ", ".join(traps[s_].why)) if x)
    trapped = {s_ for s_, x in traps.items() if x.blocked}
    picked, why = select(t, current, n, conf, "weekly" if daily else "monthly", blocked, allowed, crash,
                         recent_crashes(now, conf["ban_days"]) | trapped, failed,
                         {s_ for s_ in current if conf["fund_gate"] and gate[s_][0] == "no data"})
    cur_w = current_weights if current_weights is not None else paper_weights(t.close.to_dict())
    more = lambda s_: {"entry": entry.get(s_), "gate": gate.get(s_), "alert": check.get(s_)}
    bench = bench_series() if bench is None else bench
    risk: list[str] = []
    if not daily:
        save_scores(t, picked, C.index[-1].date(), allowed)
        inv = market_invested(bench, C.index[-1], conf)
        w = weights(t, picked, conf) * inv
        for s_ in w.index:                              # kept without full fundamentals: may shrink, never grow
            if conf["fund_gate"] and gate[s_][0] != "pass":
                w[s_] = min(w[s_], cur_w.get(s_, prev[s_]["weight"]))
        if conf["risk_desk"] and len(w):
            m = riskdesk.build(C, V, w.index)
            stay = pd.Series({s_: w[s_] for s_ in w.index if s_ in prev and s_ in m.unknown}, dtype=float)
            w, risk = riskdesk.limit(w, m, riskdesk.index_limits(conf), st["capital"], stay)
            w = w[w > 1e-4]
            why["added"] = {s_: x for s_, x in why["added"].items() if s_ in w.index}
        members = [_member(s_, t.loc[s_], w[s_], facts, fund, why["added"].get(s_, "kept"), **more(s_))
                   for s_ in w.sort_values(ascending=False).index]
        trims = {}
    else:
        kept = [s_ for s_ in picked if s_ in prev]
        new = [s_ for s_ in picked if s_ not in prev][:len(why["removed"])]     # one in for each one out
        why["added"] = {s_: why["added"][s_] for s_ in new}
        target = {s_: prev[s_]["weight"] for s_ in kept}
        trims = profit_trims(t, cur_w, target, conf, {s_ for s_ in kept if prev[s_].get("booked")})
        save_scores(t, kept + new, C.index[-1].date(), allowed)
        if not why["removed"] and not trims:
            return None
        free = sum(prev[s_]["weight"] for s_ in why["removed"] if s_ in prev)
        wn = weights(t, new, conf, free)
        if conf["risk_desk"] and len(wn):
            stay = pd.Series({s_: trims[s_][0] if s_ in trims else target[s_] for s_ in kept}, dtype=float)
            both = pd.concat([stay, wn])
            both, risk = riskdesk.limit(both, riskdesk.build(C, V, both.index), riskdesk.index_limits(conf), st["capital"], stay)
            wn = both[list(wn.index)]
            wn = wn[wn > 1e-4]
            why["added"] = {s_: x for s_, x in why["added"].items() if s_ in wn.index}
        members = []
        for s_ in kept:
            tw, reason = trims.get(s_, (target[s_], "kept"))
            members.append(_member(s_, t.loc[s_], tw, facts, fund, reason if s_ in trims else "kept",
                                   booked=prev[s_].get("booked") or ("booked" in reason), **more(s_)))
        members += [_member(s_, t.loc[s_], wn[s_], facts, fund, why["added"].get(s_, "added"), **more(s_)) for s_ in wn.index]
        members.sort(key=lambda m: -m["weight"])
        inv = sum(m["weight"] for m in members)
    with Session() as s:
        row = IndexRebalance(made_at=now, asof=C.index[-1].date(), kind="daily" if daily else kind, members=members,
                             changes={"added": why["added"], "removed": why["removed"],
                                      "booked": {k: v[1] for k, v in trims.items()}, "risk": risk},
                             sectors=sector_table, invested=round(float(sum(m["weight"] for m in members)), 4))
        s.add(row)
        s.commit()
        return s.get(IndexRebalance, row.id)


def save_scores(t: pd.DataFrame, members: list[str], day: dt.date, allowed: set[str] | None = None) -> None:
    """Today's score for every member and the ten best stocks waiting outside (for the Index tab)."""
    cols = ["score", "rank", "momentum", "quality", "value", "volume", "sector_score", "close", "stretch"]
    rnd = lambda r: {k: (None if pd.isna(r[k]) else round(float(r[k]), 2)) for k in cols}
    waiting = t[t.trend_ok & (t.r6 > 0) & ~t.avoid_sector & ~t.index.isin(members)
                & (t.index.isin(allowed) if allowed is not None else True)].nsmallest(10, "rank")
    passed = None if allowed is None else {"scored": len(t), "passed": int(t.index.isin(allowed).sum())}
    update(scores={"day": day.isoformat(), "gate": passed, "members": {s_: rnd(t.loc[s_]) for s_ in members if s_ in t.index},
                   "waiting": [{"symbol": s_, "sector": r.sector, "bucket": r.bucket, **rnd(r)}
                               for s_, r in waiting.iterrows()]})


# ------------------------------------------------------------------ paper book
def one_side_cost(value: float) -> float:
    from . import costs
    return costs.round_trip(value, value, "CNC") / (2 * value) + SLIP if value > 0 else 0.0


def update_nav(day: dt.date | None = None, closes: dict | None = None, bench_close: float | None = None,
               bench_closes: dict | None = None, locked: set[str] | None = None) -> dict:
    """Value the paper book at today's close; adopt a waiting proposal at this close (a day after it was made).
    A stock that closes at its lower circuit can't be sold: it stays in the book until a close where it trades freely."""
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
        closes, found = {}, set()
        for sym in syms:
            try:
                c = candles(sym, "day")
                c = c[pd.to_datetime(c.date).dt.date <= day]
                if len(c):
                    closes[sym] = float(c.close.iat[-1])
                    one = lambda col: pd.DataFrame({sym: c[col].tail(2).to_numpy(float)})
                    if bool(circuit_closes(one("close"), one("low"))[sym].iat[-1]):
                        found.add(sym)
            except KeyError:
                pass
        locked = found if locked is None else locked
    locked = locked or set()
    stuck = {sym for sym in paper.get("stuck") or [] if sym in units}
    nav = cash + sum(u * closes.get(sym, paper.get("last", {}).get(sym, 0.0)) for sym, u in units.items())
    if waiting:
        target = {m["symbol"]: m["weight"] * nav for m in waiting.members if closes.get(m["symbol"])}
        now_val = {sym: u * closes.get(sym, 0.0) for sym, u in units.items()}
        for sym in list(target):
            if sym in now_val and abs(target[sym] - now_val[sym]) < st["settings"]["trade_band"] * nav:
                target[sym] = now_val[sym]
        stuck = {sym for sym in now_val if sym in locked and sym not in target}
        for sym in now_val:
            if sym in locked and target.get(sym, 0.0) < now_val[sym]:
                target[sym] = now_val[sym]
        over = sum(target.values()) - nav                    # money still locked up can't fund the buys
        buys = {sym: target[sym] - now_val.get(sym, 0.0) for sym in target if target[sym] > now_val.get(sym, 0.0)}
        if over > 0 and buys:
            cut = min(1.0, over / sum(buys.values()))
            for sym, v in buys.items():
                target[sym] -= v * cut
        traded = sum(abs(target.get(sym, 0.0) - now_val.get(sym, 0.0)) for sym in set(target) | set(now_val))
        nav -= traded * one_side_cost(st["capital"] / max(len(target), 1))
        units = {sym: v / closes[sym] for sym, v in target.items() if closes.get(sym)}
        cash = nav - sum(target.values())
        with Session() as s:
            s.get(IndexRebalance, waiting.id).paper_on = day
            s.commit()
    else:
        for sym in [x for x in stuck if x not in locked and closes.get(x)]:      # trades again: sell it now
            v = units.pop(sym) * closes[sym]
            fee = v * one_side_cost(st["capital"] / max(len(units), 1))
            cash, nav = cash + v - fee, nav - fee
            stuck.discard(sym)
    if bench_closes is None:
        bench_closes = {}
        for label, ex, sym in BENCHES:
            b = bench_series(sym, ex)
            b = b[b.index.date <= day] if len(b) else b
            if len(b):
                bench_closes[label] = float(b.iat[-1])
    if bench_close is not None:
        bench_closes = {**bench_closes, "NIFTY 50": bench_close}
    starts = {**(paper.get("bench_starts") or {})}
    if paper.get("bench_start") and "NIFTY 50" not in starts:
        starts["NIFTY 50"] = paper["bench_start"]
    for k, v in bench_closes.items():
        starts.setdefault(k, v)
    paper.update(units=units, cash=cash, stuck=sorted(stuck), last={**paper.get("last", {}), **closes}, bench_starts=starts,
                 start=paper.get("start") or day.isoformat())
    update(paper=paper)
    rebased = {k: round(100 * v / starts[k], 4) for k, v in bench_closes.items() if starts.get(k)}
    bench_val = rebased.get("NIFTY 50")
    with Session() as s:
        row = s.scalar(sql(IndexNav).where(IndexNav.day == day)) or IndexNav(day=day)
        row.nav, row.bench, row.benches = round(nav, 4), bench_val, rebased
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
             conf: dict, n: int = 30, variant: str = "full", benchmarks: dict | None = None,
             lows: pd.DataFrame | None = None) -> dict:
    """Monthly rebuild + daily exits and profit booking on stored candles; trades at the NEXT day's close, with
    delivery charges and slippage. Price factors only (quality = neutral: past filings aren't point-in-time here)."""
    conf = dict(conf)
    if variant == "no_rotation":
        conf.update(w_sector=0.0, avoid_sectors=0)
    if variant == "no_filter":
        conf.update(market_filter=False)
    if variant == "no_risk_desk":
        conf.update(risk_desk=False)
    if variant == "no_profit_booking":
        conf.update(profit_over=1e9, stretch=1e9)
    crash_on = variant != "no_crash_exits"
    if not crash_on:
        conf.update(entry_stretch=1e9, entry_peak=1.0)
    f = Factors(C, V)
    from . import riskdesk

    def desk(w: dict, stay: dict | None, i: int) -> dict:
        if not conf["risk_desk"] or not w:
            return w
        m = riskdesk.build(C.iloc[max(0, i - riskdesk.WINDOW):i + 1], V.iloc[max(0, i - riskdesk.WINDOW):i + 1], list(w))
        out = riskdesk.limit(pd.Series(w), m, riskdesk.index_limits(conf), 200000.0, pd.Series(stay or {}, dtype=float))[0]
        return out[out > 1e-4].to_dict()
    lock = circuit_closes(C, lows)
    cost, out_since, crashes, stuck = {}, {}, 0, False
    dates = C.index
    start = next((i for i in range(len(dates)) if f.m12.iloc[i].notna().sum() >= max(30, n)), None)
    if start is None or len(dates) - start < 60:
        return {"error": "not enough history (needs ~13 months of warm-up plus at least 3 months to test)"}
    cash, units, target, booked = 1.0, {}, {}, set()
    pending = None
    out_nav, turnover, trades, bookings = [], 0.0, 0, 0
    for i in range(start, len(dates)):
        day = dates[i]
        px = C.iloc[i]
        value = cash + sum(u * (px[s] if pd.notna(px[s]) else 0.0) for s, u in units.items())
        if pending is not None:
            tgt = {s: w * value for s, w in pending.items() if pd.notna(px.get(s))}
            cur = {s: u * px[s] for s, u in units.items() if pd.notna(px[s])}
            for s_ in list(tgt):                           # inside the band: leave it as it is
                if s_ in cur and abs(tgt[s_] - cur[s_]) < conf["trade_band"] * value:
                    tgt[s_] = cur[s_]
            stuck = False
            for s_ in cur:                                 # locked at the lower circuit: nobody to sell to today
                if tgt.get(s_, 0) < cur[s_] and bool(lock[s_].iat[i]):
                    tgt[s_], stuck = cur[s_], True
            over = sum(tgt.values()) - value
            buys = {s_: tgt[s_] - cur.get(s_, 0) for s_ in tgt if tgt[s_] > cur.get(s_, 0)}
            if over > 0 and buys:
                cut = min(1.0, over / sum(buys.values()))
                for s_, v in buys.items():
                    tgt[s_] -= v * cut
            for s_ in tgt:
                if s_ not in cur:
                    cost[s_] = px[s_]
            traded = sum(abs(tgt.get(s, 0) - cur.get(s, 0)) for s in set(tgt) | set(cur))
            value -= traded * one_side_cost(200000 / max(len(tgt), 1))
            turnover += traded / max(value, 1e-9)
            trades += sum(1 for s in set(tgt) | set(cur) if abs(tgt.get(s, 0) - cur.get(s, 0)) > 1e-9)
            units = {s: v / px[s] for s, v in tgt.items()}
            cash = value - sum(tgt.values())
            pending = dict(target) if stuck else None      # try the rest again at the next close
        out_nav.append((day, value))
        if i + 1 >= len(dates):
            break
        month_end = dates[i + 1].month != day.month
        week_end = dates[i + 1].isocalendar()[1] != day.isocalendar()[1]
        check = month_end or not target or (week_end if conf["exit_check"] == "weekly" else True)
        if not check:
            continue
        t, _ = score_day(f, i, sectors, conf)
        if t.empty:
            continue
        t = attach_buckets(t, facts, conf)
        crash = crash_exits(C, i, list(target), cost, conf, lock)[0] if crash_on else {}
        crashes += len(crash)
        out_since.update({s_: day for s_ in crash})
        ban = {s_ for s_, d in out_since.items() if (day - d).days <= conf["ban_days"]}
        if month_end or not target:
            picked, _ = select(t, list(target), n, conf, "monthly", crash=crash, banned=ban)
            inv = market_invested(bench, day, conf)
            target = desk((weights(t, picked, conf) * inv).to_dict(), None, i)
            booked = set()
            pending = dict(target)
            continue
        picked, why = select(t, list(target), n, conf, "weekly", crash=crash, banned=ban)
        cur_w = {s: u * px[s] / value for s, u in units.items() if pd.notna(px[s])} if value > 0 else {}
        trims = profit_trims(t, cur_w, {s: w for s, w in target.items() if s in picked}, conf, booked)
        if not why["removed"] and not trims:
            continue
        free = sum(target[s] for s in why["removed"] if s in target)
        new = [s for s in picked if s not in target][:len(why["removed"])]
        nt = {s: target[s] for s in picked if s in target}
        if new and free > 0:
            nt.update(weights(t, new, conf, free).to_dict())
        for s_, (w, reason) in trims.items():
            nt[s_] = w
            if "booked" in reason:
                booked.add(s_)
            bookings += 1
        if new and free > 0:
            nt = desk(nt, {s: w for s, w in nt.items() if s in target}, i)
        target = nt
        pending = dict(target)
    s = pd.Series({d: v for d, v in out_nav})
    years = max((s.index[-1] - s.index[0]).days / 365.25, 1e-9)
    b = bench.reindex(s.index).ffill() if bench is not None and len(bench) else None
    ew = (C.loc[s.index].pct_change(fill_method=None).where(f.liq.loc[s.index] >= conf["min_value_cr"] * 1e7)
          .mean(axis=1).fillna(0) + 1).cumprod()
    others = {}
    for label, ser in (benchmarks or {}).items():
        if ser is not None and len(ser):
            others[label] = _metrics(ser.reindex(s.index).ffill(), None)
    return {"variant": variant, "start": str(s.index[0].date()), "end": str(s.index[-1].date()), "years": round(years, 2),
            **_metrics(s, b), "turnover_per_year": round(float(turnover / years), 2), "trades": int(trades),
            "profit_bookings": int(bookings), "crash_exits": int(crashes),
            "benchmark": _metrics(b, None) if b is not None and b.notna().any() else None, "benchmarks": others,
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
    L = load_lows(list(C.columns), C.index)
    facts = company_facts(list(C.columns))
    sectors = facts.industry.map(sector_of) if "industry" in facts else pd.Series(dtype=str)
    bs = benches()
    bench = bs.get("NIFTY 50", pd.Series(dtype=float))
    res = {v: backtest(C, V, bench, sectors, facts, st["settings"], n, v, bs if v == "full" else None, L)
           for v in ("full", "no_risk_desk", "no_crash_exits", "no_rotation", "no_filter", "no_profit_booking")}
    res["note"] = ("This tests the price rules only (momentum, sectors, crash exits, profit booking, risk desk). The fundamentals gate and "
                   "the quality and value scores, 65% of the live score, are NOT tested: past filings aren't stored as of each "
                   "date. Today's liquid stocks only, so delisted losers "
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
         ltp: dict[str, float], band: float = 0.0, no_add: set[str] | None = None) -> list[dict]:
    """Orders that move the index's own Dhan book to the target. Sells first (never more than the book or what
    Dhan shows held), then buys. Quantities round down; a stock whose price exceeds its slice is skipped.
    no_add: held stocks that must not be topped up (well under cost, or without full fundamentals)."""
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
        elif need > have and not (have and sym in (no_add or ())):
            orders.append({"symbol": sym, "side": "BUY", "qty": need - have, "price": _tick(p * 1.005), "ltp": p})
    return sorted(orders, key=lambda o: (o["side"] != "SELL", -o["qty"] * o["price"]))


def _book() -> dict[str, int]:
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding, Session, init_db
    init_db()
    with Session() as s:
        return {h.symbol: h.qty for h in s.scalars(sql(IndexHolding)) if h.qty}


def book_costs() -> dict[str, float]:
    """Average cost of what the index holds on Dhan."""
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding, Session, init_db
    init_db()
    with Session() as s:
        return {h.symbol: h.avg_price for h in s.scalars(sql(IndexHolding)) if h.qty and h.avg_price}


def in_band(price: float, quote: dict) -> float:
    """The price moved inside the day's circuit band: the exchange rejects anything outside it."""
    lo, hi = quote.get("lower_circuit_limit"), quote.get("upper_circuit_limit")
    if lo and price < lo:
        return round(float(lo), 2)
    if hi and price > hi:
        return round(float(hi), 2)
    return price


def at_lower_circuit(quote: dict) -> bool:
    lo, px = quote.get("lower_circuit_limit"), quote.get("last_price")
    return bool(lo and px and px <= lo * 1.0005)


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
    conf, costs = st["settings"], book_costs()
    no_add = {x for x, c in costs.items() if ltp.get(x) and ltp[x] <= c * (1 - conf["no_add_loss"])}
    no_add |= {m["symbol"] for m in last.members if conf["fund_gate"] and m.get("fund_status") != "pass"}
    orders = plan(last.members, st["capital"], 1.0, _book(), held, ltp, conf["trade_band"], no_add)
    if conf["fund_gate"]:                             # a list built before the fundamentals rules can't be bought
        unproven = {m["symbol"] for m in last.members if m.get("fund_status") != "pass"}
    else:
        unproven = set()
    members = {m["symbol"] for m in last.members}
    day, times = block_schedule(now, st["settings"])
    risk: list[str] = []
    for o in orders:
        o["locked"] = o["side"] == "SELL" and at_lower_circuit(q.get(f"NSE:{o['symbol']}", {}))
    if conf["live_buys"] and conf["risk_desk"]:        # only buys that could really be sent use up the limits
        from . import riskdesk
        real = [o for o in orders if o["side"] == "SELL" or o["symbol"] not in unproven]
        try:
            risk = riskdesk.fit_buys(real, _book(), ltp, st["capital"], riskdesk.index_limits(conf))
        except Exception as e:
            log.exception("risk desk failed")
            risk = [f"risk couldn't be measured ({type(e).__name__}), so nothing is bought"]
            for o in real:
                if o["side"] == "BUY":
                    o["asked"], o["qty"] = o["qty"], 0
    for o in orders:
        o["exit"] = o["side"] == "SELL" and o["symbol"] not in members
        quote = q.get(f"NSE:{o['symbol']}", {})
        o["price"] = in_band(o["price"], quote)
        o.update(plan_blocks(o["side"], o["qty"], o["ltp"], st["settings"], times, o["exit"], o["locked"]))
    for o in orders:
        t = Ticket(symbol=o["symbol"], side=o["side"], qty=o["qty"], order_type="LIMIT", price=o["price"],
                   product="CNC", source=f"index:{last.id}")
        o["problems"] = [p for p in trading.risk_problems(t, acct, q.get(f"NSE:{o['symbol']}", {}), equity, now,
                                                          held=held.get(o["symbol"], 0))
                         if not p.startswith("Daily order limit")] if o["qty"] else ["stopped by the risk desk (reasons below)"]
        if o["side"] == "BUY" and not conf["live_buys"]:
            o["problems"].insert(0, "Dhan index buys are off (Index settings)")
        elif o["side"] == "BUY" and o["symbol"] in unproven:
            o["problems"].insert(0, "hasn't passed the fundamentals check: rebuild the index first")
    skipped = [o for o in orders if o["problems"]]        # one stock's problem never holds up the others
    orders = [o for o in orders if not o["problems"]]
    buy_value = sum(o["qty"] * o["price"] for o in orders if o["side"] == "BUY")
    sell_value = sum(o["qty"] * o["price"] for o in orders if o["side"] == "SELL")
    freed = sum(o["qty"] * o["price"] for o in orders if o["side"] == "SELL" and not o["locked"])
    problems = []
    if buy_value > equity + freed * 0.8:
        problems.append(f"Buys need ₹{buy_value:,.0f}; available ₹{equity:,.0f} + about 80% of today's sales")
    n_blocks = sum(len(o["blocks"]) for o in orders)
    if trading._orders_today(acct.id, "dhan") + n_blocks > acct.max_orders_per_day:
        problems.append(f"{n_blocks} block orders would pass your daily limit of {acct.max_orders_per_day} "
                        "(raise it in Family & limits)")
    token = None
    if orders and not problems:
        token = secrets.token_urlsafe(24)
        _BASKETS[token] = {"user_id": user_id, "account_id": acct.id, "rebalance_id": last.id, "orders": orders,
                           "exp": time.time() + BASKET_TTL_S, "day": day}
    trading._audit(user_id, acct.id, "preview", {"basket": last.id, "orders": len(orders)},
                   {"problems": problems}, f"index:{last.id}", "dhan")
    return {"orders": orders, "skipped": skipped, "problems": problems, "equity": equity, "buy_value": buy_value, "sell_value": sell_value,
            "token": token, "rebalance": last.id, "capital": st["capital"], "invested": last.invested,
            "day": day, "times": times, "blocks": n_blocks, "risk": risk}


def block_schedule(now: dt.datetime | None, conf: dict) -> tuple[dt.date, list[str]]:
    """The day and block times a basket confirmed now would use: today's remaining times (5+ minutes away),
    else every time on the next trading day."""
    n = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    times = list(conf["block_times"])
    if n.weekday() < 5:
        left = [t for t in times if dt.datetime.combine(n.date(), dt.time.fromisoformat(t), IST) >= n + dt.timedelta(minutes=5)]
        if left:
            return n.date(), left
    d = n.date() + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d, times


def plan_blocks(side: str, qty: int, ref: float, conf: dict, times: list[str], exit_sell: bool = False,
                locked: bool = False) -> dict:
    """Split one order into blocks of about block_value rupees (1-4, never more than the times left). Early blocks
    wait a little inside the market (buy 0.4/0.3/0.2% under, sell over); the last crosses by 0.3% to finish. A sell locked at the
    lower circuit is one order as soon as the market is open."""
    if locked:                                          # one order, from the open, to keep its place in the queue
        return {"blocks": [{"at": "09:16", "qty": qty, "offset": -0.003, "status": "pending", "filled": 0,
                            "order_id": None, "limit": None}],
                "cap": None, "floor": None if exit_sell else _tick(ref * (1 - conf["sell_floor"]))}
    nb = max(1, min(4, len(times), math.ceil(qty * ref / max(conf["block_value"], 1.0)), qty))
    use = times[-nb:] if nb < len(times) else times
    base, extra = divmod(qty, nb)
    passive = [0.004, 0.003, 0.002][:nb - 1]
    sign = -1 if side == "BUY" else 1
    blocks = [{"at": t, "qty": base + (1 if i < extra else 0),
               "offset": round(sign * passive[i], 4) if i < nb - 1 else round(-sign * 0.003, 4),
               "status": "pending", "filled": 0, "order_id": None, "limit": None} for i, t in enumerate(use)]
    cap = _tick(ref * (1 + conf["buy_cap"])) if side == "BUY" else None
    floor = None if side == "BUY" or exit_sell else _tick(ref * (1 - conf["sell_floor"]))
    return {"blocks": blocks, "cap": cap, "floor": floor}


def confirm_basket(user_id: int, token: str, dhan_client=None) -> dict:
    """Accept the previewed plan (single-use token, same person, 5 minutes). Nothing is sent now: each block is
    placed at its time by execute_due, within the confirmed caps and floors."""
    from .kite.store import DhanAccount, IndexExec, IndexRebalance, Session
    from . import trading
    b = _BASKETS.pop(token, None)
    if not b or b["user_id"] != user_id or b["exp"] < time.time():
        raise BasketRefused("This basket expired or isn't yours: preview it again")
    with Session() as s:
        live = s.get(DhanAccount, b["account_id"])
    if not trading.orders_allowed("dhan") or not live or not live.trading_enabled:
        raise BasketRefused("Trading was switched off after the preview; nothing was planned")
    with Session() as s:
        for row in s.query(IndexExec).filter(IndexExec.status.in_(("planned", "working"))):
            row.status, row.note = "stopped", "replaced by a newer basket"       # one plan at a time
        for o in b["orders"]:
            s.add(IndexExec(rebalance_id=b["rebalance_id"], account_id=b["account_id"], owner_id=user_id,
                            day=b["day"], symbol=o["symbol"], side=o["side"], qty=o["qty"], done=0,
                            ref_price=o["ltp"], cap=o["cap"], floor=o["floor"], blocks=o["blocks"], status="planned"))
        s.get(IndexRebalance, b["rebalance_id"]).basket_at = dt.datetime.now(dt.timezone.utc)
        s.commit()
    trading._audit(user_id, b["account_id"], "confirm", {"basket": b["rebalance_id"], "orders": len(b["orders"]),
                                                         "day": b["day"].isoformat()}, None,
                   f"index:{b['rebalance_id']}", "dhan")
    return {"planned": len(b["orders"]), "blocks": sum(len(o["blocks"]) for o in b["orders"]), "day": b["day"]}


def _book_fill(s, symbol: str, side: str, qty: int, price: float) -> None:
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding
    if qty <= 0:
        return
    h = s.scalar(sql(IndexHolding).where(IndexHolding.symbol == symbol)) or IndexHolding(symbol=symbol, qty=0, avg_price=0.0)
    if side == "BUY":
        cost = h.avg_price * h.qty + price * qty
        h.qty += qty
        h.avg_price = cost / h.qty if h.qty else 0.0
    else:
        h.qty = max(0, h.qty - qty)
    s.add(h)


def _settle(k, ex, blk: dict, s, cancel: bool) -> int:
    """Update one placed block from the broker; cancel it if asked and still open. Returns newly filled shares."""
    from . import trading
    state_, filled = trading._order_state(k, blk["order_id"])
    if cancel and state_ not in ("COMPLETE", "REJECTED", "CANCELLED"):
        try:
            k.cancel_order(variety="regular", order_id=blk["order_id"])
        except Exception as e:
            log.info("cancel %s: %s", blk["order_id"], e)
        state_, filled = trading._order_state(k, blk["order_id"])
        state_ = state_ if state_ == "COMPLETE" else "CANCELLED"
    filled = int(filled or (blk["qty"] if state_ == "COMPLETE" else 0))
    new = max(0, filled - int(blk.get("filled") or 0))
    if state_ in ("COMPLETE", "REJECTED", "CANCELLED"):
        blk["status"] = {"COMPLETE": "filled"}.get(state_, state_.lower())
    blk["filled"] = filled
    if new:
        _book_fill(s, ex.symbol, ex.side, new, blk.get("limit") or ex.ref_price)
        ex.done += new
    return new


def execute_due(now: dt.datetime | None = None, clients: dict | None = None) -> dict:
    """Every minute in market hours: settle placed blocks, cancel and roll the ones whose time has passed, place
    the blocks that are due (limit from the live price, inside the confirmed cap / floor), close the day at 15:20."""
    from sqlalchemy import select as sql
    from .kite.store import DhanAccount, IndexExec, Session
    from . import trading
    n = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    clients = clients if clients is not None else {}
    live_buys = state()["settings"]["live_buys"]
    out = {"placed": 0, "filled": 0, "closed": 0}
    problems: list[str] = []
    with Session() as s:
        ids = list(s.scalars(sql(IndexExec.id).where(IndexExec.day == n.date(),
                                                     IndexExec.status.in_(("planned", "working")))))
    for ex_id in ids:
        audits = []                                    # written after this stock's own commit (no nested writes)
        with Session() as s:
            ex = s.get(IndexExec, ex_id)
            with Session() as s2:
                acct = s2.get(DhanAccount, ex.account_id)
            try:
                k = clients.get(ex.account_id) or trading.client("dhan", ex.account_id,
                                                                 allow_orders=trading.orders_allowed("dhan"))
                clients[ex.account_id] = k
            except Exception as e:
                ex.note = f"Dhan not reachable: {e}"[:300]
                problems.append(f"{ex.symbol}: {ex.note}")
                audits.append((ex.owner_id, ex.account_id, "error", {"symbol": ex.symbol, "plan": ex.id},
                               {"error": ex.note}, f"index:{ex.rebalance_id}", "dhan"))
                s.commit()
                for a_ in audits:
                    trading._audit(*a_)
                continue
            blocks = [dict(b_) for b_ in ex.blocks]
            closing = n.time() >= dt.time(15, 20)
            due = [b_ for b_ in blocks if b_["status"] == "pending" and n.time() >= dt.time.fromisoformat(b_["at"])]
            for b_ in blocks:                          # settle what's out there; roll stale ones into the next due block
                if b_["status"] == "open":
                    stale = closing or bool(due)
                    out["filled"] += _settle(k, ex, b_, s, cancel=stale)
                    if stale and b_["status"] != "filled":
                        left = b_["qty"] - b_["filled"]
                        if due and left > 0:
                            due[0]["qty"] += left
                            b_["qty"] = b_["filled"]
            if ex.side == "BUY" and not live_buys and not closing:      # switched off: cancel what's open, send no more
                for b_ in blocks:
                    if b_["status"] == "open":
                        out["filled"] += _settle(k, ex, b_, s, cancel=True)
                ex.status, ex.note = "stopped", "Dhan index buys are off (Index settings)"
                ex.blocks = blocks
                s.commit()
                continue
            if closing:
                for b_ in blocks:
                    if b_["status"] == "pending":
                        b_["status"] = "skipped"
                ex.status = "done" if ex.done >= ex.qty else "partial"
                ex.note = ex.note if ex.done >= ex.qty else f"{ex.qty - ex.done} not filled by 15:20; left, not chased"
                out["closed"] += 1
                ex.blocks = blocks
                s.commit()
                continue
            ex.blocks = [dict(b_) for b_ in blocks]
            s.commit()                                  # don't hold the database while talking to the broker
            for b_ in due[:1]:                          # one block per stock per pass (spacing between orders)
                want = min(b_["qty"], ex.qty - ex.done)
                if want <= 0:
                    b_["status"] = "skipped"
                    continue
                if not trading.orders_allowed("dhan") or not acct or not acct.trading_enabled:
                    why = ("DHAN_ALLOW_ORDERS isn't 1 on the scheduler" if not trading.orders_allowed("dhan")
                           else "trading isn't enabled for this Dhan account")
                    ex.status, ex.note = "stopped", f"{why}; remaining blocks not sent"
                    problems.append(f"{ex.symbol}: {ex.note}")
                    audits.append((ex.owner_id, ex.account_id, "error", {"symbol": ex.symbol, "plan": ex.id},
                                   {"error": ex.note}, f"index:{ex.rebalance_id}", "dhan"))
                    break
                try:
                    q = trading.live_quote(k, f"NSE:{ex.symbol}")
                    ltp = float(q.get("last_price") or 0)
                    if ltp <= 0:
                        raise ValueError("Zerodha returned no price")
                except Exception as e:
                    ex.note = f"no live price at {b_['at']} (log in to Zerodha for prices): {e}"[:300]
                    problems.append(f"{ex.symbol}: {ex.note}")
                    audits.append((ex.owner_id, ex.account_id, "error", {"symbol": ex.symbol, "plan": ex.id},
                                   {"error": ex.note}, f"index:{ex.rebalance_id}", "dhan"))
                    continue
                limit = _tick(ltp * (1 + b_["offset"]))
                if ex.side == "BUY" and ex.cap:
                    limit = min(limit, ex.cap)
                if ex.side == "SELL" and ex.floor:
                    limit = max(limit, ex.floor)
                limit = in_band(limit, q)
                if (ex.side == "BUY" and ex.cap and limit > ex.cap) or (ex.side == "SELL" and ex.floor and limit < ex.floor):
                    b_["status"] = "skipped"
                    ex.note = f"{b_['at']}: today's circuit band is outside the price you confirmed"
                    continue
                params = dict(variety="regular", exchange="NSE", tradingsymbol=ex.symbol, transaction_type=ex.side,
                              quantity=int(want), product="CNC", order_type="LIMIT", price=limit, validity="DAY",
                              tag="kamao-index")
                try:
                    b_["order_id"] = str(k.place_order(**params))
                    b_.update(status="open", limit=limit, qty=int(want))
                    audits.append((ex.owner_id, ex.account_id, "place", params, {"order_id": b_["order_id"]},
                                   f"index:{ex.rebalance_id}", "dhan"))
                    out["placed"] += 1
                except Exception as e:
                    b_["tries"] = int(b_.get("tries") or 0) + 1
                    # an explicit Dhan refusal means no order exists, so a sell is safe to try again next minute;
                    # anything else (a timeout) may have gone through and is never repeated
                    again = ex.side == "SELL" and str(e).startswith("Dhan DH-") and b_["tries"] < 5
                    b_["status"] = "pending" if again else "error"
                    ex.note = f"{b_['at']} block rejected: {e}"[:300]
                    problems.append(f"{ex.symbol}: {ex.note}")
                    audits.append((ex.owner_id, ex.account_id, "error", params, {"error": str(e)},
                                   f"index:{ex.rebalance_id}", "dhan"))
                time.sleep(0.2)
            ex.status = "done" if ex.done >= ex.qty else ("working" if ex.status == "planned" else ex.status)
            ex.blocks = blocks
            s.commit()
        for a_ in audits:
            trading._audit(*a_)
    _heartbeat({**out, "plans": len(ids), "problems": problems[:5], "at": n.isoformat()})
    return out


def _hb_file():
    from .kite import settings as ks
    return ks.PRIVATE_DIR / "index_executor.json"


def _heartbeat(d: dict) -> None:
    """What the block executor did on its last pass (shown on the Index tab), keeping the last problem seen."""
    import json
    try:
        old = executor_status()
        if not d["problems"] and old.get("problems"):
            d["last_problem"] = old.get("last_problem") or {"at": old.get("at"), "problems": old["problems"]}
        elif d["problems"]:
            d["last_problem"] = {"at": d["at"], "problems": d["problems"]}
        else:
            d["last_problem"] = old.get("last_problem")
        _hb_file().write_text(json.dumps(d))
    except OSError:
        pass


def executor_status() -> dict:
    import json
    try:
        return json.loads(_hb_file().read_text())
    except (OSError, ValueError):
        return {}


def live(prices: dict[str, float] | None = None, kite=None) -> dict:
    """Live value of the paper index and of the Dhan book, and today's move of the four benchmarks."""
    from .kite.client import get_client
    st = state()
    p = st["paper"] or {}
    units, last = p.get("units") or {}, p.get("last") or {}
    book = _book()
    keys = [f"NSE:{x}" for x in set(units) | set(book)] + [f"{ex}:{sym}" for _, ex, sym in BENCHES]
    if prices is None:
        try:
            q = (kite or get_client()).quote(keys)
        except Exception as e:
            return {"error": f"{type(e).__name__}: {str(e)[:120]}"}
        prices = {k: float(v.get("last_price") or 0) for k, v in q.items()}
        prev = {k: float((v.get("ohlc") or {}).get("close") or 0) for k, v in q.items()}
    else:
        prev = {}
    close_val = float(p.get("cash", 0)) + sum(u * last.get(x, 0) for x, u in units.items())
    live_val = float(p.get("cash", 0)) + sum(u * prices.get(f"NSE:{x}", last.get(x, 0)) for x, u in units.items())
    from sqlalchemy import select as sql
    from .kite.store import IndexHolding, Session
    with Session() as s:
        cost = {h.symbol: h.avg_price for h in s.scalars(sql(IndexHolding)) if h.qty}
    book_val = sum(q_ * prices.get(f"NSE:{x}", 0) for x, q_ in book.items())
    book_cost = sum(q_ * cost.get(x, 0) for x, q_ in book.items())
    bench = {}
    for label, ex, sym in BENCHES:
        k_ = f"{ex}:{sym}"
        if prices.get(k_) and prev.get(k_):
            bench[label] = round((prices[k_] / prev[k_] - 1) * 100, 2)
    return {"nav": round(live_val, 3), "today_pct": round((live_val / close_val - 1) * 100, 2) if close_val else None,
            "book_value": round(book_val), "book_pnl": round(book_val - book_cost), "bench_today": bench,
            "at": dt.datetime.now(IST).strftime("%H:%M:%S")}


def summary() -> dict:
    from sqlalchemy import select as sql
    from .kite.store import IndexExec, IndexHolding, IndexNav, IndexRebalance, Session, init_db
    init_db()
    st = state()
    with Session() as s:
        rebs = list(s.scalars(sql(IndexRebalance).order_by(IndexRebalance.made_at.desc()).limit(15)))
        navs = list(s.scalars(sql(IndexNav).order_by(IndexNav.day)))
        book = list(s.scalars(sql(IndexHolding).where(IndexHolding.qty > 0)))
        execs = list(s.scalars(sql(IndexExec).order_by(IndexExec.day.desc(), IndexExec.id).limit(80)))
    cur = rebs[0] if rebs else None
    by = lambda key: (pd.DataFrame(cur.members).groupby(key).weight.sum().sort_values(ascending=False).round(4).to_dict()
                      if cur and cur.members else {})
    track = []
    if navs:
        first, lastn = navs[0], navs[-1]
        def ret(get, back):
            old = navs[max(0, len(navs) - 1 - back)] if back else first
            a, b = get(old), get(lastn)
            return round((b / a - 1) * 100, 2) if a and b else None
        rows = [("Kamao Index (paper)", lambda r: r.nav)]
        rows += [(lbl, (lambda l: lambda r: (r.benches or {}).get(l) or (r.bench if l == "NIFTY 50" else None))(lbl))
                 for lbl, _, _ in BENCHES]
        for lbl, get in rows:
            track.append({"name": lbl, "week": ret(get, 5), "month": ret(get, 21), "since": ret(get, 0)})
    chart = [{"d": r.day.isoformat(), "nav": r.nav, **{lbl: (r.benches or {}).get(lbl) for lbl, _, _ in BENCHES}}
             for r in navs[-260:]]
    return {"state": st, "current": cur, "history": rebs, "nav": navs, "book": book, "execs": execs,
            "by_sector": by("sector"), "by_bucket": by("bucket"), "track": track, "chart": chart,
            "scores": st.get("scores") or {}, "executor": executor_status()}
