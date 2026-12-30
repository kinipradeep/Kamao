"""Autopilot: trades a fixed pot by itself, in paper and (switched on by the owner) with a capped slice of
real money on the admin's OWN Zerodha account. Runs every minute in market hours (scheduler).

Where trades come from
  swing     today's short-term list (scanner + AI review), entered 09:25-10:00
  intraday  the day-trade list: the 09:25 picks until 10:30, and picks added by the rolling scan (every 10 min
            until 14:30) within 30 minutes of being picked; closed by 15:15 (MIS). Picks after 11:00 (midday /
            afternoon slots) use real money only if that slot's own lab test passed; paper always trades them
  btst      the 15:00 buy-today-sell-tomorrow list, entered 15:00-15:20, sold next morning 09:20-09:40
  momentum  first trading day of the month after 09:30: top stocks by 6-month strength (skipping the last
            month) above their 200-day average; held until they drop out of the top 20
  intraday_short  the 09:25 day-trade SHORT list (only made on weak days), entered 09:25-10:30 by selling first
            (MIS), bought back by 15:15. Shorts have their own limits on top of the pot's: paper and live
            switches (live is a separate opt-in), risk per short (default 0.25% of the pot, never above the
            pot's risk per trade), max open shorts (1), all open shorts <= short_exposure_pct of the pot (20%),
            and a shorts-only daily stop (1% of the pot). The account must allow short selling and each short
            stays under its max short order value (trading.py). Live shorts also need their own lab strategy
            (intraday_orb_short) to pass. A stop-loss BUY order goes in as soon as the short fills.
Filters: list score >= 45, no AI "avoid", no results/board meeting due, not at the upper circuit, one position
per stock, per-style and overall position caps, entries start no earlier than 09:25 (the opening minutes
belong to faster players), stops nudged below obvious round numbers. Exception (owner decision, Dec 2026): a
day-trade pick that came from a Chartink alert ("DT"/"DS" scans, analysed from 09:15) may be entered from 09:16;
before 09:25 real money needs the lab's intraday_open_inside(_short) test to pass, otherwise only paper trades it.
Pots: the Zerodha pot (paper + "live" mode) and, if a Dhan account is linked, a separate Dhan pot (mode
"dhan", real money only; the shared paper book already covers testing). Each pot has its own size, limits,
daily stop, drawdown kill, ladder and live switch; entries use the same decisions. Prices always come from
Zerodha.
Decision engine (decide.py): each candidate is weighed on everything Kamao knows - other lists, your Chartink
alerts and screens, the forecast, the AI reviews, each setup's real track record and the market regime - into
P(win) after costs and expected value in R. Only trades with P(win) >= break-even + 5 points and EV >= +0.10 R
go live, best EV first, sized by quarter-Kelly on that P(win) (never above the risk-per-trade limit). Paper also
takes "explore" trades with EV >= 0 so it keeps learning while live waits for a proven edge.

Hard limits (code + settings; the learning loop can't change them)
  * the pot (default ₹50,000); real orders only use pot x live_fraction (starts at 10%)
  * risk per trade <= risk_per_trade_pct of the pot (0.5%), scaled down by a quarter-Kelly estimate from the
    style's own closed trades, by market regime (NIFTY under its 200-day average or a volatility spike) and to
    zero for a style whose Kelly estimate is negative
  * <= 20% of the pot in one stock, <= max_positions open per mode
  * daily stop: today's profit and loss <= -daily_loss_pct of the pot -> no new trades until tomorrow
  * drawdown stop: equity <= peak - max_drawdown_pct of the pot -> live mode switched OFF until the owner
    switches it back on (paper carries on)
  * live only for styles whose newest lab backtest passed (after costs); paper always runs
  * every live entry gets an exchange-side stop (GTT for delivery, SL order for intraday) once it fills
  * scale ladder: after every 20 closed live trades, live_fraction steps 10% -> 25% -> 50% -> 100% if the last
    20 made money (profit factor >= 1.2) and drawdown is under half the limit; it steps back after a losing 20
Trailing stops (trail.py): the stop only ever tightens. At +1R it moves to breakeven plus costs; past +1.5R it
follows the price (intraday: last 15-minute low or VWAP; delivery: 10-day low or 2.5 ATR under the best price).
A style trails (paper and real money alike, so paper shows what real money would do) only if the lab's trailing
version passed and beat its fixed exits out of sample; the broker's stop (SL order / GTT / Forever order) is moved in place.

Every action is in the activity log and the Autopilot page.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
from dataclasses import dataclass
import pandas as pd
from sqlalchemy import func, select
from . import costs, lab, safety
from .kite.store import AutoPosition, AutoState, KiteAccount, PrivateUser, Recommendation, Session, init_db

log = logging.getLogger("autopilot")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
STYLE_CAP = {"swing": 2, "intraday": 2, "btst": 2, "momentum": 3, "intraday_short": 1}
LONG_STYLES = ("swing", "momentum", "intraday", "btst")              # chosen with the style boxes
SHORT = "intraday_short"                                              # switched by the shorts settings
LADDER = [0.10, 0.25, 0.50, 1.00]
WINDOWS = {"swing": (dt.time(9, 25), dt.time(10, 0)), "intraday": (dt.time(9, 25), dt.time(14, 30)),
           "btst": (dt.time(15, 0), dt.time(15, 20)), "momentum": (dt.time(9, 30), dt.time(11, 0)),
           SHORT: (dt.time(9, 25), dt.time(14, 30))}
EARLY_FROM, EARLY_UNTIL = dt.time(9, 16), dt.time(9, 25)   # Chartink opening picks only (see above)
OPEN_PICKS_UNTIL = dt.time(10, 30)                     # the 09:25 list's entry window, as before
PICK_FRESH = dt.timedelta(minutes=30)                  # a later pick is entered within 30 min of being made, or not at all
LIST_FOR = {"swing": "short", "intraday": "intraday", "btst": "btst", SHORT: "ishort"}
LAB_FOR = {"swing": ("swing_breakout", "swing_pullback"), "intraday": ("intraday_orb",), "btst": ("btst_strong_close",),
           "momentum": ("momentum_6m",), SHORT: ("intraday_orb_short",)}
LIVE = {"live": "zerodha", "dhan": "dhan"}             # real-money modes -> broker
POT_MODES = {"zerodha": ("paper", "live"), "dhan": ("dhan",)}
MIN_SCORE = 45.0                                       # the decision engine does the real filtering
ENTRY_SLIP = 0.002                                     # marketable limit: up to 0.2% above last price


# ------------------------------------------------------------------ state
def _account_model(broker: str):
    from .kite.store import DhanAccount
    return DhanAccount if broker == "dhan" else KiteAccount


def state(broker: str = "zerodha") -> AutoState:
    init_db()
    with Session() as s:
        st = s.scalar(select(AutoState).where(AutoState.broker == broker).limit(1))
        if st is None:
            admin = s.scalar(select(PrivateUser).where(PrivateUser.role == "admin"))
            M = _account_model(broker)
            acct = s.scalar(select(M).where(M.owner_id == admin.id)) if admin else None
            st = AutoState(broker=broker, account_id=acct.id if acct else None, peak_equity={})
            if broker == "dhan":
                st.paper_on = False                     # the shared paper book lives in the Zerodha pot
            s.add(st)
            s.commit()
        elif st.account_id is None:                    # account linked after the pot was created
            admin = s.scalar(select(PrivateUser).where(PrivateUser.role == "admin"))
            M = _account_model(broker)
            acct = s.scalar(select(M).where(M.owner_id == admin.id)) if admin else None
            if acct:
                st.account_id = acct.id
                s.commit()
        return st


def dhan_pot() -> AutoState | None:
    """The Dhan pot, only once the admin has a Dhan account linked."""
    from .kite.store import DhanAccount
    init_db()
    with Session() as s:
        admin = s.scalar(select(PrivateUser).where(PrivateUser.role == "admin"))
        if not admin or not s.scalar(select(DhanAccount.id).where(DhanAccount.owner_id == admin.id)):
            return None
    return state("dhan")


def update(broker: str = "zerodha", **kw) -> AutoState:
    from . import accounts
    with Session() as s:
        st = s.scalar(select(AutoState).where(AutoState.broker == broker).limit(1))
        for k, v in kw.items():
            setattr(st, k, v)
        st.updated_at = dt.datetime.now(dt.timezone.utc)
        accounts.audit(s, None, "autopilot", None,
                       (f"[{broker}] " + ", ".join(f"{k}={v}" for k, v in kw.items()))[:500])
        s.commit()
        return st


def _owner(st: AutoState) -> int | None:
    if not st.account_id:
        return None
    with Session() as s:
        a = s.get(_account_model(st.broker or "zerodha"), st.account_id)
        return a.owner_id if a else None


# ------------------------------------------------------------------ accounting
def positions(mode: str, status=("pending", "open")) -> list[AutoPosition]:
    with Session() as s:
        return s.scalars(select(AutoPosition).where(AutoPosition.mode == mode, AutoPosition.status.in_(status))).all()


def realized(mode: str, since: dt.date | None = None) -> float:
    with Session() as s:
        q = select(func.coalesce(func.sum(AutoPosition.pnl), 0.0)).where(AutoPosition.mode == mode,
                                                                          AutoPosition.status == "closed")
        if since:
            q = q.where(AutoPosition.closed_at >= dt.datetime.combine(since, dt.time(), IST))
        return float(s.scalar(q) or 0.0)


def _short(p) -> bool:
    return (getattr(p, "side", None) or "BUY") == "SELL"


def _pnl(p, price: float) -> tuple[float, float]:
    """(gross, charges) for closing p at price; a short sold at entry and buys back at price."""
    prod = costs.product_for(p.style, p.product)
    if _short(p):
        return (p.entry - price) * p.qty, costs.round_trip(price * p.qty, p.entry * p.qty, prod)
    return (price - p.entry) * p.qty, costs.round_trip(p.entry * p.qty, price * p.qty, prod)


def unrealized(mode: str, ltp: dict[str, float], shorts_only: bool = False) -> float:
    total = 0.0
    for p in positions(mode, ("open",)):
        px = ltp.get(p.symbol)
        if px and (_short(p) or not shorts_only):
            g, ch = _pnl(p, px)
            total += g - ch
    return total


def short_realized(mode: str, since: dt.date) -> float:
    with Session() as s:
        return float(s.scalar(select(func.coalesce(func.sum(AutoPosition.pnl), 0.0)).where(
            AutoPosition.mode == mode, AutoPosition.status == "closed", AutoPosition.side == "SELL",
            AutoPosition.closed_at >= dt.datetime.combine(since, dt.time(), IST))) or 0.0)


def exposure(mode: str, shorts_only: bool = False) -> float:
    return sum(p.entry * p.qty for p in positions(mode) if _short(p) or not shorts_only)


def _close(p: AutoPosition, price: float, reason: str, now: dt.datetime, s) -> None:
    gross, ch = _pnl(p, price)
    p.status, p.exit_price, p.exit_reason, p.closed_at = "closed", round(price, 2), reason, now
    p.gross_pnl, p.charges, p.pnl = round(gross, 2), round(ch, 2), round(gross - ch, 2)


# ------------------------------------------------------------------ sizing (Kelly, regime, round numbers)
def kelly_fraction(style: str, mode: str = "paper", min_trades: int = 20) -> float | None:
    """Kelly f* = W - (1 - W) / R from the style's own closed trades; None until there are enough."""
    with Session() as s:
        pnls = [x for x in s.scalars(select(AutoPosition.pnl).where(AutoPosition.style == style, AutoPosition.status == "closed",
                                                                     AutoPosition.mode.in_(("paper", "live", "dhan"))))
                if x is not None]
    if len(pnls) < min_trades:
        return None
    wins, losses = [x for x in pnls if x > 0], [-x for x in pnls if x <= 0]
    if not wins:
        return -1.0
    if not losses:
        return 1.0
    w, r = len(wins) / len(pnls), (sum(wins) / len(wins)) / (sum(losses) / len(losses))
    return w - (1 - w) / r


