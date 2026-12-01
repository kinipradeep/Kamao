"""Daily research pipeline (runs after market close):
sentiment -> prices -> events -> prediction v2 -> LLM views -> log + score -> save results.

  python -m research_private.daily            # full run
  python -m research_private.daily --no-llm   # quant + lexicon sentiment only (no API cost)
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import logging
import pandas as pd
from sqlalchemy import select
from . import bot, llm, sentiment
from .kite import settings as ksettings
from .predict import overlay, tracker, v2

log = logging.getLogger("daily")
RESULTS = ksettings.PRIVATE_DIR / "predictions_latest.json"


def events_frame() -> pd.DataFrame:
    """Point-in-time corporate events from the public filings DB."""
    from invplat.db import Event, Filing, Session
    rows = []
    with Session() as s:
        for f in s.scalars(select(Filing).where(Filing.symbol.is_not(None), Filing.category.in_(
                ["board_meeting", "results", "kmp_change", "auditor", "pledge"]))):
            kind = f.category
            if kind == "kmp_change":
                text = f"{f.subject} {f.detail or ''}".lower()
                if not any(w in text for w in ("resign", "cessation")):
                    continue
                kind = "kmp_exit"
            rows.append({"symbol": f.symbol, "filed_at": f.filed_at, "kind": kind, "event_date": None, "fid": f.id})
        evd = dict(s.execute(select(Event.filing_id, Event.event_date)).all())
    df = pd.DataFrame(rows, columns=["symbol", "filed_at", "kind", "event_date", "fid"])
    if not df.empty:
        df["event_date"] = df.fid.map(evd)
    return df


def headlines_for(symbols: list[str], days: int = 14) -> dict[str, list[str]]:
    from invplat.db import Filing, News, Session
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    out = {s: [] for s in symbols}
    with Session() as s:
        for n in s.scalars(select(News).where(News.published_at >= since).order_by(News.published_at.desc()).limit(3000)):
            for sym in n.symbols or []:
                if sym in out:
                    out[sym].append(f"[news {n.published_at:%d %b}] {n.title}")
        for f in s.scalars(select(Filing).where(Filing.filed_at >= since, Filing.symbol.in_(symbols))
                           .order_by(Filing.filed_at.desc())):
            out[f.symbol].append(f"[filing {f.filed_at:%d %b}] {f.subject}")
    return out


def run(use_llm: bool = True, horizons=(5, 20), sync_prices: bool = True) -> dict:
    from .agent import load_prices, universe
    if use_llm:
        log.info("sentiment: %s new scores", sentiment.run())
    else:
        sentiment.run(provider_name="lexicon")
    prices, bench = load_prices(universe(), sync=sync_prices)
    tracker.evaluate(prices)
    res = v2.run(prices, bench, sentiment.daily(), events_frame(), horizons)
    preds, as_of = res["predictions"], res["as_of"].date()
    tracker.log(preds, "quant", as_of, horizons)
    views = {}
    if use_llm:
        providers = llm.configured("OVERLAY_PROVIDERS", "anthropic,gemini,openai")
        panel = v2.build(prices, bench, sentiment.daily(), None, horizons)
        latest = panel[panel.date == panel.date.max()]
        h = horizons[-1]
        views = overlay.run(preds, latest, headlines_for(preds.symbol.tolist()), providers, h=h,
                            always=ksettings.WATCHLIST, lessons=bot.recent_lessons())
        for pid, df in views.items():
            if not df.empty:
                tracker.log(df, f"llm:{pid}", as_of, (h,), dict(zip(df.symbol, df.rationale)))
    h = horizons[-1]
    blended = overlay.blend(preds, views, tracker.blend_weights(h), h)
    preds = preds.merge(blended[["symbol", f"p_up_{h}d_blend"]], on="symbol", how="left")
    payload = {
        "as_of": str(as_of),
        "predictions": json.loads(preds.round(4).to_json(orient="records")),
        "llm_views": {k: json.loads(v.round(4).to_json(orient="records")) for k, v in views.items()},
        "validation": {str(hh): json.loads(m.metrics.round(4).to_json(orient="records"))
                       for hh, m in res["models"].items()},
        "calibration": {str(hh): {**m.calib_metrics, "range_widen": m.widen} for hh, m in res["models"].items()},
        "weights": tracker.blend_weights(h),
    }
    RESULTS.write_text(json.dumps(payload, default=str))
    payload["ideas"] = run_bot(payload, prices, use_llm)
    return payload


def run_bot(payload: dict, prices: dict, use_llm: bool) -> dict:
    """Score matured ideas, reward the strategies, write post-mortems, then propose today's ideas
    sized for the admin's account (the admin still chooses what and how much to trade)."""
    closed = bot.outcomes(prices)
    weights = bot.learn(closed) if closed else bot.arm_weights()
    lessons = 0
    if use_llm and closed:
        provs = llm.configured("SENTIMENT_PROVIDER", "anthropic")
        lessons = bot.write_lessons(closed, provs[0] if provs else None, headlines_for)
    equity, risk_pct, max_value, held = _admin_sizing()
    ideas = bot.propose(payload, prices, equity, risk_pct, max_value, held)
    return {"closed": len(closed), "lessons": lessons, "proposed": len(ideas), "weights": weights,
            "threshold": bot.threshold()}


def _admin_sizing():
    from sqlalchemy import select as sel
    from .kite import sync
    from .kite.store import KiteAccount, PrivateUser, Session as PS
    with PS() as s:
        admin = s.scalar(sel(PrivateUser).where(PrivateUser.role == "admin"))
        acct = s.scalar(sel(KiteAccount).where(KiteAccount.owner_id == admin.id)) if admin else None
    acct_id = acct.id if acct else None
    margins, _ = sync.latest_snapshot("margins", acct_id)
    equity = float(((margins or {}).get("equity") or {}).get("net") or 0)
    hold = sync.holdings_frame(acct_id)
    held = set(hold.tradingsymbol) if not hold.empty else set()
    return equity, (acct.risk_per_trade_pct if acct else 1.0), (acct.max_order_value if acct else 1e5), held


def load_latest() -> dict | None:
    return json.loads(RESULTS.read_text()) if RESULTS.exists() else None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args()
    out = run(use_llm=not a.no_llm)
    print(f"{len(out['predictions'])} predictions as of {out['as_of']}; weights {out['weights']}")
