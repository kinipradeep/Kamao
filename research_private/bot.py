"""Trade-ideas bot with a learning loop. It proposes; the admin decides what and how much.

Daily (after forecasts):
  propose()   rank stocks by calibrated P(up 20d) x learned strategy weight; for each idea give entry
              (last close, limit), stop (forecast 5-day low or 2x ATR, whichever is wider), target
              (forecast 20-day median/upper move, at least 1.5x the risk), probability and size.
  outcomes()  walk every idea (taken AND skipped) forward through daily candles: target hit, stop hit
              (if both in one day, assume the stop — conservative), or time exit after the horizon.
              Result is an R-multiple: return / initial risk.
  learn()     reward each strategy arm with its R-multiples (multiplicative weights, bounded steps),
              re-pick the probability threshold from realised results (shrunk towards caution), and
              ask the AI for a short post-mortem on every closed idea; lessons go into future prompts.
Selling at target is automatic only through the GTT (target + stop) placed when YOU confirm the buy.
Guardrails: learning never changes risk limits, position sizes or the confirm step.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
import numpy as np
import pandas as pd
from sqlalchemy import select
from . import llm
from .kite.store import ArmState, Lesson, Session, TradeIdea, init_db

log = logging.getLogger("bot")
ETA = 0.15                 # learning rate for arm weights
MAX_STEP = 0.25            # weight can change at most ±25% per update
MIN_W, MAX_W = 0.25, 4.0
DEFAULT_THRESHOLD = 0.60
MIN_FOR_THRESHOLD = 30     # matured ideas before the threshold moves off the default
MAX_IDEAS = 8


def atr(px: pd.DataFrame, n: int = 14) -> float:
    d = px.sort_values("date").tail(n + 1)
    tr = pd.concat([d.high - d.low, (d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs()], axis=1).max(1)
    return float(tr.tail(n).mean())


def plan(close: float, low5_pct: float, exp20_pct: float, high20_pct: float, atr_val: float) -> tuple[float, float]:
    """Stop below the forecast 5-day low or 2 ATR (wider); target >= 1.5R."""
    stop = min(close * (1 + low5_pct / 100), close - 2 * atr_val)
    stop = max(stop, close * 0.85)                     # never risk more than 15%
    risk = close - stop
    target = max(close * (1 + max(exp20_pct, 0) / 100), close + 1.5 * risk)
    target = min(target, close * (1 + max(high20_pct, 3) / 100) if high20_pct > 0 else target)
    target = max(target, close + 1.5 * risk)           # keep reward:risk >= 1.5
    return round(stop, 1), round(target, 1)


def arm_weights() -> dict[str, float]:
    init_db()
    with Session() as s:
        return {a.arm: a.weight for a in s.scalars(select(ArmState))}


def threshold() -> float:
    """Lowest P(up) cut-off where (a) everything above it has a clearly positive average R, shrunk
    towards 0 by sample size, and (b) the ideas just above the cut-off are not losing on their own —
    so a profitable top bucket can't hide a losing low-probability bucket."""
    init_db()
    with Session() as s:
        rows = [(p, r) for p, r, arms in s.execute(select(TradeIdea.p_up, TradeIdea.r_multiple, TradeIdea.arms)
                                                    .where(TradeIdea.r_multiple.is_not(None)))
                if any(str(a).startswith("quant") for a in (arms or ["quant"]))]   # scanner ideas learn via arms
    if len(rows) < MIN_FOR_THRESHOLD:
        return DEFAULT_THRESHOLD
    df = pd.DataFrame(rows, columns=["p", "r"])
    for lo in np.arange(0.55, 0.80, 0.025):
        sub = df[df.p >= lo]
        if len(sub) < 10:
            break
        marginal = df[(df.p >= lo) & (df.p < lo + 0.05)]
        shrunk = sub.r.mean() * len(sub) / (len(sub) + 20)
        if shrunk > 0.10 and (len(marginal) < 5 or marginal.r.mean() > 0):
            return float(round(lo, 3))
    return 0.75                                         # nothing has worked yet: be very selective