def regime(bench: pd.DataFrame | None) -> tuple[float, str]:
    """1.0 normal; 0.5 when NIFTY is under its 200-day average or its 10-day volatility is >1.5x its 1-year
    norm; 0.25 when both. Applies to new swing/intraday/BTST size; momentum skips new buys below the 200-day."""
    if bench is None or len(bench) < 220:
        return 1.0, "regime unknown (not enough NIFTY history)"
    c = bench.sort_values("date").close.reset_index(drop=True)
    below = c.iat[-1] < c.rolling(200).mean().iat[-1]
    vol = c.pct_change()
    spike = vol.tail(10).std() > 1.5 * vol.tail(250).std()
    f = 0.25 if below and spike else 0.5 if below or spike else 1.0
    why = " and ".join(x for x, on in (("NIFTY below its 200-day average", below), ("volatility spike", spike)) if on)
    return f, why or "normal market"


def nudge_stop(stop: float) -> float:
    """Move a stop that sits just above an obvious round number to just below it (stop-hunting)."""
    step = 10 if stop >= 500 else 5 if stop >= 100 else 1
    rn = math.floor(stop / step) * step
    if rn > 0 and 0 <= (stop - rn) / stop <= 0.002:
        return round(rn * 0.999, 2)
    return round(stop, 2)


