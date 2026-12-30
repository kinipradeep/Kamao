"""Portfolio risk desk (owner decision, 30 Dec 2026): what could this whole book lose, and can it get out?

Per-stock rules can't see that ten holdings are one bet. The desk forecasts risk from daily candles (never returns) and
may shrink or block a buy. It never enlarges one and never picks a stock.
  * volatility    exponentially weighted (0.94 and 0.97, the higher of the two), so it reacts within days
  * co-movement   correlation of volatility-adjusted returns over a year, pulled 25% towards the average because
                  measured correlations are noisy
  * bad day       expected shortfall: the average loss on the worst 1 day in 40. Past days are replayed at today's
                  volatility; the normal-curve figure is used instead when it is higher
  * groups        stocks whose measured correlation is about 0.7 or more count as one bet
  * lock scenario the three largest positions fall 40% while locked at their lower circuits (it happened here)
  * way out       days to sell at 10% of a normal day's trading
A stock with under 120 usable days is "unknown": it is assumed to be very volatile, and no new money goes into it.
A forecast from the past can't foresee a new kind of shock, which is why the lock scenario doesn't depend on it.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
from dataclasses import dataclass, field
import numpy as np
import pandas as pd

log = logging.getLogger("riskdesk")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
MIN_DAYS, WINDOW, CORR_DAYS = 120, 500, 250
TAIL = 0.025                                   # the worst 1 day in 40
ES_NORMAL = 2.338                              # expected shortfall of a normal curve at that tail, in volatilities
UNKNOWN_VOL, UNKNOWN_CORR = 0.04, 0.5
SAME_BET, LOCK_FALL, ADV_SHARE = 0.60, 0.40, 0.10      # 0.60 after the pull to the average is about 0.7 as measured
INDEX = {"bad_day": 0.03, "group": 0.25, "lock": 0.08}
POT = {"group": 0.40, "lock": None}            # the pot's own daily loss stop is its bad-day limit


@dataclass
class Model:
    vol: pd.Series                             # today's daily volatility
    corr: pd.DataFrame
    past: pd.DataFrame                         # past returns restated at today's volatility
    unknown: set = field(default_factory=set)
    value: pd.Series | None = None             # a normal day's traded value, rupees


def clean_returns(C: pd.DataFrame) -> pd.DataFrame:
    """Daily returns; a one-day fall that matches a split or bonus ratio is dropped, not counted as a loss."""
    r = C.pct_change(fill_method=None)
    split = pd.DataFrame(False, index=r.index, columns=r.columns)
    for k in (2 / 3, 1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 10):
        split |= (r <= -0.30) & ((1 + r) / k - 1).abs().le(0.04)
    return r.mask(split)


def _vol(r: pd.DataFrame) -> pd.DataFrame:
    a = (r ** 2).ewm(alpha=0.06, min_periods=20).mean()
    b = (r ** 2).ewm(alpha=0.03, min_periods=20).mean()
    return np.sqrt(np.maximum(a, b)).clip(lower=0.002)


def build(C: pd.DataFrame, V: pd.DataFrame | None = None, symbols=None) -> Model:
    """The risk model as of the last row of C, using only rows up to it."""
    symbols = list(dict.fromkeys(symbols if symbols is not None else C.columns))
    C = C.reindex(columns=symbols).tail(WINDOW + 1)
    r = clean_returns(C)
    known = [s for s in symbols if r[s].notna().sum() >= MIN_DAYS and r[s].tail(10).notna().any()]
    v = _vol(r)
    now = v.ffill().iloc[-1] if len(v) else pd.Series(np.nan, index=symbols)
    z = (r / v.shift(1)).clip(-8, 8)
    vol = now.where(now.index.isin(known), UNKNOWN_VOL).fillna(UNKNOWN_VOL)
    corr = pd.DataFrame(UNKNOWN_CORR, index=symbols, columns=symbols)
    if known:
        c = z[known].tail(CORR_DAYS).corr(min_periods=60)
        off = c.to_numpy()[~np.eye(len(known), dtype=bool)]
        avg = float(np.nanmean(off)) if len(off) and np.isfinite(off).any() else 0.3
        corr.loc[known, known] = 0.75 * c.fillna(avg) + 0.25 * avg
    m = corr.to_numpy(copy=True)
    np.fill_diagonal(m, 1.0)
    val = None
    if V is not None and len(C):
        val = (C * V.reindex(index=C.index, columns=symbols)).tail(20).median()
    return Model(vol, pd.DataFrame(m, symbols, symbols), z[known] * vol[known], set(symbols) - set(known), val)


def bad_day(w: pd.Series, m: Model) -> float:
    """Average loss, as a fraction of the book, on the worst 1 day in 40. Shorts have negative weights."""
    w = w[w != 0].astype(float)
    if w.empty:
        return 0.0
    x = w * m.vol[w.index]
    sigma = math.sqrt(max(float(x @ m.corr.loc[w.index, w.index] @ x), 0.0))
    out = ES_NORMAL * sigma
    have = [s for s in w.index if s in m.past.columns]
    if have:
        p, there = m.past[have], m.past[have].notna()
        share = there.mul(w[have].abs(), axis=1).sum(axis=1) / w.abs().sum()
        days = (p.fillna(0) @ w[have] / share.where(share >= 0.8)).dropna()
        if len(days) >= 200:
            out = max(out, -float(days.nsmallest(max(1, math.ceil(TAIL * len(days)))).mean()))
    return out


def groups(w: pd.Series, m: Model) -> list[tuple[list[str], float]]:
    """Positions that behave like one bet: [(symbols, combined size)], largest first. A long and a short on two
    stocks that move together offset each other, so they aren't a group."""
    names, seen, out = list(w[w != 0].index), set(), []
    for s in sorted(names, key=lambda x: -abs(w[x])):
        mates = _mates(s, names, w, m)
        if len(mates) > 1 and frozenset(mates) not in seen:
            seen.add(frozenset(mates))
            out.append((mates, float(w[mates].abs().sum())))
    return sorted(out, key=lambda g: -g[1])