def propose(payload: dict, prices: dict[str, pd.DataFrame], equity: float = 0.0, risk_pct: float = 1.0,
            max_value: float = 1e9, held: set[str] | None = None, made_on: dt.date | None = None) -> list[TradeIdea]:
    init_db()
    made_on = made_on or dt.date.fromisoformat(str(payload["as_of"])[:10])
    thr = threshold()
    weights = arm_weights()
    views = payload.get("llm_views", {})
    llm_up = {pid: {v["symbol"]: v.get("p_up_20d") for v in rows} for pid, rows in views.items()}
    from . import crowding, safety
    cands = []
    for p in payload["predictions"]:
        sym, p20 = p["symbol"], p.get("p_up_20d_blend") or p.get("p_up_20d")
        if p20 is None or p20 < thr or (held and sym in held) or sym not in prices:
            continue
        if (p.get("sentiment") or 0) < -0.2 or p.get("exp_pct_20d", 0) <= 0:
            continue
        why = safety.problems(prices[sym])
        if why:
            log.info("idea %s left out: %s", sym, why[0])
            continue
        if trap := crowding.blocked([sym], prices=prices):
            log.info("idea %s left out: %s", sym, trap[sym][0])
            continue
        arms = ["quant"]
        for pid, m in llm_up.items():
            if (m.get(sym) or 0) >= 0.55:
                arms.append(f"quant+{pid}")
        w = max(weights.get(a, 1.0) for a in arms)
        cands.append((p20 * w, p, arms, p20))
    cands.sort(key=lambda x: x[0], reverse=True)
    out = []
    with Session() as s:
        for _, p, arms, p20 in cands[:MAX_IDEAS]:
            sym = p["symbol"]
            if s.scalar(select(TradeIdea.id).where(TradeIdea.made_on == made_on, TradeIdea.symbol == sym)):
                continue
            close = float(p["close"])
            stop, target = plan(close, p["low_pct_5d"], p["exp_pct_20d"], p["high_pct_20d"], atr(prices[sym]))
            from .trading import size_position
            qty = size_position(equity, risk_pct, close, stop, max_value) if equity else 0
            reasons = [f"P(up 20d) {p20:.0%} (threshold {thr:.0%})",
                       f"expected {p['exp_pct_20d']:+.1f}% (80% range {p['low_pct_20d']:+.1f}% to {p['high_pct_20d']:+.1f}%)",
                       f"reward:risk {(target - close) / max(close - stop, 1e-9):.1f}",
                       f"news sentiment {p.get('sentiment', 0):+.2f}"]
            reasons += [f"{a.split('+', 1)[1]} agrees" for a in arms if a != "quant"]
            idea = TradeIdea(made_on=made_on, symbol=sym, p_up=float(p20), exp_pct=float(p["exp_pct_20d"]),
                             entry=close, stop=stop, target=target, qty_suggested=qty, arms=arms, reasons=reasons)
            s.add(idea)
            out.append(idea)
        s.commit()
    return out


def mark_taken(idea_id: int, user_id: int, qty: int, gtt_id: str | None):
    with Session() as s:
        i = s.get(TradeIdea, idea_id)
        if i and i.status == "proposed":
            i.status, i.taken_qty, i.taken_by, i.gtt_id = "taken", qty, user_id, gtt_id
            s.commit()


def skip(idea_id: int):
    with Session() as s:
        i = s.get(TradeIdea, idea_id)
        if i and i.status == "proposed":
            i.status = "skipped"
            s.commit()


def is_short(idea) -> bool:
    """Short ideas (intraday shorts) have their stop above the entry."""
    return idea.stop > idea.entry


def simulate_bars(idea, bars: pd.DataFrame) -> tuple[str, float, dt.date] | None:
    """A same-day idea scored on intraday bars that START at or after the pick time (nothing it couldn't know):
    stop first if a bar touches both, out at the 15:15 bar's close."""
    b = bars.copy()
    b["date"] = pd.to_datetime(b["date"])
    if b.date.dt.tz is not None:
        b["date"] = b.date.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    h, m = (int(x) for x in str(idea.made_at).split(":"))
    b = b[(b.date.dt.date == idea.made_on) & (b.date.dt.time >= dt.time(h, m))].sort_values("date")
    if b.empty or b.date.iat[-1].time() < dt.time(15, 15):
        return None                                     # the day isn't complete in the data yet
    short = is_short(idea)
    for r in b.itertuples(index=False):
        if (r.high >= idea.stop) if short else (r.low <= idea.stop):
            return "stop", (1 - idea.stop / idea.entry) if short else (idea.stop / idea.entry - 1), idea.made_on
        if (r.low <= idea.target) if short else (r.high >= idea.target):
            return "target", (1 - idea.target / idea.entry) if short else (idea.target / idea.entry - 1), idea.made_on
        if r.date.time() >= dt.time(15, 15):
            c = float(r.close)
            return "time", (1 - c / idea.entry) if short else (c / idea.entry - 1), idea.made_on
    return None