@dataclass
class Candidate:
    style: str
    strategy: str
    symbol: str
    entry: float
    stop: float
    target: float | None
    hold_days: int
    score: float
    reco_id: int | None = None
    p: float | None = None                             # decision engine: P(win) after costs
    ev: float | None = None                            # expected value in R
    kelly: float | None = None                         # full-Kelly fraction on p (sizing uses a quarter)
    why: str | None = None
    side: str = "BUY"                                  # SELL = intraday short
    slot: str = "open"                                 # day trades: open | midday | afternoon (when it was picked)
    at: str | None = None                              # "HH:MM" pick time (day trades)
    chartink: bool = False                             # one of its setups is a Chartink alert (ck_...)


def fresh(c: Candidate, now: dt.datetime) -> bool:
    """Day-trade picks go stale: the 09:25 ones until 10:30, later ones 30 minutes after they were picked."""
    if c.style not in ("intraday", SHORT):
        return True
    t = now.astimezone(IST)
    try:
        h, m = (int(x) for x in (c.at or "09:25").split(":"))
    except ValueError:
        h, m = 9, 25
    picked = t.replace(hour=h, minute=m, second=0, microsecond=0)
    until = picked + PICK_FRESH
    if c.slot == "open":
        until = max(until, t.replace(hour=OPEN_PICKS_UNTIL.hour, minute=OPEN_PICKS_UNTIL.minute, second=0, microsecond=0))
    return picked <= t <= until


def size(st: AutoState, mode: str, c: Candidate, regime_f: float) -> int:
    short = c.side == "SELL"
    risk_pct = st.risk_per_trade_pct
    if short:                                          # the shorts' own limit, never above the pot's
        risk_pct = min(risk_pct, st.short_risk_pct)
    if c.kelly is not None:                            # decision engine: quarter-Kelly on this trade's P(win)
        if c.kelly <= 0:
            return 0
        risk_pct = min(risk_pct, max(0.1, 0.25 * c.kelly * 100))
    k = kelly_fraction(c.style)
    if k is not None:
        if k <= 0:
            return 0                                   # this style has been losing: no new trades until it recovers
        risk_pct = min(risk_pct, max(0.1, 0.25 * k * 100))
    if c.style != "momentum" and not short:            # a weak market is when shorts are allowed at all
        risk_pct *= regime_f
    risk_amount = st.pot * risk_pct / 100
    per_share = (c.stop - c.entry) if short else (c.entry - c.stop)
    if per_share <= 0:
        return 0
    qty = math.floor(risk_amount / per_share)
    capital = st.pot if mode == "paper" else st.pot * st.live_fraction
    room = capital - exposure(mode)
    cap_value = min(st.pot * st.max_per_stock_pct / 100, room)
    if short:
        cap_value = min(cap_value, st.pot * st.short_exposure_pct / 100 - exposure(mode, shorts_only=True))
    if c.style == "momentum":                          # equal-weight slices instead of risk sizing
        qty = math.floor(min(capital / STYLE_CAP["momentum"], cap_value) / c.entry)
    return max(0, min(qty, math.floor(cap_value / c.entry)))


