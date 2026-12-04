"""Chartink alert webhook receiver (Chartink Premium: Alerts -> "Webhook url").

When one of your Chartink scan alerts fires, Chartink POSTs the matching stocks to
https://<PRIVATE_DOMAIN>/hooks/chartink/<CHARTINK_WEBHOOK_SECRET>, for example:
  {"stocks": "SEPOWER,ASTEC", "trigger_prices": "3.75,541.8", "triggered_at": "2:34 pm",
   "scan_name": "Short term breakouts", "scan_url": "short-term-breakouts", "alert_name": "..."}
Each scan becomes a list for the day (screen "CK <scan name>"). The first word of the scan (or alert) name
routes it:
  DT ...    day trade: its stocks join the live intraday scan, which re-runs within a few minutes
  BTST ...  buy today, sell tomorrow: joins the live BTST scan (re-run from 14:30)
  DS ...    day-trade SHORT: joins the short list of the live intraday scan (re-run within a few minutes),
            under the short list's own rules (weak market only, liquid F&O stocks, not near the upper circuit)
  SW ... / anything else   swing: joins the next pre-market / after-close scan
Kamao still checks every stock itself (plan, risk, AI review); a Chartink hit is one more setup, and each
scan learns its own weight from how its picks turn out. No Chartink login is stored here.
"""
from __future__ import annotations
import datetime as dt
import re
from sqlalchemy import select
from .kite.store import BrowserCapture, Session, init_db

SYMBOL = re.compile(r"[A-Z0-9&\-]{1,32}")
MAX_HITS = 500
MODES = {"DT": "intraday", "BTST": "btst", "SW": "swing", "DS": "ishort"}


def mode_for(scan: str) -> str:
    """'DT Opening range breakout' -> 'intraday'; unprefixed scans are swing."""
    first = re.split(r"[\s_\-:]+", str(scan or "").strip().upper(), maxsplit=1)[0]
    return MODES.get(first, "swing")


def setup_key(scan: str) -> str:
    """Learning key for one Chartink scan: 'DT Opening range breakout' -> 'ck_opening_range_breakout'."""
    words = re.findall(r"[a-z0-9]+", str(scan or "").lower())
    if words and words[0].upper() in MODES:
        words = words[1:]
    return "ck_" + ("_".join(words)[:32] or "alert")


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
        hits.append({"symbol": sym, "price": price, "at": at, "scan": scan, "mode": mode_for(scan)})
    if not hits:
        return 0
    init_db()
    day = today or dt.date.today()
    source = f"screen:CK {_name(payload)}"
    with Session() as s:
        row = s.scalar(select(BrowserCapture).where(BrowserCapture.captured_on == day, BrowserCapture.source == source,
                                                    BrowserCapture.symbol.is_(None)))
        old = dict(row.data) if row else {}
        data = {"via": "chartink", "mode": mode_for(scan), "scan_url": str(payload.get("scan_url", ""))[:120],
                "symbols": sorted(set(old.get("symbols", [])) | {h["symbol"] for h in hits}),
                "hits": (old.get("hits", []) + hits)[-MAX_HITS:]}
        if row:
            row.data = data
        else:
            s.add(BrowserCapture(captured_on=day, source=source, symbol=None, data=data))
        s.commit()
    return len(hits)


def flagged(mode: str, day: dt.date | None = None) -> dict[str, list[str]]:
    """Stocks today's Chartink alerts flagged for one mode: {symbol: [scan names]}."""
    out: dict[str, list[str]] = {}
    for h in today_hits(day):
        if h.get("mode", mode_for(h.get("scan", ""))) == mode:
            names = out.setdefault(h["symbol"], [])
            if h.get("scan") and h["scan"] not in names:
                names.append(h["scan"])
    return out


def today_hits(today: dt.date | None = None) -> list[dict]:
    """Every alert hit received today, newest first."""
    init_db()
    day = today or dt.date.today()
    with Session() as s:
        rows = s.scalars(select(BrowserCapture).where(BrowserCapture.captured_on == day,
                                                      BrowserCapture.source.like("screen:CK %"))).all()
    hits = [h for r in rows for h in r.data.get("hits", [])]
    return list(reversed(hits))