def _mates(s, names, w, m) -> list[str]:
    return [x for x in names if x == s or (x not in m.unknown and s not in m.unknown
                                           and m.corr.at[s, x] * np.sign(w[s]) * np.sign(w[x]) >= SAME_BET)]


def lock_loss(w: pd.Series, n: int = 3) -> float:
    return float(w.clip(lower=0).nlargest(n).sum() * LOCK_FALL)


def exit_days(w: pd.Series, m: Model, capital: float) -> pd.Series:
    if m.value is None:
        return pd.Series(np.nan, index=w.index)
    return w.abs() * capital / (m.value.reindex(w.index).where(lambda x: x > 0) * ADV_SHARE)


def _largest_ok(f, ok) -> pd.Series:
    """The biggest step k in 0..1 for which ok(f(k)); 0 when none is."""
    if ok(f(1.0)):
        return f(1.0)
    lo, hi = 0.0, 1.0
    for _ in range(25):
        k = (lo + hi) / 2
        lo, hi = (k, hi) if ok(f(k)) else (lo, k)
    return f(lo)


def limit(target: pd.Series, m: Model, limits: dict, capital: float, base: pd.Series | None = None
          ) -> tuple[pd.Series, list[str]]:
    """Shrink what is being added until the whole book is inside the limits. base: what is already held and stays
    (never changed here). No weight comes back larger than it went in."""
    target = target.astype(float)
    base = (base if base is not None else pd.Series(dtype=float)).reindex(target.index).fillna(0.0)
    add, notes = target - base, []
    if not (add.abs() > 1e-12).any():
        return target, notes
    new = lambda: [s for s in add.index if abs(add[s]) > 1e-12]
    if blind := [s for s in new() if s in m.unknown]:
        add[blind] = 0.0
        notes.append("not enough price history to measure risk: " + ", ".join(sorted(blind)))
    if m.value is not None and capital > 0:
        room = (m.value.reindex(add.index).fillna(0.0) * ADV_SHARE / capital - base.abs()).clip(lower=0)
        if thin := [s for s in new() if abs(add[s]) > room[s] + 1e-9]:
            add[thin] = np.sign(add[thin]) * room[thin]
            notes.append("too big to sell in a day: " + ", ".join(sorted(thin)))
    cut: set[str] = set()
    for s in sorted(new(), key=lambda x: -abs(add[x])):
        w = base + add
        mates = _mates(s, list(w[w != 0].index), w, m)
        over = float(w[mates].abs().sum()) - limits["group"]
        size = float(add[mates].abs().sum())
        if len(mates) > 1 and over > 1e-9 and size > 0:
            add[mates] *= max(0.0, 1 - over / size)
            cut |= set(mates)
    if cut:
        notes.append(f"these move together, so they share one {limits['group']:.0%} limit: " + ", ".join(sorted(cut)))
    if limits.get("lock") and lock_loss(base + add) > limits["lock"] + 1e-9:
        top = float((base + add).max())
        w = _largest_ok(lambda k: np.minimum(base + add, np.maximum(base, k * top)), lambda x: lock_loss(x) <= limits["lock"])
        add = w - base
        notes.append(f"largest positions cut: three of them locked and down {LOCK_FALL:.0%} would cost over {limits['lock']:.0%}")
    before = bad_day(base + add, m)
    if before > limits["bad_day"] + 1e-9:
        step = add
        w = _largest_ok(lambda k: base + step * k, lambda x: bad_day(x, m) <= limits["bad_day"])
        add = w - base
        notes.append(f"a bad day would cost {before:.1%} against a {limits['bad_day']:.1%} limit: "
                     + ("buys shrunk" if add.abs().sum() > 1e-6 else "no buys"))
    return base + add, notes


