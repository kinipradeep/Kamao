"""Crowding and trap score (owner decision, 30 Dec 2026): who is on the other side of this trade, and can I get out?

A trap needs someone to sell to. These are the marks it leaves, each worth points out of 100:
  is everyone already in?          3+ upper-circuit closes in 60 sessions (25; 5+: 35), up 60% in 3 months (15; doubled: 25)
  why is it being bought?          trading at 5x normal for a week with no news and no filing (20)
  who is selling to me?            bulk / block deals are net selling of more than 2 normal days' trading (15), the same
                                   client buying and selling on 2+ occasions (10), institutions down 2+ points while the
                                   public went up (15)
  what do the insiders know?       promoter holding down 2+ points (15), pledged share up 2+ points (20)
Below 25 nothing, 25-49 a warning, 50 or more blocks a new buy. It never raises a score, never picks a stock and never sells
one. Something that can't be checked is listed as not checked: it adds no points, and it isn't a clean bill of health.
The weights are judgement, not fitted to past data; each pick's score is saved so they can be tested on live results.
"""
from __future__ import annotations
import datetime as dt
import logging
from dataclasses import dataclass, field
import pandas as pd
from sqlalchemy import select

log = logging.getLogger("crowding")
WARN, BLOCK = 25, 50
DEAL_DAYS, NEWS_DAYS = 30, 10


@dataclass
class Trap:
    score: int = 0
    why: list = field(default_factory=list)
    unchecked: list = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.score >= BLOCK

    @property
    def level(self) -> str:
        return "blocked" if self.blocked else "warning" if self.score >= WARN else "clear"

    def add(self, points: int, why: str) -> None:
        self.score, self.why = min(100, self.score + points), self.why + [why]


def price_marks(px: pd.DataFrame, t: Trap) -> tuple[bool, float]:
    """Adds what the candles show; returns (heavy trading?, a normal day's traded value in rupees)."""
    d = px.sort_values("date").tail(130)
    c, h, v = d.close.astype(float), d.high.astype(float), d.volume.astype(float)
    chg = c.pct_change(fill_method=None)
    band = pd.concat([(chg - b).abs() <= 0.0025 for b in (0.05, 0.10, 0.20)], axis=1).any(axis=1)
    ups = int((band & (c >= h * 0.9995)).tail(60).sum())
    if ups >= 3:
        t.add(35 if ups >= 5 else 25, f"{ups} upper-circuit closes in 60 sessions")
    if len(c) > 63 and c.iat[-64] > 0:
        run = c.iat[-1] / c.iat[-64] - 1
        if run >= 0.60:
            t.add(25 if run >= 1 else 15, f"up {run:.0%} in 3 months")
    usual = v.iloc[:-5].tail(60).median() if len(v) >= 40 else 0
    return bool(usual and v.tail(5).mean() >= 5 * usual), float((c * v).iloc[:-5].tail(60).median()) if len(v) >= 40 else 0.0


def facts(symbols: list[str], today: dt.date) -> dict:
    """News, filings, deals and shareholding for these stocks from the public-facts database."""
    from invplat.db import Company, Deal, Filing, News, Session, Shareholding
    since = dt.datetime.combine(today - dt.timedelta(days=NEWS_DAYS), dt.time(), dt.timezone.utc)
    want, out = set(symbols), {"news": set(), "news_ok": False, "deals": {}, "deals_ok": False, "holding": {}}
    with Session() as s:
        for syms, at in s.execute(select(News.symbols, News.published_at).where(News.published_at >= since)):
            out["news"] |= want & set(syms or [])
            out["news_ok"] |= at.date() >= today - dt.timedelta(days=4)
        out["news"] |= set(s.scalars(select(Filing.symbol).where(Filing.filed_at >= since, Filing.symbol.in_(symbols))))
        first = today - dt.timedelta(days=DEAL_DAYS)
        out["deals_ok"] = s.scalar(select(Deal.id).where(Deal.date >= today - dt.timedelta(days=10)).limit(1)) is not None
        for d in s.scalars(select(Deal).where(Deal.symbol.in_(symbols), Deal.date >= first, Deal.date <= today)):
            out["deals"].setdefault(d.symbol, []).append((d.date, d.client.strip().upper(), d.side, d.qty * d.price))
        for sym, r in s.execute(select(Company.nse_symbol, Shareholding).join(Company, Company.isin == Shareholding.isin)
                                .where(Company.nse_symbol.in_(symbols), Shareholding.quarter_end <= today)
                                .order_by(Shareholding.quarter_end)):
            out["holding"].setdefault(sym, []).append((r.quarter_end, r.promoter, r.pledged, r.fii, r.dii, r.public))
    return out