# ------------------------------------------------------------------ candidates
def from_lists(style: str, today: dt.date) -> list[Candidate]:
    with Session() as s:
        rows = s.scalars(select(Recommendation).where(Recommendation.run_on == today,
                                                      Recommendation.horizon == LIST_FOR[style])
                         .order_by(Recommendation.rank)).all()
    out = []
    for r in rows:
        if r.score < MIN_SCORE or any(v.get("verdict") == "avoid" for v in (r.llm or {}).values()):
            continue
        if any(("event risk" in f) or ("upper circuit" in f) for f in r.flags or []):
            continue
        f = r.facts or {}
        slot, at = f.get("slot") or "open", f.get("at")
        ck = any(str(k).startswith("ck_") for k in (r.setups or []))
        if r.stop > r.entry:                           # short: stop above; no round-number nudge (it's for longs)
            out.append(Candidate(style, (r.setups or [style])[0], r.symbol, r.entry, round(r.stop, 2), r.target,
                                 r.hold_days, r.score, r.id, side="SELL", slot=slot, at=at, chartink=ck))
            continue
        out.append(Candidate(style, (r.setups or [style])[0], r.symbol, r.entry, nudge_stop(r.stop), r.target,
                             r.hold_days, r.score, r.id, slot=slot, at=at, chartink=ck))
    return out


def momentum_candidates(frames: dict[str, pd.DataFrame], top: int = 10) -> list[str]:
    rows = []
    for sym, d in frames.items():
        if len(d) < 220:
            continue
        x = d.iloc[-1]
        if safety.problems(d):                         # crashed, circuit-locked, thin or over-stretched
            continue
        if pd.notna(x.ret_6m_skip1) and x.close > x.sma200 and (x.value_cr or 0) >= 2:
            rows.append((x.ret_6m_skip1, sym))
    return [s for _, s in sorted(rows, reverse=True)[:top]]