def simulate(idea: TradeIdea, px: pd.DataFrame, bars: pd.DataFrame | None = None) -> tuple[str, float, dt.date] | None:
    if idea.horizon == 0 and getattr(idea, "made_at", None) and bars is not None and len(bars):
        got = simulate_bars(idea, bars)
        if got:
            return got
    d = px.sort_values("date")
    if is_short(idea):                                  # intraday short: same day, stop counts first, out at the close
        same = d[pd.to_datetime(d.date).dt.date == idea.made_on]
        if same.empty:
            return None
        r = same.iloc[-1]
        if r.high >= idea.stop:
            return "stop", 1 - idea.stop / idea.entry, idea.made_on
        if r.low <= idea.target:
            return "target", 1 - idea.target / idea.entry, idea.made_on
        return "time", 1 - float(r.close) / idea.entry, idea.made_on
    if idea.horizon == 0:                               # intraday: scored on the same day's candle, exit at the close
        same = d[pd.to_datetime(d.date).dt.date == idea.made_on]
        if same.empty:
            return None
        r = same.iloc[-1]
        if r.low <= idea.stop:                          # conservative: the stop counts even if it came first
            return "stop", idea.stop / idea.entry - 1, idea.made_on
        if r.high >= idea.target:
            return "target", idea.target / idea.entry - 1, idea.made_on
        return "time", float(r.close) / idea.entry - 1, idea.made_on
    from .safety import locked_down
    after = d[pd.to_datetime(d.date).dt.date > idea.made_on]
    d, prev, stuck = after.head(idea.horizon), idea.entry, False
    for r in after.itertuples(index=False):             # a locked stock can only be sold on a later day
        n_left = len(d) and pd.Timestamp(r.date) <= pd.Timestamp(d.date.iloc[-1])
        if not n_left and not stuck:
            break
        locked = locked_down(r.low, r.high, r.close, prev)
        prev = r.close
        if stuck or r.low <= idea.stop:                 # stop first if both hit the same day
            if locked:                                  # lower circuit all day: nobody to sell to
                stuck = True
                continue
            px_out = float(r.open) if stuck else min(idea.stop, float(r.open))       # a gap below the stop fills at the open
            return "stop", px_out / idea.entry - 1, pd.Timestamp(r.date).date()
        if r.high >= idea.target:
            return "target", idea.target / idea.entry - 1, pd.Timestamp(r.date).date()
    if len(d) >= idea.horizon and not stuck:
        last = d.iloc[-1]
        return "time", float(last.close) / idea.entry - 1, pd.Timestamp(last.date).date()
    return None


def outcomes(prices: dict[str, pd.DataFrame], bars: dict[str, pd.DataFrame] | None = None) -> list[int]:
    """Close every matured idea, taken or not. Returns ids closed now."""
    init_db()
    closed = []
    with Session() as s:
        for i in s.scalars(select(TradeIdea).where(TradeIdea.r_multiple.is_(None))):
            px = prices.get(i.symbol)
            if px is None:
                continue
            res = simulate(i, px, (bars or {}).get(i.symbol))
            if not res:
                continue
            i.outcome, i.ret, i.closed_on = res
            i.r_multiple = i.ret / max(abs(i.entry - i.stop) / i.entry, 1e-6)
            if i.status in ("taken", "proposed"):
                i.status = "closed" if i.status == "taken" else "skipped"
            closed.append(i.id)
        s.commit()
    return closed


def learn(closed_ids: list[int]) -> dict[str, float]:
    """Reward/penalise each arm by the R-multiples of its newly closed ideas (bounded steps)."""
    init_db()
    with Session() as s:
        for i in s.scalars(select(TradeIdea).where(TradeIdea.id.in_(closed_ids))):
            r = float(np.clip(i.r_multiple, -2, 3))
            for arm in i.arms or ["quant"]:
                a = s.get(ArmState, arm) or ArmState(arm=arm, weight=1.0, n=0, total_r=0.0, wins=0)
                step = math.exp(ETA * r)
                step = min(max(step, 1 - MAX_STEP), 1 + MAX_STEP)
                a.weight = float(min(max(a.weight * step, MIN_W), MAX_W))
                a.n, a.total_r, a.wins = a.n + 1, a.total_r + r, a.wins + (1 if r > 0 else 0)
                s.add(a)
        s.commit()
    return arm_weights()


