"""Decision engine: before the Autopilot takes a trade it weighs everything Kamao knows about that stock.

Evidence gathered for each candidate (all private, all point-in-time)
  * the pick itself: list score, setups, reward:risk, flags (results due, governance, circuit)
  * confluence: how many independent sources flagged the same stock - other Kamao lists today (short / long /
    day trade / BTST), your Chartink alerts (today and the last trading day), your screens and capture lists
  * the quant forecast's P(up) and expected move
  * the AI reviewers: take / watch / avoid and their conviction
  * track record: every setup ("arm") the pick belongs to, with its real results so far (shrunk towards zero
    until it has enough closed ideas; when learning, only results known before that day are used)
  * market regime (NIFTY vs its 200-day average)
  * market context (market.py): indices, VIX, the stock's sector, commodities / USDINR through the stock's own betas,
    spillover (what its drivers' moves implied vs what it did), fundamentals score and news sentiment. The hand-set
    prior gives these no weight; the fitted and learned models may use them (learn_ml keeps a group only while it
    improves out-of-sample results)

From that it estimates P(win) = P(the plan makes money after Zerodha charges), then
  expected value (in R, i.e. multiples of the amount risked) = P(win) x reward:risk - (1 - P(win)) - costs in R
and only takes real-money trades with a real edge: P(win) at least 5 points above break-even and EV >= +0.10 R.
Paper also takes "explore" trades (EV >= 0) so it keeps learning while live waits. The best EV goes first. Size follows quarter-Kelly on that P(win), capped by the Autopilot's risk per trade - so the engine
can shrink or skip a trade, never make it bigger than the limits allow.

How P(win) is estimated
  prior     until there is enough history: a base rate for the list, adjusted by fixed, deliberately small
            log-odds steps for each piece of evidence (in the direction the research and common sense point)
  fitted    once a list has >= MIN_FIT closed ideas: a regularised logistic regression on the same features,
            trained walk-forward (older 70% -> newer 30%). The AI
            verdicts it learns from are the ones logged live at the time, never re-asked about past dates. It replaces the prior only if its out-of-sample Brier
            score beats both the prior and the plain base rate; it is refitted weekly with the lab.
Every decision (taken or skipped, with its evidence) is logged, and once ideas close the Autopilot page shows
calibration: predicted P(win) vs what actually happened.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
import re
from dataclasses import dataclass, field
import numpy as np
from sqlalchemy import select

log = logging.getLogger("decide")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
GROUPS = {"short": "swing", "long": "swing", "intraday": "intraday", "btst": "btst", "ishort": "ishort"}
ARM_PREFIX = {"short": "scan", "long": "scan", "intraday": "intraday", "btst": "btst", "ishort": "ishort"}
COST_PRODUCT = {"intraday": "MIS", "swing": "CNC", "btst": "BTST", "ishort": "MIS"}   # charges come from costs.py
SHORT_HORIZONS = {"ishort"}                                           # intraday shorts: evidence read the other way
SLIP = 0.001
MARGIN, MIN_EV = 0.05, 0.10
MIN_FIT = 150
SHRINK_N = 20                                                         # arm results count fully after ~20 ideas
BASE_PRIOR = {"swing": 0.42, "intraday": 0.38, "btst": 0.45, "ishort": 0.35}   # before any history (rr 1.5-2 break-even 0.33-0.40)
BASE_FEATURES = ["score", "rr", "p_up", "n_setups", "confluence", "ai_take", "ai_avoid", "arm_edge", "flags",
                 "rel_vol", "rs", "atr_pct", "regime_ok"]
from .market import FEATURES as CONTEXT_FEATURES, GROUPS as CONTEXT_GROUPS  # noqa: E402
FEATURES = BASE_FEATURES + CONTEXT_FEATURES
# prior log-odds steps per unit of each (centred) feature; small on purpose
PRIOR_W = {"score": 0.6, "p_up": 1.5, "n_setups": 0.10, "confluence": 0.18, "ai_take": 0.25, "ai_avoid": -0.8,
           "arm_edge": 0.8, "flags": -0.25, "rel_vol": 0.10, "rs": 0.30, "regime_ok": 0.15}
CENTRE = {"score": 0.6, "p_up": 0.5, "n_setups": 1.0, "rel_vol": 0.0, "rs": 0.5, "regime_ok": 0.5}


@dataclass
class Evidence:
    symbol: str
    horizon: str
    feats: dict
    sources: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Verdict:
    p: float
    ev: float
    cost_r: float
    breakeven: float
    take: bool
    reason: str
    model: str
    kelly: float
    explore: bool = False          # paper-only: non-negative EV, so paper keeps learning while live waits for an edge
    probes: dict = field(default_factory=dict)   # every model's P(win) for the log: prior_p, ml_p, shadow_p


# ------------------------------------------------------------------ evidence
def _hit_time(at: str) -> dt.time | None:
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([ap]m)?", str(at or ""), re.I)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(3) and m.group(3).lower() == "pm" and h < 12:
        h += 12
    if m.group(3) and m.group(3).lower() == "am" and h == 12:
        h = 0
    return dt.time(h % 24, mi)


def _prev_trading_day(d: dt.date) -> dt.date:
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def context(day: dt.date, cutoff: dt.time | None = None, arms: dict | None = None) -> dict:
    """Everything shared by all candidates of one day: Kamao lists, Chartink alerts, capture lists, arm stats."""
    from .kite.store import ArmState, BrowserCapture, Recommendation, Session, init_db
    init_db()
    prev = _prev_trading_day(day)
    ctx = {"lists": {}, "alerts": {}, "short_alerts": {}, "arms": {}, "regime_ok": None}
    with Session() as s:
        for r in s.scalars(select(Recommendation).where(Recommendation.run_on == day)):
            if r.horizon in SHORT_HORIZONS:                       # a short list never backs a long, and vice versa
                ctx.setdefault("short_lists", {}).setdefault(r.symbol, set()).add(f"Kamao {r.horizon}")
                continue
            ctx["lists"].setdefault(r.symbol, set()).add(f"Kamao {r.horizon}")
        for c in s.scalars(select(BrowserCapture).where(BrowserCapture.captured_on.in_((prev, day)),
                                                        BrowserCapture.source.like("screen:%"))):
            name = c.source.split(":", 1)[1]
            data = c.data or {}
            if data.get("via") == "chartink":
                for h in data.get("hits", []):
                    t = _hit_time(h.get("at"))
                    if c.captured_on == day and cutoff and t and t > cutoff:
                        continue                                   # not known yet at decision time
                    side = "short_alerts" if (h.get("mode") or data.get("mode")) == "ishort" else "alerts"
                    ctx[side].setdefault(h["symbol"], set()).add(name)
            else:
                for sym in data.get("symbols", []):
                    ctx["alerts"].setdefault(sym, set()).add(name)
        if arms is not None:
            ctx["arms"] = arms
        else:
            for a in s.scalars(select(ArmState)):
                ctx["arms"][a.arm] = (a.n, a.total_r, a.wins)
    try:
        from .kite import settings
        from .kite.sync import candles
        b = candles(settings.BENCHMARK)
        b = b[b.date.dt.date < day] if hasattr(b.date, "dt") else b
        if len(b) >= 200:
            ctx["regime_ok"] = float(b.close.iat[-1] > b.close.tail(200).mean())
    except Exception:
        pass
    try:
        from .market import panel
        ctx["panel"] = panel()
    except Exception:
        ctx["panel"] = None
    return ctx


def arm_edge(arms: list[str], stats: dict) -> tuple[float, str | None]:
    """Average of the pick's setups' shrunk records: n/(n+20) x average R per setup (untested setups skipped).
    Returns (edge, the setup with the most closed ideas) for the explanation."""
    edges, top = [], (0, None)
    for arm in arms:
        n, total, _ = stats.get(arm, (0, 0.0, 0))
        if n <= 0:
            continue
        edges.append((n / (n + SHRINK_N)) * (total / n))
        top = max(top, (n, arm))
    return (float(np.mean(edges)) if edges else 0.0), top[1]


def arms_as_of(day: dt.date, closed: list[tuple[dt.date, list, float]]) -> dict:
    """Setup records from ideas closed BEFORE `day` only (no peeking at later results when learning)."""
    out: dict[str, list] = {}
    for d, arms, r in closed:
        if d is None or d >= day:
            continue
        r = float(np.clip(r, -2, 3))
        for a in arms or []:
            x = out.setdefault(a, [0, 0.0, 0])
            x[0], x[1], x[2] = x[0] + 1, x[1] + r, x[2] + (r > 0)
    return {k: tuple(v) for k, v in out.items()}


def gather(rec, ctx: dict) -> Evidence:
    """Evidence for one Recommendation row (today's or a historical one)."""
    horizon = rec.horizon
    prefix = ARM_PREFIX.get(horizon, "scan")
    setups = list(rec.setups or [])
    arms = [k if k.startswith("list:") else f"{prefix}:{k}" for k in setups] + \
           [f"{prefix}+{pid}" for pid, v in (rec.llm or {}).items() if v.get("verdict") == "take"]
    short = horizon in SHORT_HORIZONS
    lists = ctx.get("short_lists", {}) if short else ctx["lists"]
    alerts = ctx.get("short_alerts", {}) if short else ctx["alerts"]
    sources = sorted((lists.get(rec.symbol, set()) - {f"Kamao {horizon}"})
                     | alerts.get(rec.symbol, set())
                     | {f"list {k[5:]}" for k in setups if k.startswith("list:")})
    views = list((rec.llm or {}).values())
    takes = sum(v.get("verdict") == "take" for v in views)
    avoid = any(v.get("verdict") == "avoid" for v in views)
    edge, edge_arm = arm_edge(arms, ctx["arms"])
    f = rec.facts or {}
    rel = f.get("rel_vol") or f.get("vol_ratio")
    rs = f.get("rs_6m")
    rs = (0.5 + max(min(float(rs), 0.5), -0.5)) if rs is not None else (0.5 + max(min(float(f.get("ret_3m") or 0), 0.5), -0.5))
    feats = {"score": float(rec.score) / 100, "rr": float(rec.rr or 0), "p_up": float(rec.p_up) if rec.p_up is not None else 0.5,
             "n_setups": float(len([k for k in setups if not k.startswith("list:")])),
             "confluence": float(min(len(sources), 4)), "ai_take": takes / len(views) if views else 0.0,
             "ai_avoid": float(avoid), "arm_edge": max(min(edge, 1.5), -1.5),
             "flags": float(len([x for x in rec.flags or [] if not x.startswith("intraday (MIS)")])),
             "rel_vol": math.log(max(float(rel), 0.1)) if rel else 0.0, "rs": rs,
             "atr_pct": float(f.get("atr_pct") or 0.0) / 10,
             "regime_ok": ctx["regime_ok"] if ctx["regime_ok"] is not None else 0.5}
    try:
        from .market import features as market_features
        feats.update(market_features(rec.symbol, rec.run_on, f, ctx.get("panel")))
    except Exception as e:
        log.debug("market context %s: %s", rec.symbol, e)
        feats.update({k: float("nan") for k in CONTEXT_FEATURES})
    if horizon in SHORT_HORIZONS:          # a short is helped by a low forecast, weak relative strength, a weak market
        feats["p_up"] = 1 - feats["p_up"]
        feats["rs"] = 1 - feats["rs"]
        feats["regime_ok"] = 1 - feats["regime_ok"]
    notes = []
    if sources:
        notes.append("also flagged by " + ", ".join(sources[:4]))
    if edge_arm:
        notes.append(f"setup record {edge_arm}: {edge:+.2f} R (shrunk)")
    if views:
        notes.append(f"AI: {takes}/{len(views)} take" + (", 1+ avoid" if avoid else ""))
    if rec.p_up is not None:
        notes.append(f"forecast P(up) {rec.p_up:.0%}")
    return Evidence(rec.symbol, horizon, feats, sources, notes)


# ------------------------------------------------------------------ probability
def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sig(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def base_rate(group: str) -> tuple[float, int]:
    """Share of closed ideas in this group that made money after costs, shrunk towards the prior (Beta(8, 12)-ish)."""
    rows = training_rows(group, limit=None, feats=False)
    n, wins = len(rows), sum(y for _, y, _ in rows)
    prior = BASE_PRIOR[group]
    k = 20
    return (wins + prior * k) / (n + k), n


def prior_p(ev: Evidence, group: str, base: float) -> float:
    x = _logit(base)
    for k, w in PRIOR_W.items():
        x += w * (ev.feats.get(k, 0.0) - CENTRE.get(k, 0.0))
    return _sig(x)


def cost_r(group: str, entry: float, stop: float) -> float:
    risk = max(abs(entry - stop) / entry, 1e-4)
    from .costs import cost_pct
    return (cost_pct(COST_PRODUCT.get(group, "CNC")) + SLIP) / risk


def judge(ev: Evidence, entry: float, stop: float, target: float | None, group: str,
          model: dict | None = None, base: float | None = None) -> Verdict:
    if target and entry > stop:
        rr = (target - entry) / (entry - stop)
    elif target and stop > entry:                             # short: sold at entry, target below, stop above
        rr = (entry - target) / (stop - entry)
    else:
        rr = ev.feats.get("rr") or 1.5
    base = base if base is not None else base_rate(group)[0]
    probes = {"prior_p": prior_p(ev, group, base)}
    if model and model.get("use"):
        p, how = predict(model, ev.feats), "fitted"
    else:
        p, how = probes["prior_p"], "prior"
    try:                                                     # Kamao's own learned model (learn_ml.py)
        from . import learn_ml
        ml = learn_ml.p_win(group, ev.feats)
        shadow = learn_ml.p_win(group, ev.feats, "challenger")
    except Exception:
        ml = shadow = None
    if shadow is not None:
        probes["shadow_p"] = shadow
    if ml is not None:                                       # the model in use beat the rest on unseen live ideas
        probes["ml_p"] = ml
        p, how = ml, "ml"
    c = cost_r(group, entry, stop)
    be = (1 + c) / (rr + 1)                                   # P(win) where EV = 0
    exp_v = p * rr - (1 - p) - c
    kelly = max(0.0, p - (1 - p) / max(rr, 0.1))
    if ev.feats.get("ai_avoid"):
        v = Verdict(p, exp_v, c, be, False, "an AI reviewer said avoid", how, kelly)
    else:
        explore = exp_v >= 0
        tag = " (paper only)" if explore else ""
        if p < be + MARGIN:
            v = Verdict(p, exp_v, c, be, False, f"P(win) {p:.0%} is not {MARGIN:.0%} above break-even {be:.0%}{tag}",
                        how, kelly, explore)
        elif exp_v < MIN_EV:
            v = Verdict(p, exp_v, c, be, False, f"expected value {exp_v:+.2f} R is under +{MIN_EV:.2f} R{tag}", how,
                        kelly, explore)
        else:
            v = Verdict(p, exp_v, c, be, True, f"P(win) {p:.0%} vs break-even {be:.0%}; EV {exp_v:+.2f} R", how, kelly)
    v.probes = {k: round(x, 4) for k, x in probes.items()}
    return v

# ------------------------------------------------------------------ learning from closed ideas
DECIDE_AT = {"short": dt.time(9, 25), "long": dt.time(9, 25), "intraday": dt.time(10, 30), "btst": dt.time(15, 20),
             "ishort": dt.time(10, 30)}


def training_rows(group: str, limit: int | None = 3000, feats: bool = True) -> list[tuple[dict | None, int, dt.date]]:
    """(features, won after costs, day) for every closed idea of this group, oldest first."""
    from .kite.store import Recommendation, Session, TradeIdea, init_db
    init_db()
    hs = [h for h, g in GROUPS.items() if g == group]
    with Session() as s:
        q = (select(Recommendation, TradeIdea).join(TradeIdea, TradeIdea.id == Recommendation.idea_id)
             .where(Recommendation.horizon.in_(hs), TradeIdea.r_multiple.is_not(None)).order_by(Recommendation.run_on))
        pairs = s.execute(q).all()
    closed = []
    if feats:
        with Session() as s:
            closed = sorted(((i.closed_on, i.arms, i.r_multiple) for i in s.scalars(
                select(TradeIdea).where(TradeIdea.r_multiple.is_not(None)))), key=lambda x: (x[0] is None, x[0]))
    seen, out, ctxs = set(), [], {}
    for rec, idea in pairs[-limit:] if limit else pairs:
        if (rec.run_on, rec.symbol) in seen:
            continue
        seen.add((rec.run_on, rec.symbol))
        won = int(idea.r_multiple - cost_r(group, idea.entry, idea.stop) > 0)
        f = None
        if feats:
            cutoff = _hit_time((rec.facts or {}).get("at")) or DECIDE_AT[rec.horizon]   # rolling picks: their own time
            key = (rec.run_on, rec.horizon, cutoff)
            if key not in ctxs:
                ctxs[key] = context(rec.run_on, cutoff, arms=arms_as_of(rec.run_on, closed))
            f = gather(rec, ctxs[key]).feats
        out.append((f, won, rec.run_on))
    return out


def _brier(p, y) -> float:
    p, y = np.asarray(p, float), np.asarray(y, float)
    return float(np.mean((p - y) ** 2)) if len(y) else 1.0


def fit(group: str, rows=None) -> dict:
    """Walk-forward logistic regression. Returns a JSON-able model with use=True only if it beat the prior and
    the base rate out of sample."""
    from sklearn.linear_model import LogisticRegression
    rows = rows if rows is not None else training_rows(group)
    n = len(rows)
    if n < MIN_FIT:
        return {"group": group, "use": False, "n": n, "note": f"needs {MIN_FIT} closed ideas, has {n}"}
    X = np.array([[r[0].get(k, np.nan) for k in FEATURES] for r in rows], float)
    y = np.array([r[1] for r in rows], int)
    if len(set(y)) < 2:
        return {"group": group, "use": False, "n": n, "note": "all outcomes the same"}
    cut = int(n * 0.7)
    mu, sd = _moments(X[:cut])
    clf = LogisticRegression(C=0.5, max_iter=500).fit(_z(X[:cut], mu, sd), y[:cut])
    p_fit = clf.predict_proba(_z(X[cut:], mu, sd))[:, 1]
    base = (y[:cut].sum() + BASE_PRIOR[group] * 20) / (cut + 20)
    p_prior = [prior_p(Evidence("", "", rows[i][0]), group, base) for i in range(cut, n)]
    b_fit, b_prior, b_base = _brier(p_fit, y[cut:]), _brier(p_prior, y[cut:]), _brier([base] * (n - cut), y[cut:])
    use = b_fit < min(b_prior, b_base)
    mu, sd = _moments(X)                                      # refit on everything for live use
    clf = LogisticRegression(C=0.5, max_iter=500).fit(_z(X, mu, sd), y)
    return {"group": group, "use": bool(use), "n": n, "features": FEATURES, "mu": mu.tolist(), "sd": sd.tolist(),
            "coef": clf.coef_[0].tolist(), "intercept": float(clf.intercept_[0]),
            "brier": {"fitted": round(b_fit, 4), "prior": round(b_prior, 4), "base_rate": round(b_base, 4)},
            "note": "fitted model in use" if use else "fitted model did not beat the prior out of sample; prior in use"}


def _moments(X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    with np.errstate(all="ignore"):
        mu, sd = np.nanmean(X, 0), np.nanstd(X, 0)
    return np.nan_to_num(mu), np.nan_to_num(sd) + 1e-9


def _z(X: np.ndarray, mu, sd) -> np.ndarray:
    """Standardise; a missing input (NaN) sits at the average, i.e. adds nothing."""
    return np.nan_to_num((X - np.asarray(mu)) / np.asarray(sd))


def predict(model: dict, feats: dict) -> float:
    x = _z(np.array([feats.get(k, np.nan) for k in model["features"]], float), model["mu"], model["sd"])
    return _sig(float(np.dot(model["coef"], x) + model["intercept"]))


def refit_all() -> dict[str, dict]:
    """Weekly (with the lab): fit each group and store the result as a lab row ('decision_<group>')."""
    from .kite.store import LabResult, Session, init_db
    init_db()
    out = {}
    with Session() as s:
        for g in ("swing", "intraday", "btst", "ishort"):
            m = fit(g)
            out[g] = m
            s.add(LabResult(strategy=f"decision_{g}", style=g, passed=bool(m.get("use")), metrics=m, note=m.get("note")))
        s.commit()
    return out


def models() -> dict[str, dict]:
    from . import lab
    return {k.removeprefix("decision_"): r.metrics for k, r in lab.latest().items() if k.startswith("decision_")}


# ------------------------------------------------------------------ the log + calibration
def record(day: dt.date, style: str, rec, ev: Evidence, v: Verdict, taken: bool) -> None:
    from .kite.store import DecisionLog, Session, init_db
    init_db()
    with Session() as s:
        row = s.scalar(select(DecisionLog).where(DecisionLog.day == day, DecisionLog.style == style,
                                                 DecisionLog.symbol == ev.symbol))
        if row is None:
            row = DecisionLog(day=day, style=style, symbol=ev.symbol)
            s.add(row)
        row.reco_id, row.idea_id = getattr(rec, "id", None), getattr(rec, "idea_id", None)
        row.p, row.ev, row.cost_r, row.breakeven, row.model = round(v.p, 4), round(v.ev, 3), round(v.cost_r, 3), round(v.breakeven, 4), v.model
        row.taken = bool(row.taken or taken)
        row.reason = v.reason[:200]
        row.evidence = {"features": {k: round(x, 4) for k, x in ev.feats.items() if x == x}, "notes": ev.notes[:6],
                        **(v.probes or {})}
        s.commit()


def calibration() -> dict:
    """Predicted P(win) vs what happened, for decided ideas that have closed."""
    from .kite.store import DecisionLog, Session, TradeIdea, init_db
    init_db()
    with Session() as s:
        rows = s.execute(select(DecisionLog, TradeIdea).join(TradeIdea, TradeIdea.id == DecisionLog.idea_id)
                         .where(TradeIdea.r_multiple.is_not(None))).all()
    buckets = [(0, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 1.01)]
    out = {"buckets": [], "taken": None, "skipped": None, "n": len(rows)}
    def stats(sel):
        if not sel:
            return None
        net = [i.r_multiple - d.cost_r for d, i in sel]
        return {"n": len(sel), "predicted": round(float(np.mean([d.p for d, _ in sel])), 3),
                "actual": round(float(np.mean([x > 0 for x in net])), 3), "avg_r": round(float(np.mean(net)), 2)}
    for lo, hi in buckets:
        st = stats([(d, i) for d, i in rows if lo <= d.p < hi])
        if st:
            out["buckets"].append({"range": f"{lo:.0%}-{min(hi, 1):.0%}", **st})
    out["taken"] = stats([(d, i) for d, i in rows if d.taken])
    out["skipped"] = stats([(d, i) for d, i in rows if not d.taken])
    return out


def recent(day: dt.date, limit: int = 40) -> list:
    from .kite.store import DecisionLog, Session, init_db
    init_db()
    with Session() as s:
        return s.scalars(select(DecisionLog).where(DecisionLog.day == day).order_by(DecisionLog.ev.desc()).limit(limit)).all()