def first_trading_day_of_month(today: dt.date) -> bool:
    d = today.replace(day=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return today == d


def _add_trading_days(d: dt.date, n: int) -> dt.date:
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


# ------------------------------------------------------------------ the minute cycle
def cycle(now: dt.datetime | None = None, kite=None, quotes: dict[str, float] | None = None,
          bench: pd.DataFrame | None = None, frames: dict | None = None, dhan_client=None) -> dict:
    """One pass: manage exits, check limits, take new entries, for the Zerodha pot and (if linked) the Dhan
    pot. Safe to call every minute."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(IST)
    today, t = now.date(), now.time()
    st = state()
    dst = dhan_pot()
    report = {"at": now.strftime("%H:%M"), "entries": [], "exits": [], "notes": []}
    if now.weekday() >= 5 or not (dt.time(9, 15) <= t <= dt.time(15, 30)):
        report["notes"].append("market closed")
        return report
    live_ok = _live_allowed(st)
    if kite is None and (live_ok or quotes is None):
        try:
            from .kite.client import get_client
            kite = get_client(st.account_id, allow_orders=True) if st.account_id else get_client()
        except Exception as e:
            report["notes"].append(f"no Zerodha session: {e}")
            if quotes is None:
                return report
    dlive_ok = bool(dst) and _live_allowed(dst)
    if dst and dhan_client is None and (dlive_ok or positions("dhan")):
        try:
            from . import dhan
            dhan_client = dhan.get_client(dst.account_id, allow_orders=True, data=kite)
        except Exception as e:
            report["notes"].append(f"no Dhan session: {e}")
            dlive_ok = False
    pots = [(st, kite)] + ([(dst, dhan_client)] if dst else [])
    open_syms = {p.symbol for m in ("paper", "live", "dhan") for p in positions(m)}
    data = kite
    if quotes is None and st.account_id:              # prices from the data app: the account's own app may be on
        try:                                           # the free plan (orders, no market data)
            from .kite.client import get_client
            data = get_client()
        except Exception:
            data = kite
    if quotes is None:
        quotes = _ltp(data, open_syms) or (_ltp(kite, open_syms) if data is not kite else {})
        if open_syms and not quotes:
            report["notes"].append("no live prices (log in for market data on Home); exchange stops still protect "
                                   "live positions")
    # 1. exits (always run, even when halted, so positions are managed)
    for pst, client in pots:
        for mode in POT_MODES[pst.broker]:
            report["exits"] += _manage(mode, pst, now, quotes, client)
    # 2. limits
    for pst, _client in pots:
        report["notes"] += _limits(pst, today, quotes)
    st = state()
    dst = dhan_pot()
    # 3. entries
    if bench is None:
        try:
            from .kite import settings
            from .kite.sync import candles
            bench = candles(settings.BENCHMARK)
        except Exception:
            bench = None
    rf, why = regime(bench)
    report["regime"] = why
    cands: list[Candidate] = []
    styles = set(st.styles or []) | (set(dst.styles or []) if dst and dlive_ok else set())
    if st.shorts_paper or st.shorts_live or (dst and dlive_ok and dst.shorts_live):
        styles.add(SHORT)
    for style in styles:
        start, end = WINDOWS[style]
        early = style in ("intraday", SHORT) and EARLY_FROM <= t < EARLY_UNTIL
        if not (start <= t <= end or early):
            continue
        if style == "momentum":
            if first_trading_day_of_month(today):
                cands += _momentum(st, today, frames, rf, quotes, kite, report)
            continue
        cands += [c for c in from_lists(style, today) if fresh(c, now) and (c.chartink or not early)]
    if cands:
        need = {c.symbol for c in cands} - set(quotes)
        if need and data is not None:
            quotes.update(_ltp(data, need))
    report["trails"] = []
    for pst, client in pots:
        for mode in POT_MODES[pst.broker]:
            report["trails"] += _trail(mode, pst, now, quotes, client, data)
    weighed = weigh(cands, today, now)
    report["decisions"] = [{"symbol": c.symbol, "style": c.style, "p": round(c.p, 3), "ev": round(c.ev, 2), "why": c.why}
                           for c, rec, _, v in weighed if rec is not None and (v.take or v.explore)]
    targets = [("paper", st, kite, live_ok), ("live", st, kite, live_ok)]
    if dst:
        targets.append(("dhan", dst, dhan_client, dlive_ok))
    for c, rec, evd, v in weighed:
        taken = False
        for mode, pst, client, ok in targets:
            if not (v.take or (mode == "paper" and v.explore)):
                continue
            if not style_on(pst, mode, c.style):
                continue
            r = _enter(mode, pst, c, now, quotes, client, rf, ok)
            if r:
                report["entries"].append(r)
                taken = taken or "refused" not in r
        if rec is None:
            continue
        try:
            from . import decide
            decide.record(today, c.style, rec, evd, v, taken)
        except Exception:                                  # the log is for review; never block trading on it
            log.exception("decision log failed")
    return report


_CACHE: dict = {}


def weigh(cands: list[Candidate], today: dt.date, now: dt.datetime) -> list[tuple]:
    """Run every list candidate through the decision engine. Momentum (own rules) passes through as 'take'.
    Returns [(candidate, recommendation, evidence, verdict)], best expected value first."""
    from . import decide
    if not cands:
        return []
    out = []
    with Session() as s:
        recs = {r.id: r for r in s.scalars(select(Recommendation).where(
            Recommendation.id.in_([c.reco_id for c in cands if c.reco_id])))}
        for r in recs.values():
            s.expunge(r)
    key = (today, now.hour, now.minute // 30)
    if _CACHE.get("key") != key:                           # base rates / models / context: refresh every 30 min
        _CACHE.clear()
        _CACHE.update(key=key, models=decide.models(), base={})
    ctx = decide.context(today, now.time())
    for c in cands:
        rec = recs.get(c.reco_id)
        if rec is None:                                    # momentum: its own lab-tested rules
            v = decide.Verdict(1.0, 0.0, 0.0, 0.0, True, "momentum rules", "rules", 0.0)
            c.kelly = None
            out.append((c, None, decide.Evidence(c.symbol, "momentum", {}), v))
            continue
        group = decide.GROUPS.get(rec.horizon, "swing")
        if group not in _CACHE["base"]:
            _CACHE["base"][group] = decide.base_rate(group)[0]
        evd = decide.gather(rec, ctx)
        v = decide.judge(evd, c.entry, c.stop, c.target, group, _CACHE["models"].get(group), _CACHE["base"][group])
        c.p, c.ev, c.kelly = v.p, v.ev, v.kelly
        c.why = v.reason + ("; " + "; ".join(evd.notes) if evd.notes else "")
        out.append((c, rec, evd, v))
    return sorted(out, key=lambda x: (x[3].take, x[3].explore, x[0].ev if x[0].ev is not None else 9), reverse=True)


def _ltp(kite, symbols) -> dict[str, float]:
    if not symbols or kite is None:
        return {}
    try:
        got = kite.ltp([f"NSE:{x}" for x in symbols])
    except Exception as e:
        log.warning("ltp failed: %s", e)
        return {}
    return {k.split(":", 1)[1]: float(v["last_price"]) for k, v in got.items()}


def style_on(st: AutoState, mode: str, style: str) -> bool:
    if style == SHORT:
        return bool(st.shorts_live if mode in LIVE else st.shorts_paper)
    return style in (st.styles or [])


def shorts_blocked(st: AutoState, mode: str, today: dt.date, quotes: dict[str, float]) -> str | None:
    """The shorts' own limits: max open shorts and the shorts-only daily stop."""
    if sum(_short(p) for p in positions(mode)) >= st.max_shorts:
        return f"already {st.max_shorts} open short(s)"
    loss = short_realized(mode, today) + unrealized(mode, quotes, shorts_only=True)
    if loss <= -st.pot * st.short_daily_loss_pct / 100:
        return f"shorts' daily loss limit hit (₹{loss:,.0f})"
    return None


def _live_allowed(st: AutoState) -> bool:
    from .trading import orders_allowed
    return bool(st.live_on and not st.live_killed and orders_allowed(st.broker or "zerodha") and st.account_id)


def _style_passed(style: str, slot: str = "open", early: bool = False) -> bool:
    """Real money needs the style's lab test; a day trade picked after 11:00 needs its own slot's test, and one
    entered before 09:25 needs the opening inside-bar test."""
    if early and style in ("intraday", SHORT):
        return (lab.OPEN_INSIDE_SHORT if style == SHORT else lab.OPEN_INSIDE) in lab.passed_strategies()
    if style in ("intraday", SHORT) and slot in lab.LATE_SLOTS:
        return lab.late_name(slot, style == SHORT) in lab.passed_strategies()
    return bool(set(LAB_FOR[style]) & lab.passed_strategies())


def _halted(st: AutoState, mode: str, today: dt.date) -> bool:
    if mode in LIVE:
        return bool(st.halted_until and st.halted_until > today)
    h = (st.peak_equity or {}).get("paper_halt")
    return bool(h and dt.date.fromisoformat(h) > today)


def _enter(mode, st, c: Candidate, now, quotes, kite, rf, live_ok) -> dict | None:
    today = now.date()
    if mode == "paper" and not st.paper_on:
        return None
    early = c.style in ("intraday", SHORT) and now.astimezone(IST).time() < EARLY_UNTIL
    if early and not c.chartink:
        return None
    if mode in LIVE and not (live_ok and _style_passed(c.style, c.slot, early)):
        return None
    if _halted(st, mode, today):
        return None
    open_ = positions(mode)
    if any(p.symbol == c.symbol for p in open_) or len(open_) >= st.max_positions:
        return None
    if sum(p.style == c.style for p in open_) >= STYLE_CAP[c.style]:
        return None
    with Session() as s:                                  # one entry per stock per day per mode
        if s.scalar(select(AutoPosition.id).where(AutoPosition.mode == mode, AutoPosition.symbol == c.symbol,
                                                  AutoPosition.opened_on == today)):
            return None
    ltp = quotes.get(c.symbol)
    if not ltp:
        return None
    short = c.side == "SELL"
    if short:
        if c.style != SHORT or shorts_blocked(st, mode, today, quotes):
            return None
        if ltp < c.entry * 0.99:                            # already fell away from the plan: don't chase down
            return None
        entry = ltp
        stop = max(c.stop, entry * 1.005)
    else:
        if c.style != "momentum" and ltp > c.entry * 1.01:  # ran away from the planned entry: don't chase
            return None
        if ltp <= c.stop or ltp < c.entry * 0.97:           # already broke down since it was picked: the idea is dead
            return None
        entry = ltp
        stop = min(c.stop, entry * 0.995)
    cand = Candidate(**{**c.__dict__, "entry": entry, "stop": stop})
    qty = size(st, mode, cand, rf)
    if qty < 1:
        return None
    from . import riskdesk
    held = [(p.symbol, p.entry * p.qty * (-1 if _short(p) else 1)) for p in open_]
    fits, why = riskdesk.pot_qty(held, c.symbol, c.side, qty, entry, st.pot, st.daily_loss_pct, mode in LIVE)
    if fits < qty:
        log.info("%s %s: risk desk cut %d to %d shares (%s)", mode, c.symbol, qty, fits, why)
        qty = fits
    if qty < 1:
        return {"mode": mode, "symbol": c.symbol, "refused": f"risk desk: {why}"[:200]}
    product = "MIS" if c.style in ("intraday", SHORT) else "CNC"
    exit_by = today if product == "MIS" else _add_trading_days(today, 1 if c.style == "btst" else
                                                                      (31 if c.style == "momentum" else max(c.hold_days, 1)))
    slip = (1 - costs.SLIPPAGE) if short else (1 + costs.SLIPPAGE)
    trails = c.style not in ("momentum", "btst") and trails_live(c.style)     # paper follows the lab's choice too
    pos = AutoPosition(mode=mode, style=c.style, strategy=c.strategy, symbol=c.symbol, product=product, qty=qty,
                       side="SELL" if short else "BUY", init_stop=round(stop, 2), best=round(entry, 2), trail=trails,
                       entry=round(entry * slip if mode == "paper" else entry, 2), stop=round(stop, 2),
                       target=round(c.target, 2) if c.target and not trails else None,    # trailing: no cap
                       opened_on=today, opened_at=now,
                       exit_by=exit_by, status="open" if mode == "paper" else "pending", reco_id=c.reco_id)
    if mode in LIVE:
        from .trading import Ticket, TradeRefused, auto_place
        px = entry * (1 - ENTRY_SLIP) if short else entry * (1 + ENTRY_SLIP)
        t = Ticket(symbol=c.symbol, side=pos.side, qty=qty, order_type="LIMIT", price=round(px, 1),
                   product=product, stop_loss=pos.stop, target=pos.target, source=f"autopilot:{c.style}")
        try:
            pos.order_id = auto_place(st.account_id, _owner(st), t, kite, now, broker=LIVE[mode])
        except TradeRefused as e:
            log.info("live entry %s refused: %s", c.symbol, e)
            return {"mode": mode, "symbol": c.symbol, "refused": str(e)[:200]}
    with Session() as s:
        s.add(pos)
        s.commit()
    return {"mode": mode, "symbol": c.symbol, "style": c.style, "side": pos.side, "qty": qty, "entry": pos.entry,
            "stop": pos.stop}


def _manage(mode, st, now, quotes, kite) -> list[dict]:
    out = []
    today, t = now.date(), now.time()
    with Session() as s:
        for p in s.scalars(select(AutoPosition).where(AutoPosition.mode == mode,
                                                      AutoPosition.status.in_(("pending", "open")))).all():
            if mode in LIVE and p.status == "pending":
                _check_fill(p, st, kite, now, s)
                continue
            ltp = quotes.get(p.symbol)
            reason = None
            if mode in LIVE and p.stop_ref and kite is not None:
                reason = _exchange_exit(p, kite, ltp, now, s)
                if reason:
                    out.append({"mode": mode, "symbol": p.symbol, "reason": reason})
                    continue
            if ltp is None:
                continue
            short = _short(p)
            hit_stop = ltp >= p.stop if short else ltp <= p.stop
            hit_target = bool(p.target) and (ltp <= p.target if short else ltp >= p.target)
            if hit_stop and mode == "paper":
                reason, price = _stop_reason(p), max(ltp, p.stop) if short else min(ltp, p.stop)
            elif hit_target and (mode == "paper" or p.product == "MIS"):
                reason, price = "target", ltp
            elif p.product == "MIS" and t >= dt.time(15, 15):
                reason, price = "time", ltp
            elif p.style == "btst" and today >= p.exit_by and t >= dt.time(9, 20):
                reason, price = "time", ltp
            elif p.style in ("swing", "momentum") and today >= p.exit_by and t >= dt.time(9, 30):
                reason, price = "time", ltp
            if not reason:
                continue
            if mode == "paper":
                _close(p, price * ((1 + costs.SLIPPAGE) if short else (1 - costs.SLIPPAGE)), reason, now, s)
            else:
                from .trading import TradeRefused, auto_exit
                try:
                    p.note = "exit order " + auto_exit(st.account_id, _owner(st), kite, p.symbol, p.qty, p.product,
                                                       p.stop_ref, price=None, source=f"autopilot:{p.style}",
                                                       broker=LIVE[mode], side=p.side or "BUY")
                except TradeRefused as e:
                    p.note = str(e)[:300]
                    continue
                _close(p, price, reason, now, s)
            out.append({"mode": mode, "symbol": p.symbol, "reason": reason, "pnl": p.pnl})
        s.commit()
    return out


def _stop_reason(p) -> str:
    """'trail' when the stop that closed it had moved from where it started."""
    return "trail" if p.init_stop and abs(p.stop - p.init_stop) > 1e-6 else "stop"


def trails_live(style: str) -> bool:
    return lab.trailing_wins(LAB_FOR.get(style, ()))


def _trail(mode, st, now, quotes, kite, data) -> list[dict]:
    """Tighten each trailing position's stop (never loosen); for real money, move the broker's stop first."""
    from . import trail
    out = []
    with Session() as s:
        for p in s.scalars(select(AutoPosition).where(AutoPosition.mode == mode, AutoPosition.status == "open",
                                                      AutoPosition.trail.is_(True))).all():
            ltp = quotes.get(p.symbol)
            if not ltp:
                continue
            short = _short(p)
            p.best = min(p.best or p.entry, ltp) if short else max(p.best or p.entry, ltp)
            ctx = trail.context(data, p.symbol, p.product, now)
            new = trail.level(p.side or "BUY", p.entry, p.init_stop or p.stop, p.best, p.stop, p.product, **ctx)
            if not trail.worth_moving(p.side or "BUY", p.stop, new, ltp):
                continue
            new = round(new, 2)
            if mode in LIVE:
                if not p.stop_ref or kite is None:
                    continue
                try:
                    trail.move_at_broker(kite, p.product, p.stop_ref, p.side or "BUY", p.qty, p.symbol, new, ltp,
                                         p.target, broker=LIVE[mode])
                except Exception as e:                 # the old stop stays in place at the broker
                    p.note = f"trailing stop not moved: {e}"[:300]
                    continue
                from .trading import _audit
                _audit(_owner(st), st.account_id, "modify", {"symbol": p.symbol, "stop": p.stop, "new_stop": new},
                       {"stop_ref": p.stop_ref}, f"autopilot:{p.style}", LIVE[mode])
            out.append({"mode": mode, "symbol": p.symbol, "stop": p.stop, "new_stop": new})
            p.stop = new
        s.commit()
    return out


def _check_fill(p: AutoPosition, st, kite, now, s) -> None:
    """Live entry: once filled, attach the exchange stop; cancel if unfilled after 5 minutes."""
    if kite is None:
        return
    try:
        hist = kite.order_history(p.order_id)
    except Exception as e:
        log.warning("order_history %s: %s", p.order_id, e)
        return
    last = hist[-1] if hist else {}
    status = (last.get("status") or "").upper()
    if status == "COMPLETE":
        p.status, p.entry = "open", float(last.get("average_price") or p.entry)
        from .trading import Ticket, auto_protect
        t = Ticket(symbol=p.symbol, side=p.side or "BUY", qty=p.qty, price=p.entry, product=p.product, stop_loss=p.stop,
                   target=p.target, source=f"autopilot:{p.style}")
        res = auto_protect(st.account_id, _owner(st), kite, t, broker=LIVE.get(p.mode, "zerodha"))
        p.stop_ref = str(res.get("gtt") or res.get("sl_order") or "") or None
        if res.get("error"):
            p.note = res["error"][:300]
    elif status in ("REJECTED", "CANCELLED"):
        p.status, p.note = "cancelled", (last.get("status_message") or status)[:300]
    elif p.opened_at and (now - p.opened_at.astimezone(IST)).total_seconds() > 300:
        try:
            kite.cancel_order(variety="regular", order_id=p.order_id)
            p.status, p.note = "cancelled", "not filled in 5 minutes"
        except Exception as e:
            p.note = f"cancel failed: {e}"[:300]


def _exchange_exit(p: AutoPosition, kite, ltp, now, s) -> str | None:
    """Did the exchange-side stop (or GTT target) close this live position?"""
    try:
        if p.product == "CNC":
            from .trading import _gtt_id
            g = kite.get_gtt(_gtt_id(p.stop_ref, LIVE.get(p.mode, "zerodha")))
            if (g.get("status") or "").lower() != "triggered":
                return None
            px = ltp or p.stop
            hit_target = p.target and px >= (p.entry + p.target) / 2
            _close(p, p.target if hit_target else p.stop, "target" if hit_target else _stop_reason(p), now, s)
            return p.exit_reason
        hist = kite.order_history(p.stop_ref)
        last = hist[-1] if hist else {}
        if (last.get("status") or "").upper() == "COMPLETE":
            reason = _stop_reason(p)
            _close(p, float(last.get("average_price") or p.stop), reason, now, s)
            return reason
    except Exception as e:
        log.warning("stop check %s: %s", p.symbol, e)
    return None


def _limits(st: AutoState, today: dt.date, quotes: dict[str, float]) -> list[str]:
    notes = []
    peaks = dict(st.peak_equity or {})
    changes = {}
    broker = st.broker or "zerodha"
    tag = "" if broker == "zerodha" else "Dhan "
    for mode in POT_MODES[broker]:
        day_pnl = realized(mode, today) + unrealized(mode, quotes)
        eq = st.pot + realized(mode) + unrealized(mode, quotes)
        peak = max(float(peaks.get(mode, st.pot)), eq)
        peaks[mode] = peak
        if day_pnl <= -st.pot * st.daily_loss_pct / 100 and not _halted(st, mode, today):
            if mode in LIVE:
                changes.update(halted_until=today + dt.timedelta(days=1),
                               halted_reason=f"daily loss limit hit (₹{day_pnl:,.0f}) on {today}")
            else:
                peaks["paper_halt"] = str(today + dt.timedelta(days=1))
            notes.append(f"{tag}{mode}: daily loss limit hit, no new trades today")
        if mode in LIVE and peak - eq >= st.pot * st.max_drawdown_pct / 100 and not st.live_killed:
            changes.update(live_killed=True, live_on=False,
                           halted_reason=f"drawdown limit hit: equity ₹{eq:,.0f} vs peak ₹{peak:,.0f}")
            notes.append(f"{tag}live: drawdown limit hit, live mode switched OFF")
    changes["peak_equity"] = peaks
    ladder = _ladder(st)
    if ladder is not None and ladder != st.live_fraction:
        changes["live_fraction"] = ladder
        notes.append(f"{tag}live slice now {ladder:.0%} of the pot")
    if changes.keys() - {"peak_equity"}:
        update(broker, **changes)
    else:
        with Session() as s:
            row = s.scalar(select(AutoState).where(AutoState.broker == broker).limit(1))
            row.peak_equity = peaks
            s.commit()
    return notes


def _ladder(st: AutoState) -> float | None:
    live_mode = "dhan" if st.broker == "dhan" else "live"
    with Session() as s:
        pnls = [x for x in s.scalars(select(AutoPosition.pnl).where(AutoPosition.mode == live_mode, AutoPosition.status == "closed")
                                     .order_by(AutoPosition.closed_at)) if x is not None]
    if len(pnls) < 20 or len(pnls) % 20:
        return None
    last = pnls[-20:]
    wins, losses = sum(x for x in last if x > 0), -sum(x for x in last if x <= 0)
    pf = wins / losses if losses else 9.0
    i = min(range(len(LADDER)), key=lambda k: abs(LADDER[k] - st.live_fraction))
    peak = float((st.peak_equity or {}).get(live_mode, st.pot))
    dd = peak - (st.pot + sum(pnls))
    if sum(last) > 0 and pf >= 1.2 and dd < st.pot * st.max_drawdown_pct / 200:
        return LADDER[min(i + 1, len(LADDER) - 1)]
    if sum(last) < 0:
        return LADDER[max(i - 1, 0)]
    return st.live_fraction


def _momentum(st, today, frames, rf, quotes, kite, report) -> list[Candidate]:
    """Monthly rotation: sell holdings that left the top 20, buy the top names not yet held."""
    if frames is None:
        try:
            from . import scanner
            frames, _ = lab.load(scanner.saved_universe()[:300])
        except Exception as e:
            report["notes"].append(f"momentum skipped: {e}")
            return []
    ranked = momentum_candidates(frames, top=20)
    keep, buy = set(ranked), ranked[:STYLE_CAP["momentum"]]
    with Session() as s:
        for p in s.scalars(select(AutoPosition).where(AutoPosition.style == "momentum", AutoPosition.status == "open")):
            # still strong: hold another month; dropped out of the top 20: sold by the time-exit rule now
            p.exit_by = _add_trading_days(today, 31) if p.symbol in keep else today
        s.commit()
    if rf < 1.0:
        report["notes"].append("momentum: no new buys while the market regime is weak")
        return []
    from . import crowding
    traps = crowding.blocked(buy, today, frames)
    out = []
    for sym in buy:
        if sym in traps:
            report["notes"].append(f"momentum: {sym} left out, {traps[sym][0]}")
            continue
        d = frames.get(sym)
        if d is None or not len(d):
            continue
        close = float(d.close.iat[-1])
        out.append(Candidate("momentum", "momentum_6m", sym, quotes.get(sym, close), nudge_stop(close * 0.85), None,
                             21, 60.0))
    return out


def summary(today: dt.date | None = None) -> dict:
    """Numbers for the Autopilot page."""
    today = today or dt.datetime.now(IST).date()
    st = state()
    dst = dhan_pot()
    out = {}
    with Session() as s:
        for mode in ("paper", "live") + (("dhan",) if dst else ()):
            pst = dst if mode == "dhan" else st
            closed = s.scalars(select(AutoPosition).where(AutoPosition.mode == mode, AutoPosition.status == "closed")).all()
            pnls = [p.pnl for p in closed if p.pnl is not None]
            by_style = {}
            for p in closed:
                b = by_style.setdefault(p.style, {"trades": 0, "pnl": 0.0, "wins": 0})
                b["trades"] += 1
                b["pnl"] += p.pnl or 0
                b["wins"] += (p.pnl or 0) > 0
            out[mode] = {"trades": len(pnls), "pnl": sum(pnls), "win_rate": (sum(x > 0 for x in pnls) / len(pnls)) if pnls else None,
                         "today": realized(mode, today), "charges": sum(p.charges or 0 for p in closed),
                         "by_style": by_style, "open": positions(mode),
                         "recent": sorted(closed, key=lambda p: p.closed_at or p.opened_at, reverse=True)[:20],
                         "capital": pst.pot if mode == "paper" else pst.pot * pst.live_fraction,
                         "exposure": exposure(mode)}
    out["state"] = st
    out["dstate"] = dst
    out["lab"] = lab.latest()
    out["kelly"] = {style: kelly_fraction(style) for style in STYLE_CAP}
    return out
