"""Chartink alert webhook receiver (Chartink Premium: Alerts -> "Webhook url").

When one of your Chartink scan alerts fires, Chartink POSTs the matching stocks to
https://<PRIVATE_DOMAIN>/hooks/chartink/<CHARTINK_WEBHOOK_SECRET>, for example:
  {"stocks": "SEPOWER,ASTEC", "trigger_prices": "3.75,541.8", "triggered_at": "2:34 pm",
   "scan_name": "Short term breakouts", "scan_url": "short-term-breakouts", "alert_name": "..."}
Each scan becomes a list for the day (screen "CK <scan name>"), so its stocks join the next market scan
and get the full analysis + AI review on the Recommendations page. No Chartink login is stored here.
"""
from __future__ import annotations
import datetime as dt
import re
from sqlalchemy import select
from .kite.store import BrowserCapture, Session, init_db

SYMBOL = re.compile(r"[A-Z0-9&\-]{1,32}")
MAX_HITS = 500


def _name(payload: dict) -> str:
    raw = str(payload.get("scan_name") or payload.get("alert_name") or "alert")
    return re.sub(r"[^A-Za-z0-9 _\-]", "", raw).strip()[:21] or "alert"


def record(payload: dict, today: dt.date | None = None) -> int:
    """Store one alert. Returns how many valid NSE symbols it carried."""
    if not isinstance(payload, dict):
        return 0
    stocks = [s.strip().upper().removeprefix("NSE:") for s in str(payload.get("stocks", ""))[:20_000].split(",")]
    prices = [p.strip() for p in str(payload.get("trigger_prices", "")).split(",")]
    at = str(payload.get("triggered_at", ""))[:20]
    scan = str(payload.get("scan_name") or payload.get("alert_name") or "")[:80]
    hits = []
    for i, sym in enumerate(stocks[:200]):
        if not SYMBOL.fullmatch(sym) or sym.isdigit():
            continue
        try:
            price = float(prices[i]) if i < len(prices) and prices[i] else None
        except ValueError:
            price = None
        hits.append({"symbol": sym, "price": price, "at": at, "scan": scan})
    if not hits:
        return 0
    init_db()
    day = today or dt.date.today()
    source = f"screen:CK {_name(payload)}"
    with Session() as s:
        row = s.scalar(select(BrowserCapture).where(BrowserCapture.captured_on == day, BrowserCapture.source == source,
                                                    BrowserCapture.symbol.is_(None)))
        old = dict(row.data) if row else {}
        data = {"via": "chartink", "scan_url": str(payload.get("scan_url", ""))[:120],
                "symbols": sorted(set(old.get("symbols", [])) | {h["symbol"] for h in hits}),
                "hits": (old.get("hits", []) + hits)[-MAX_HITS:]}
        if row:
            row.data = data
        else:
            s.add(BrowserCapture(captured_on=day, source=source, symbol=None, data=data))
        s.commit()
    return len(hits)


def today_hits(today: dt.date | None = None) -> list[dict]:
    """Every alert hit received today, newest first."""
    init_db()
    day = today or dt.date.today()
    with Session() as s:
        rows = s.scalars(select(BrowserCapture).where(BrowserCapture.captured_on == day,
                                                      BrowserCapture.source.like("screen:CK %"))).all()
    hits = [h for r in rows for h in r.data.get("hits", [])]
    return list(reversed(hits))
