"""News + filing sentiment, per company, from the items the public agents collected.

Reads the public DB (headlines/links and filing subjects/AI digests only — never article bodies),
scores each item for each company it concerns with the configured LLM, stores scores privately,
and aggregates them into a decayed daily sentiment per symbol for the prediction engine.
"""
from __future__ import annotations
import datetime as dt
import logging
import numpy as np
import pandas as pd
from sqlalchemy import select
from . import llm
from .kite.store import SentimentScore, Session as PSession, init_db

log = logging.getLogger("sentiment")
EVENTS = ["earnings", "order_win", "management", "regulatory", "deal", "rating", "capital", "macro", "other"]
SYSTEM = ("You rate how Indian stock-market news affects specific listed companies. Judge only the text given. "
          "sentiment: -1 (clearly negative for the company's shareholders) to +1 (clearly positive); 0 if neutral "
          "or unclear. relevance: 0 (company barely mentioned) to 1 (the item is about it). Return JSON only.")
PROMPT = """Score each item. Only use NSE symbols from that item's candidates; add at most 2 more NSE symbols
only if the company is named explicitly.
Return {{"items": [{{"id": <id>, "scores": [{{"symbol": "TCS", "sentiment": 0.4, "relevance": 0.9,
"event": one of {events}}}]}}]}}

Items:
{items}"""


def _public():
    from invplat.db import Company, Filing, News, Session, Summary   # public data, read-only use
    return Company, Filing, News, Session, Summary


def pending_items(provider_id: str, since: dt.datetime, limit: int = 200) -> list[dict]:
    Company, Filing, News, Session, Summary = _public()
    init_db()
    with PSession() as ps:
        done = {(k, i) for k, i in ps.execute(select(SentimentScore.item_kind, SentimentScore.item_id)
                                               .where(SentimentScore.provider == provider_id))}
    items = []
    with Session() as s:
        for n in s.scalars(select(News).where(News.published_at >= since).order_by(News.published_at.desc())
                           .limit(limit)):
            if ("news", n.id) not in done:
                items.append({"kind": "news", "id": n.id, "text": n.title, "candidates": n.symbols or [],
                              "published_at": n.published_at})
        rows = s.execute(select(Filing, Summary).join(Summary, Summary.filing_id == Filing.id, isouter=True)
                         .where(Filing.filed_at >= since, Filing.symbol.is_not(None))
                         .order_by(Filing.filed_at.desc()).limit(limit)).all()
        for f, sm in rows:
            if ("filing", f.id) not in done:
                text = f"{f.subject}. {sm.summary if sm else (f.detail or '')[:400]}"
                items.append({"kind": "filing", "id": f.id, "text": text, "candidates": [f.symbol],
                              "published_at": f.filed_at})
        known = set(s.scalars(select(Company.nse_symbol).where(Company.nse_symbol.is_not(None))))
    return [dict(i, known=known) for i in items]


def score(items: list[dict], provider: llm.Provider, batch: int = 20) -> int:
    if not items:
        return 0
    known = items[0]["known"]
    n = 0
    for i in range(0, len(items), batch):
        chunk = items[i:i + batch]
        if isinstance(provider, llm.Lexicon):
            results = [{"id": f"{it['kind']}-{it['id']}",
                        "scores": [{"symbol": c, "sentiment": provider.score(it["text"]), "relevance": 0.8,
                                    "event": "other"} for c in it["candidates"]]} for it in chunk]
        else:
            listing = "\n".join(f'- id: "{it["kind"]}-{it["id"]}" | candidates: {it["candidates"] or "none"} | '
                                f'{it["text"][:500]}' for it in chunk)
            try:
                out = provider.complete_json(SYSTEM, PROMPT.format(events=EVENTS, items=listing))
                results = out.get("items", []) if isinstance(out, dict) else out
            except Exception as e:
                log.warning("sentiment batch failed (%s): %s", provider.id, e)
                LAST_ERRORS.append(f"{provider.id}: {type(e).__name__}: {e}"[:240])
                continue
        by_id = {f"{it['kind']}-{it['id']}": it for it in chunk}
        with PSession() as ps:
            for r in results:
                it = by_id.get(str(r.get("id")))
                if not it:
                    continue
                for sc in r.get("scores", []):
                    sym = str(sc.get("symbol", "")).upper().strip()
                    if sym not in known:                 # never trust a model-invented ticker
                        continue
                    try:
                        sent = float(np.clip(float(sc.get("sentiment", 0)), -1, 1))
                        rel = float(np.clip(float(sc.get("relevance", 0)), 0, 1))
                    except (TypeError, ValueError):
                        continue
                    ev = sc.get("event") if sc.get("event") in EVENTS else "other"
                    exists = ps.scalar(select(SentimentScore.id).where(
                        SentimentScore.item_kind == it["kind"], SentimentScore.item_id == it["id"],
                        SentimentScore.symbol == sym, SentimentScore.provider == provider.id))
                    if not exists:
                        ps.add(SentimentScore(item_kind=it["kind"], item_id=it["id"], symbol=sym, sentiment=sent,
                                              relevance=rel, event=ev, provider=provider.id,
                                              published_at=it["published_at"]))
                        n += 1
            ps.commit()
    return n