# ------------------------------------------------------------------ live use
_CACHE: dict = {}


def load(symbols, today: dt.date | None = None) -> Model:
    """The model for these stocks from the stored daily candles (kept for the day)."""
    from . import kindex
    today = today or dt.datetime.now(IST).date()
    key = (today, dt.datetime.now(IST).hour, tuple(sorted(set(symbols))))
    if key not in _CACHE:
        if len(_CACHE) > 60:
            _CACHE.clear()
        C, V = kindex.load_prices(list(key[2]))
        _CACHE[key] = build(C, V, key[2])
    return _CACHE[key]


def pot_qty(held: list[tuple[str, float]], symbol: str, side: str, qty: int, price: float, pot: float,
            daily_loss_pct: float, live: bool) -> tuple[int, str]:
    """How many shares of an Autopilot entry the pot can carry. held: [(symbol, signed value)] open in this mode.
    Real money needs a measured risk; paper goes ahead without one so it can keep learning."""
    base = pd.Series(dtype=float)
    for s, v in held:
        base[s] = base.get(s, 0.0) + v / pot
    sign = -1 if side == "SELL" else 1
    target = base.copy()
    target[symbol] = target.get(symbol, 0.0) + sign * qty * price / pot
    try:
        m = load(target.index)
    except Exception as e:
        log.warning("risk model unavailable: %s", e)
        return (0, "risk can't be measured") if live else (qty, "")
    if symbol in m.unknown:
        return (0, "not enough price history to measure risk") if live else (qty, "")
    w, notes = limit(target, m, {**POT, "bad_day": daily_loss_pct / 100}, pot, base)
    n = math.floor(abs(w[symbol] - base.get(symbol, 0.0)) * pot / price + 1e-6)
    return min(qty, n), "; ".join(notes)


def fit_buys(orders: list[dict], book: dict[str, int], prices: dict[str, float], capital: float, limits: dict
             ) -> list[str]:
    """Cut the BUY quantities of an index basket so the book it leads to is inside the limits. A sell that is
    locked at its lower circuit is counted as still held. Changes the orders in place; returns the reasons."""
    buys = [o for o in orders if o["side"] == "BUY"]
    if not buys:
        return []
    held = dict(book)
    for o in orders:
        if o["side"] == "SELL" and not o.get("locked"):
            held[o["symbol"]] = held.get(o["symbol"], 0) - o["qty"]
    base = pd.Series({s: q * prices.get(s, 0.0) / capital for s, q in held.items() if q > 0}, dtype=float)
    target = base.copy()
    for o in buys:
        target[o["symbol"]] = target.get(o["symbol"], 0.0) + o["qty"] * o["ltp"] / capital
    w, notes = limit(target, load(target.index), limits, capital, base)
    for o in buys:
        o["asked"] = o["qty"]
        o["qty"] = min(o["qty"], math.floor((w[o["symbol"]] - base.get(o["symbol"], 0.0)) * capital / o["ltp"] + 1e-6))
    return notes


# ------------------------------------------------------------------ the page
def breaches(w: pd.Series, C: pd.DataFrame, days: int = 250) -> dict | None:
    """Does the forecast hold up? How often this book would have lost more than its 1-in-40 line in the last year,
    each day's line set from the days before it."""
    names = [s for s in w.index if s in C.columns]
    r = clean_returns(C[names]).dropna(how="all") if names else pd.DataFrame()
    if len(r) < 100:
        return None
    p = (r.fillna(0) @ w[names]).to_frame("p")
    line = 1.96 * _vol(p).p.shift(1)
    x = (p.p < -line)[line.notna()].tail(days)
    if len(x) < 60:
        return None
    from scipy.stats import binom
    n = int(x.sum())
    return {"days": len(x), "breaches": n, "expected": round(len(x) * TAIL, 1), "ok": n <= int(binom.ppf(0.95, len(x), TAIL))}


