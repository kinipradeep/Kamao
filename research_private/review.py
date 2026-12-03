"""Holdings review: score each stock you own (0-100) and say HOLD / REVIEW / SELL, with reasons.

Score = 40% fundamentals + 35% technicals + 25% forecast.
  Fundamentals: Graham/Piotroski/Buffett composite from a Screener export if present, else the
                daily browser capture's ratios (ROCE, ROE, debt, growth, promoter holding, pledge).
  Technicals:   trend vs 50/200-day averages, 6-month strength vs NIFTY, RSI, distance from the
                52-week high, volatility regime.
  Forecast:     calibrated P(up) over 20 days from the prediction engine.
Hard SELL triggers (any one): weak fundamentals AND weak technicals; P(up 20d) < 0.40 while below
the 200-day average with negative news flow; an auditor-resignation or rising-pledge filing.
Personal research for your own portfolio — the decision and the order are always yours.
"""
from __future__ import annotations
import math
import numpy as np
import pandas as pd

W_FUND, W_TECH, W_FCST = 0.40, 0.35, 0.25


def technical_score(px: pd.DataFrame, bench: pd.DataFrame | None) -> tuple[float | None, list[str]]:
    if px is None or len(px) < 210:
        return None, ["not enough price history for technicals"]
    c = px.sort_values("date").close.reset_index(drop=True)
    last, dma50, dma200 = c.iloc[-1], c.rolling(50).mean().iloc[-1], c.rolling(200).mean().iloc[-1]
    d = c.diff()
    rsi = 100 - 100 / (1 + d.clip(lower=0).ewm(alpha=1 / 14).mean().iloc[-1] /
                       max((-d.clip(upper=0)).ewm(alpha=1 / 14).mean().iloc[-1], 1e-9))
    dd = last / c.tail(250).max() - 1
    vol20 = c.pct_change().tail(20).std() * math.sqrt(252)
    vol_med = c.pct_change().rolling(20).std().tail(250).median() * math.sqrt(252)
    r126 = last / c.iloc[-127] - 1 if len(c) > 127 else 0
    rel = r126
    if bench is not None and len(bench) > 127:
        b = bench.sort_values("date").close.reset_index(drop=True)
        rel = r126 - (b.iloc[-1] / b.iloc[-127] - 1)
    pts, why = 0.0, []
    if last > dma200:
        pts += 25
    else:
        why.append(f"below its 200-day average ({last / dma200 - 1:+.0%})")
    if dma50 > dma200:
        pts += 15
    else:
        why.append("50-day average under the 200-day (downtrend)")
    if rel > 0:
        pts += 20
    else:
        why.append(f"lagging NIFTY by {rel:.0%} over 6 months")
    if 40 <= rsi <= 70:
        pts += 10
    elif rsi > 75:
        why.append(f"overbought (RSI {rsi:.0f})")
    else:
        why.append(f"weak momentum (RSI {rsi:.0f})")
    if dd > -0.15:
        pts += 15
    else:
        why.append(f"{dd:.0%} below its 52-week high")
    if vol20 <= vol_med * 1.2:
        pts += 15
    else:
        why.append("volatility well above normal")
    if not why:
        why.append("uptrend, outperforming NIFTY")
    return pts, why


def merged_fundamentals(capture: dict | None, exchange: dict | None) -> dict:
    """Capture ratios (P/E, promoter holding, 3-year growth...) overlaid with the figures computed from the
    company's own exchange filings, which win where both exist (ROE, ROCE, debt)."""
    return {**(capture or {}), **{k: v for k, v in (exchange or {}).items() if isinstance(v, (int, float))
                                  and not isinstance(v, bool)}}


def fundamental_from_capture(m: dict) -> tuple[float | None, list[str]]:
    rules = [("roce", lambda v: v >= 15, 20, "ROCE {v:.0f}%"), ("roe", lambda v: v >= 15, 15, "ROE {v:.0f}%"),
             ("debt_to_equity", lambda v: v <= 0.5, 15, "debt/equity {v:.2f}"),
             ("profit_growth_3y", lambda v: v >= 10, 15, "3y profit growth {v:.0f}%"),
             ("sales_growth_3y", lambda v: v >= 10, 10, "3y sales growth {v:.0f}%"),
             ("pe", lambda v: 0 < v <= 40, 10, "P/E {v:.0f}"),
             ("promoter_holding", lambda v: v >= 50, 10, "promoter holding {v:.0f}%"),
             ("pledged_pct", lambda v: v == 0, 5, "pledged {v:.0f}%"),
             # from the company's own exchange filings (exchange_fundamentals.py)
             ("cfo_to_profit", lambda v: v >= 0.8, 10, "operating cash flow {v:.2f}x profit"),
             ("current_ratio", lambda v: v >= 1.2, 5, "current ratio {v:.2f}"),
             ("profit_growth_1y", lambda v: v >= 10, 10, "1y profit growth {v:.0f}%"),
             ("sales_growth_1y", lambda v: v >= 8, 5, "1y sales growth {v:.0f}%"),
             ("q_profit_yoy", lambda v: v >= 10, 10, "latest quarter profit {v:+.0f}% YoY")]
    got = have = 0.0
    weak = []
    for k, ok, w, label in rules:
        if k in m and m[k] is not None:
            have += w
            if ok(m[k]):
                got += w
            else:
                weak.append(label.format(v=m[k]))
    if have < 40:                                     # too few fields to judge
        return None, ["not enough fundamental data (no exchange filings stored yet; a Screener export or the "
                      "daily capture also works)"]
    return got / have * 100, ([f"weak: {', '.join(weak)}"] if weak else ["strong fundamentals"])