POSTMORTEM = """A trade idea on {symbol} (NSE) closed. Write a post-mortem we can learn from.
At entry ({made_on}): P(up 20d) {p:.0%}, expected {exp:+.1f}%, entry {entry}, stop {stop}, target {target}.
Reasons given: {reasons}
Outcome: {outcome} after {days} trading days, return {ret:+.1%} ({r:+.2f}R).
Headlines and filings during the trade:
{news}
Return JSON: {{"lesson": "<= 40 words, specific and reusable", "tag": one of
["earnings_risk","news_shock","trend_failure","overextended","sector_move","market_move","stop_too_tight","good_call","other"]}}"""


def write_lessons(closed_ids: list[int], provider: llm.Provider | None, headlines_for=None) -> int:
    if not provider or isinstance(provider, llm.Lexicon):
        return 0
    n = 0
    with Session() as s:
        for i in s.scalars(select(TradeIdea).where(TradeIdea.id.in_(closed_ids))):
            if s.scalar(select(Lesson.id).where(Lesson.idea_id == i.id)):
                continue
            news = (headlines_for([i.symbol]).get(i.symbol, []) if headlines_for else [])[:10]
            try:
                out = provider.complete_json(
                    "You review closed trades honestly and briefly. JSON only.",
                    POSTMORTEM.format(symbol=i.symbol, made_on=i.made_on, p=i.p_up, exp=i.exp_pct, entry=i.entry,
                                      stop=i.stop, target=i.target, reasons="; ".join(i.reasons or []),
                                      outcome=i.outcome, days=(i.closed_on - i.made_on).days, ret=i.ret,
                                      r=i.r_multiple, news="\n".join(f"- {x}" for x in news) or "- none"),
                    max_tokens=300)
                s.add(Lesson(idea_id=i.id, kind="win" if i.r_multiple > 0 else "loss",
                             text=str(out.get("lesson", ""))[:400], tag=str(out.get("tag", "other"))[:32],
                             provider=provider.id))
                n += 1
            except Exception as e:
                log.warning("post-mortem failed for idea %s: %s", i.id, e)
        s.commit()
    return n


def recent_lessons(k: int = 6) -> list[str]:
    """Most recent lessons, losses first — injected into the AI second-opinion prompt."""
    init_db()
    with Session() as s:
        rows = s.scalars(select(Lesson).order_by(Lesson.kind.asc(), Lesson.created_at.desc()).limit(k)).all()
    return [f"[{r.kind}/{r.tag}] {r.text}" for r in rows]


def stats() -> dict:
    init_db()
    with Session() as s:
        rows = s.execute(select(TradeIdea.status, TradeIdea.r_multiple, TradeIdea.outcome)).all()
    df = pd.DataFrame(rows, columns=["status", "r", "outcome"])
    done = df[df.r.notna()]
    out = {"threshold": threshold(), "proposed": int((df.status == "proposed").sum()),
           "closed": len(done), "taken_closed": int((done.status == "closed").sum())}
    for name, sub in (("all", done), ("taken", done[done.status == "closed"])):
        if len(sub):
            out[f"{name}_win_rate"] = float((sub.r > 0).mean())
            out[f"{name}_avg_r"] = float(sub.r.mean())
            out[f"{name}_targets"] = int((sub.outcome == "target").sum())
    return out


def ensure_exits() -> dict:
    """For taken ideas without a GTT, try again (each owner must be logged in to Zerodha today)."""
    from .accounts import account_of
    from .kite.client import NotLoggedIn, get_client
    done, waiting = 0, 0
    with Session() as s:
        for i in s.scalars(select(TradeIdea).where(TradeIdea.status == "taken", TradeIdea.gtt_id.is_(None))):
            acct = account_of(i.taken_by)
            try:
                kite = get_client(acct.id if acct else None, allow_orders=True)
                gid = kite.place_gtt(trigger_type="two-leg", tradingsymbol=i.symbol, exchange="NSE",
                                     trigger_values=[i.stop, i.target], last_price=i.entry,
                                     orders=[{"transaction_type": "SELL", "quantity": i.taken_qty, "order_type": "LIMIT",
                                              "product": "CNC", "price": round(i.stop * 0.995, 1)},
                                             {"transaction_type": "SELL", "quantity": i.taken_qty, "order_type": "LIMIT",
                                              "product": "CNC", "price": i.target}])
                i.gtt_id = str(gid)
                done += 1
            except NotLoggedIn:
                waiting += 1
            except Exception as e:
                log.warning("exit GTT for idea %s failed: %s", i.id, e)
        s.commit()
    return {"placed": done, "waiting_for_login": waiting}
