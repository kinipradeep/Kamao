"""Learn from every recommendation, traded or not.

Every pick on the Recommendations page (short term, long term, day trade, buy-today-sell-tomorrow) is saved
as a trade idea with its entry, stop, target and holding period. After each close this module walks every
open idea forward through the real daily candles:
  target hit   -> win, return = target / entry - 1
  stop hit     -> loss (if stop and target fall on the same day we assume the stop: conservative)
  time exit    -> closed at the last allowed day's close (day trade: today's close; BTST: tomorrow's)
and records the return and R-multiple (return / risk taken). Then:
  * each setup (e.g. "20-day breakout on volume", "gap and go") gains or loses weight from its R-multiples,
    which re-ranks future picks (never changes risk limits, sizes or the confirm step);
  * the AI writes a short post-mortem on each closed pick; recent lessons go into every future AI review;
  * the track record (win rate, stop-outs, average return / R per list and per setup) is on the page.
"""
from __future__ import annotations
import datetime as dt
import logging
import pandas as pd
from sqlalchemy import select
from . import bot

log = logging.getLogger("track")
LABEL = {"short": "Short term", "long": "Long term", "intraday": "Day trade", "ishort": "Day-trade shorts",
         "btst": "Buy today, sell tomorrow"}


def _candles(symbols) -> dict[str, pd.DataFrame]:
    from .kite.sync import candles
    out = {}
    for sym in symbols:
        try:
            df = candles(sym, "day")
        except KeyError:
            continue
        if not df.empty:
            out[sym] = df
    return out


def _bars(days: int = 5) -> dict[str, pd.DataFrame]:
    """15-minute candles for open intraday ideas that carry a pick time, so they're scored only on what came after
    it. Downloaded when Zerodha is logged in; otherwise whatever is stored (else the daily candle, conservatively)."""
    from .kite.store import Session, TradeIdea
    since = dt.date.today() - dt.timedelta(days=days)
    with Session() as s:
        syms = sorted(set(s.scalars(select(TradeIdea.symbol).where(TradeIdea.r_multiple.is_(None),
                                                                     TradeIdea.horizon == 0,
                                                                     TradeIdea.made_at.is_not(None),
                                                                     TradeIdea.made_on >= since))))
    if not syms:
        return {}
    kite = None
    try:
        from .kite import auth
        from .kite.client import get_client
        kite = get_client() if auth.status()["logged_in"] else None
    except Exception:
        kite = None
    from .kite.sync import candles, sync_history
    out = {}
    for sym in syms:
        try:
            if kite is not None:
                sync_history(kite, sym, "15minute", start=since)
            df = candles(sym, "15minute")
        except Exception as e:
            log.info("15-minute candles %s: %s", sym, e)
            continue
        if len(df):
            out[sym] = df
    return out


def score_open(use_llm: bool = True, prices: dict | None = None) -> dict:
    """Close every matured idea against real prices, reward/penalise its setups, write post-mortems."""
    from .kite.store import Session, TradeIdea, init_db
    init_db()
    with Session() as s:
        syms = sorted(set(s.scalars(select(TradeIdea.symbol).where(TradeIdea.r_multiple.is_(None)))))
    if not syms:
        return {"closed": 0, "lessons": 0}
    prices = prices if prices is not None else _candles(syms)
    closed = bot.outcomes(prices, _bars())
    if closed:
        bot.learn(closed)
    lessons = 0
    if use_llm and closed:
        from . import recommend
        provs = recommend.providers()
        if provs:
            from .daily import headlines_for
            try:
                lessons = bot.write_lessons(closed, provs[0], headlines_for)
            except Exception as e:                       # lessons are a bonus; scoring already happened
                log.warning("post-mortems skipped: %s", e)
    log.info("scored %d matured picks, %d lessons", len(closed), lessons)
    return {"closed": len(closed), "lessons": lessons}


def _rows(days: int):
    from .kite.store import Recommendation, Session, TradeIdea, init_db
    init_db()
    since = dt.date.today() - dt.timedelta(days=days)
    with Session() as s:
        q = (select(Recommendation.horizon, Recommendation.run_on, Recommendation.symbol, TradeIdea)
             .join(TradeIdea, TradeIdea.id == Recommendation.idea_id).where(Recommendation.run_on >= since))
        return s.execute(q).all()


def _summary(ideas: list) -> dict:
    done = [i for i in ideas if i.r_multiple is not None]
    n = len(done)
    rets = [i.ret for i in done]
    return {"picks": len(ideas), "open": len(ideas) - n, "closed": n,
            "target": sum(i.outcome == "target" for i in done), "stop": sum(i.outcome == "stop" for i in done),
            "time": sum(i.outcome == "time" for i in done),
            "win_rate": (sum(r > 0 for r in rets) / n) if n else None,
            "avg_ret_pct": (sum(rets) / n * 100) if n else None,
            "avg_r": (sum(i.r_multiple for i in done) / n) if n else None,
            "taken": sum(i.taken_qty is not None for i in ideas)}


def record(days: int = 120) -> dict:
    """Track record per list and per setup, plus the latest closed and open picks."""
    rows = _rows(days)
    by_list: dict[str, list] = {}
    by_setup: dict[str, list] = {}
    seen = set()
    for horizon, run_on, sym, idea in rows:
        if (horizon, idea.id) in seen:
            continue
        seen.add((horizon, idea.id))
        by_list.setdefault(horizon, []).append(idea)
        for arm in idea.arms or []:
            if "+" not in arm:                           # AI-agreement arms are shown on the Learning page
                by_setup.setdefault((horizon, arm.split(":", 1)[-1]), []).append(idea)
    closed = sorted((r for r in rows if r[3].r_multiple is not None), key=lambda r: r[3].closed_on or r[1],
                    reverse=True)[:25]
    return {"lists": {h: _summary(v) for h, v in by_list.items()},
            "setups": sorted(({"horizon": h, "setup": k, **_summary(v)} for (h, k), v in by_setup.items()),
                             key=lambda x: (x["horizon"], -(x["avg_r"] if x["avg_r"] is not None else -9))),
            "recent": [{"horizon": h, "made_on": i.made_on, "symbol": sym, "outcome": i.outcome,
                        "ret_pct": i.ret * 100, "r": i.r_multiple, "closed_on": i.closed_on,
                        "taken": i.taken_qty is not None} for h, _, sym, i in closed]}


def open_status(rows) -> dict[int, dict]:
    """Live view of today's listed picks: latest close vs entry, and whether stop/target were touched."""
    ideas = [r.idea_id for r in rows if r.idea_id]
    if not ideas:
        return {}
    from .kite.store import Session, TradeIdea
    with Session() as s:
        got = {i.id: i for i in s.scalars(select(TradeIdea).where(TradeIdea.id.in_(ideas)))}
    px = _candles({i.symbol for i in got.values()})
    out = {}
    for iid, i in got.items():
        if i.r_multiple is not None:
            out[iid] = {"state": i.outcome, "ret_pct": i.ret * 100}
            continue
        d = px.get(i.symbol)
        if d is None:
            continue
        d = d.sort_values("date")
        after = d[pd.to_datetime(d.date).dt.date >= i.made_on]
        if after.empty:
            continue
        last = float(after.close.iloc[-1])
        ret = (1 - last / i.entry) if bot.is_short(i) else (last / i.entry - 1)
        out[iid] = {"state": "open", "ret_pct": ret * 100, "last": last}
    return out