def review_one(sym: str, px, bench, fund: tuple[float | None, list[str]], pred: dict | None,
               sent: float | None, gov_flags: list[str], weight_pct: float) -> dict:
    tech, tech_why = technical_score(px, bench)
    f, f_why = fund
    p20 = pred.get("p_up_20d") if pred else None
    fc = p20 * 100 if p20 is not None else None
    parts = [(W_FUND, f), (W_TECH, tech), (W_FCST, fc)]
    den = sum(w for w, v in parts if v is not None)
    score = sum(w * v for w, v in parts if v is not None) / den if den else None
    below200 = any("below its 200-day" in x for x in tech_why)
    reasons, action = [], "HOLD"
    if f is not None and tech is not None and f < 35 and tech < 35:
        action = "SELL"
        reasons.append("weak fundamentals and weak price trend together")
    if p20 is not None and p20 < 0.40 and below200 and (sent or 0) < -0.1:
        action = "SELL"
        reasons.append(f"model gives only {p20:.0%} chance of a rise in 20 days, below trend, negative news")
    if any("auditor" in g.lower() or "pledge" in g.lower() for g in gov_flags):
        action = "SELL" if action == "SELL" or (tech is not None and tech < 50) else "REVIEW"
        reasons.append("governance filing: " + "; ".join(gov_flags))
    if action == "HOLD" and score is not None and score < 45:
        action = "REVIEW"
        reasons.append(f"overall score {score:.0f}/100 is low")
    if weight_pct > 20:
        reasons.append(f"concentration: {weight_pct:.0f}% of your portfolio — consider trimming to manage risk")
        if action == "HOLD":
            action = "REVIEW"
    reasons += [f"technical: {x}" for x in tech_why] + [f"fundamental: {x}" for x in f_why]
    if pred:
        reasons.append(f"forecast 20d: P(up) {p20:.0%}, median {pred.get('exp_pct_20d', 0):+.1f}% "
                       f"(80% range {pred.get('low_pct_20d', 0):+.1f}% to {pred.get('high_pct_20d', 0):+.1f}%)")
    if sent is not None:
        reasons.append(f"news sentiment {sent:+.2f}")
    return {"symbol": sym, "score": None if score is None else round(score, 1), "action": action,
            "fundamental": None if f is None else round(f, 1), "technical": tech,
            "p_up_20d": p20, "sentiment": sent, "reasons": reasons}


def run(account_id: int | None = None) -> pd.DataFrame:
    """Review the latest holdings snapshot of an account using everything the system knows."""
    from . import browser_capture, sentiment
    from .daily import events_frame, load_latest
    from .data import fundamentals as screener
    from .kite import settings, sync
    from .scoring.scores import scorecard
    hold = sync.holdings_frame(account_id)
    if hold.empty:
        return pd.DataFrame()
    try:
        bench = sync.candles(settings.BENCHMARK)
    except KeyError:
        bench = None
    latest = load_latest() or {}
    preds = {p["symbol"]: p for p in latest.get("predictions", [])}
    try:
        sents = dict(zip(*sentiment.latest()[["symbol", "sent"]].values.T))
    except Exception:
        sents = {}
    cap = browser_capture.latest_day()
    caps = {sym: d for src, sym, d in cap.get("rows", []) if sym}
    from .exchange_fundamentals import for_symbols
    exch = for_symbols(list(hold.tradingsymbol))
    try:
        ev = events_frame()
    except Exception:
        ev = pd.DataFrame(columns=["symbol", "kind", "filed_at"])
    rows = []
    for h in hold.itertuples(index=False):
        sym = h.tradingsymbol
        try:
            px = sync.candles(sym)
        except KeyError:
            px = None
        df = screener.load(sym)
        if df is not None:
            try:
                comp = scorecard(df, price=h.last_price)["composite_value_score"]
                fund = (comp, [f"Graham/Piotroski/Buffett composite {comp:.0f}/100"])
            except Exception:
                fund = fundamental_from_capture(merged_fundamentals(caps.get(sym), exch.get(sym)))
        else:
            fund = fundamental_from_capture(merged_fundamentals(caps.get(sym), exch.get(sym)))
        recent = ev[(ev.symbol == sym)] if not ev.empty else ev
        if not recent.empty:
            recent = recent[pd.to_datetime(recent.filed_at, utc=True) >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=365)]
        gov = [f"{k} filing" for k in sorted(set(recent.kind)) if k in ("auditor", "pledge")] if not recent.empty else []
        r = review_one(sym, px, bench, fund, preds.get(sym), sents.get(sym), gov, float(h.weight_pct))
        r.update(qty=int(h.qty), value=float(h.value), pnl_pct=float(h.pnl_pct) if not np.isnan(h.pnl_pct) else None,
                 weight_pct=float(h.weight_pct), last_price=float(h.last_price))
        rows.append(r)
    order = {"SELL": 0, "REVIEW": 1, "HOLD": 2}
    return pd.DataFrame(rows).sort_values(by=["action", "score"], key=lambda s: s.map(order) if s.name == "action" else s)