LAST_ERRORS: list[str] = []


def _status_file():
    from .kite import settings as ks
    return ks.PRIVATE_DIR / "sentiment_status.json"


def last_status() -> dict:
    import json
    try:
        return json.loads(_status_file().read_text())
    except (OSError, ValueError):
        return {}


def run(hours: int = 48, provider_name: str | None = None) -> int:
    """Score new headlines and filings. If the AI provider isn't set up or every AI batch fails, the word-list
    (lexicon) scorer is used instead so sentiment keeps arriving; what happened is saved for the health page."""
    import json
    import os
    name = provider_name or os.getenv("SENTIMENT_PROVIDER", "anthropic")
    note = None
    try:
        provider = llm.get(name)
    except ValueError as e:
        log.warning("%s; falling back to lexicon", e)
        note = f"{e}; using the word-list scorer instead"
        provider = llm.get("lexicon")
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    items = pending_items(provider.id, since)
    LAST_ERRORS.clear()
    n = score(items, provider)
    if not n and LAST_ERRORS and not isinstance(provider, llm.Lexicon):
        note = f"every {provider.id} batch failed ({LAST_ERRORS[0]}); used the word-list scorer instead"
        provider = llm.get("lexicon")
        items = pending_items(provider.id, since)
        n = score(items, provider)
    st = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "provider": provider.id, "items": len(items),
          "with_stocks": sum(1 for i in items if i["candidates"]), "scored": n, "note": note,
          "errors": LAST_ERRORS[:3]}
    try:
        _status_file().write_text(json.dumps(st))
    except OSError:
        pass
    return n


def daily(half_life_days: float = 3.0, provider_id: str | None = None, prior: float = 0.15) -> pd.DataFrame:
    """Per symbol per calendar day: decayed relevance-weighted sentiment and item counts.
    Point-in-time: day D only uses items published on or before D. `prior` shrinks towards 0 when
    little recent news exists, so a single old headline fades out instead of persisting."""
    init_db()
    with PSession() as ps:
        q = select(SentimentScore.symbol, SentimentScore.published_at, SentimentScore.sentiment,
                   SentimentScore.relevance)
        if provider_id:
            q = q.where(SentimentScore.provider == provider_id)
        rows = ps.execute(q).all()
    if not rows:
        return pd.DataFrame(columns=["date", "symbol", "sent", "sent_n5"])
    df = pd.DataFrame(rows, columns=["symbol", "ts", "s", "r"])
    df["date"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert("Asia/Kolkata").dt.normalize().dt.tz_localize(None)
    g = df.assign(ws=df.s * df.r).groupby(["symbol", "date"]).agg(ws=("ws", "sum"), w=("r", "sum"), n=("s", "size"))
    alpha = 1 - 0.5 ** (1 / half_life_days)
    out = []
    for sym, d in g.groupby(level=0):
        d = d.droplevel(0)
        idx = pd.date_range(d.index.min(), max(d.index.max(), pd.Timestamp.today().normalize()), freq="D")
        d = d.reindex(idx, fill_value=0)
        ews = d["ws"].ewm(alpha=alpha, adjust=False).mean()
        ew = d["w"].ewm(alpha=alpha, adjust=False).mean()
        out.append(pd.DataFrame({"date": idx, "symbol": sym, "sent": (ews / (ew + prior)).fillna(0.0),
                                 "sent_n5": d["n"].rolling(5, min_periods=1).sum().values}))
    return pd.concat(out, ignore_index=True)


def latest(symbols: list[str] | None = None) -> pd.DataFrame:
    d = daily()
    if d.empty:
        return d
    d = d.sort_values("date").groupby("symbol").tail(1)
    return d[d.symbol.isin(symbols)] if symbols else d