def deal_marks(deals: list[tuple], normal: float, t: Trap) -> None:
    net, both = 0.0, 0
    sides: dict[tuple, dict] = {}
    for day, client, side, value in deals:
        net += value if side == "B" else -value
        sides.setdefault((day, client), {}).setdefault(side, 0.0)
        sides[(day, client)][side] += value
    both = sum(1 for x in sides.values() if len(x) == 2 and min(x.values()) >= 0.5 * max(x.values()))
    if normal and -net > 2 * normal:
        t.add(15, f"big holders sold a net ₹{-net / 1e7:,.1f} cr in bulk and block deals")
    if both >= 2:
        t.add(10, f"the same client bought and sold in size {both} times")


def holding_marks(rows: list[tuple], today: dt.date, t: Trap) -> bool:
    """Compares the two newest quarters. False when there is nothing to compare."""
    if len(rows) < 2 or (today - rows[-1][0]).days > 200 or (rows[-1][0] - rows[-2][0]).days > 200:
        return False
    (_, p0, e0, f0, d0, u0), (_, p1, e1, f1, d1, u1) = rows[-2], rows[-1]
    move = lambda a, b: None if a is None or b is None else b - a
    if (x := move(p0, p1)) is not None and x <= -2:
        t.add(15, f"promoters' holding fell {-x:.1f} points in the latest quarter")
    if (x := move(e0, e1)) is not None and x >= 2:
        t.add(20, f"pledged promoter shares rose {x:.1f} points")
    if None not in (f0, d0, f1, d1, u0, u1) and (f1 + d1) - (f0 + d0) <= -2 and u1 > u0:
        t.add(15, f"institutions cut {(f0 + d0) - (f1 + d1):.1f} points while the public bought")
    return p1 is not None and p0 is not None


def check(symbols, today: dt.date | None = None, prices: dict[str, pd.DataFrame] | None = None) -> dict[str, Trap]:
    """{symbol: Trap}. prices: {symbol: daily candles}; loaded from the store when not given."""
    symbols = list(dict.fromkeys(symbols))
    today = today or dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    if not symbols:
        return {}
    try:
        f = facts(symbols, today)
    except Exception as e:                              # the public database is away: only the candles can speak
        log.warning("trap facts unavailable: %s", e)
        f = None
    out = {}
    for sym in symbols:
        t = out[sym] = Trap()
        px = prices.get(sym) if prices is not None else _candles(sym)
        heavy, normal = False, 0.0
        if px is None or len(px) < 40:
            t.unchecked.append("price history")
        else:
            px = px[pd.to_datetime(px.date).dt.date <= today]
            heavy, normal = price_marks(px, t)
        if f is None:
            t.unchecked += ["news", "bulk deals", "shareholding"]
            continue
        if not f["news_ok"]:
            t.unchecked.append("news")
        elif heavy and sym not in f["news"]:
            t.add(20, "trading at 5x normal for a week with no news or filing")
        if not f["deals_ok"]:
            t.unchecked.append("bulk deals")
        deal_marks(f["deals"].get(sym, []), normal, t)
        if not holding_marks(f["holding"].get(sym, []), today, t):
            t.unchecked.append("shareholding change")
    return out


def _candles(sym: str) -> pd.DataFrame | None:
    from .kite.sync import candles
    try:
        return candles(sym, "day")
    except KeyError:
        return None


def blocked(symbols, today: dt.date | None = None, prices=None) -> dict[str, list[str]]:
    """{symbol: reasons} for the ones a new buy must not go into."""
    return {s: [f"possible trap ({t.score}/100): {w}" for w in t.why[:1]] + t.why[1:]
            for s, t in check(symbols, today, prices).items() if t.blocked}