def report(name: str, values: dict[str, float], capital: float, limits: dict, C: pd.DataFrame, V: pd.DataFrame) -> dict | None:
    """One book for the page. values: {symbol: signed rupees}."""
    w = pd.Series({s: v / capital for s, v in values.items() if v}, dtype=float) if capital else pd.Series(dtype=float)
    if w.empty:
        return None
    m = build(C, V, w.index)
    bd, out = bad_day(w, m), exit_days(w, m, capital)
    alone = {s: float(bad_day(w, m) - bad_day(w.drop(s), m)) for s in w.index}
    slow = {s: round(float(d), 1) for s, d in out.items() if pd.notna(d) and d > 1}
    warn = []
    if limits.get("bad_day") and bd > limits["bad_day"]:
        warn.append(f"a bad day could cost {bd:.1%}, over the {limits['bad_day']:.1%} limit")
    gs = groups(w, m)
    if limits.get("group"):
        warn += [f"{', '.join(g[:6])} move together and add up to {x:.0%}" for g, x in gs[:3] if x > limits["group"]]
    if slow:
        warn.append("slow to sell: " + ", ".join(f"{s} ({d} days)" for s, d in slow.items()))
    if m.unknown:
        warn.append("risk assumed, not measured (short history): " + ", ".join(sorted(m.unknown)))
    return {"name": name, "capital": capital, "invested": float(w.abs().sum()), "n": len(w), "bad_day": bd,
            "bad_day_rs": bd * capital, "limit": limits.get("bad_day"), "lock": lock_loss(w), "lock_rs": lock_loss(w) * capital,
            "groups": [(g, x) for g, x in gs[:5]], "warn": warn, "check": breaches(w, C),
            "top": sorted(({"symbol": s, "weight": float(w[s]), "vol": float(m.vol[s]), "adds": a, "days": out.get(s)}
                           for s, a in alone.items()), key=lambda x: -x["adds"])[:10]}


def weather(bench: pd.Series) -> dict | None:
    """Is the market calm or nervous? Today's NIFTY volatility against its own history."""
    if bench is None or len(bench) < 250:
        return None
    v = _vol(bench.pct_change().to_frame("x")).x.dropna()
    rank = float((v <= v.iat[-1]).mean())
    return {"vol": float(v.iat[-1] * math.sqrt(252)), "rank": rank,
            "word": "calm" if rank < 0.4 else "normal" if rank < 0.8 else "nervous"}


def summary() -> dict:
    """Every book the owner has, one by one and all real money together, with trap scores."""
    from . import autopilot, crowding, kindex
    from .kite.sync import holdings_frame
    st, last = kindex.state(), kindex.latest_rebalance()
    books: list[tuple] = []
    try:
        h = holdings_frame()
        mine = {} if h.empty else h.groupby("tradingsymbol").value.sum().to_dict()
    except Exception as e:
        log.info("holdings unavailable: %s", e)
        mine = {}
    book = kindex._book()
    pots = [autopilot.state(), autopilot.dhan_pot()]
    pos = {mode: autopilot.positions(mode, ("open",)) for mode in ("paper", "live", "dhan")}
    target = {x["symbol"]: x["weight"] * st["capital"] for x in last.members} if last else {}
    syms = set(target) | set(mine) | set(book) | {p.symbol for v in pos.values() for p in v}
    C, V = kindex.load_prices(sorted(syms)) if syms else (pd.DataFrame(), pd.DataFrame())
    ltp = {s: float(C[s].dropna().iat[-1]) for s in C.columns if C[s].notna().any()}
    cost = kindex.book_costs()
    real = {s: q * ltp.get(s, cost.get(s, 0.0)) for s, q in book.items()}
    idx = index_limits(st["settings"])
    books.append(("Kamao Index (target)", target, st["capital"], idx))
    books.append(("Index shares on Dhan", real, st["capital"], idx))
    everything: dict[str, float] = {}
    for mode, label in (("paper", "Autopilot, paper"), ("live", "Autopilot, Zerodha"), ("dhan", "Autopilot, Dhan")):
        pst = pots[1] if mode == "dhan" else pots[0]
        vals: dict[str, float] = {}
        for p in pos[mode]:
            vals[p.symbol] = vals.get(p.symbol, 0.0) + p.qty * ltp.get(p.symbol, p.entry) * (-1 if p.side == "SELL" else 1)
        if pst:
            books.append((label, vals, pst.pot, {**POT, "bad_day": pst.daily_loss_pct / 100}))
        if mode == "dhan":
            for s, v in vals.items():
                everything[s] = everything.get(s, 0.0) + v
    for src in (mine, real):                             # Zerodha holdings already include its Autopilot delivery shares
        for s, v in src.items():
            everything[s] = everything.get(s, 0.0) + v
    books.insert(0, ("All real money", everything, sum(abs(v) for v in everything.values()), {"group": 0.25}))
    out = [r for b in books if (r := report(*b, C, V))]
    traps = crowding.check(sorted(syms), dt.datetime.now(IST).date()) if syms else {}
    return {"books": out, "weather": weather(kindex.bench_series()), "traps": traps, "symbols": sorted(syms),
            "asof": C.index[-1].date() if len(C) else None}


def index_limits(conf: dict) -> dict:
    return {**INDEX, "bad_day": conf["risk_bad_day"]}
