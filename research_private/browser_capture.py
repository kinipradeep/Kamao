"""Import the daily Claude-in-Chrome capture into the private DB.

The scheduled browser session (your own Chrome, your own logins to Screener etc.) writes one JSON
file per day to Google Drive: Kamao/browser-captures/YYYY-MM-DD.json. Sync that folder to
PRIVATE_DATA_DIR/browser_captures/ on the VM (e.g. `rclone sync gdrive:Kamao/browser-captures ...`),
then this importer loads it. Personal research only — never shown on the public site.

File schema:
{
  "date": "2026-12-01",
  "market": {"nifty_close": 24310.5, "nifty_chg_pct": -0.4, "breadth": "...", "notes": "..."},
  "companies": [
    {"symbol": "TCS", "source": "screener", "pe": 28.1, "roce": 61.2, "roe": 49.0, "debt_to_equity": 0.1,
     "promoter_holding": 71.8, "pledged_pct": 0, "sales_growth_3y": 11.2, "profit_growth_3y": 9.8,
     "notes": "Q2 results: revenue +5% YoY ..."}
  ],
  "screens": [{"name": "My quality screen", "source": "screener", "symbols": ["TCS", "INFY"]},
              {"name": "Streak RSI breakout", "source": "streak", "symbols": ["POLYCAB"]},
              {"name": "Chartink 20D high", "source": "chartink", "symbols": ["KPITTECH"]}],
  "tomorrow": ["Results: INFY, HCLTECH", "Board meeting: ..."]
}
"""
from __future__ import annotations
import datetime as dt
import json
import logging
from sqlalchemy import select
from .kite import settings
from .kite.store import BrowserCapture, Session, init_db

log = logging.getLogger("browser_capture")
FOLDER = settings.PRIVATE_DIR / "browser_captures"
NUMERIC = {"pe", "roce", "roe", "debt_to_equity", "promoter_holding", "pledged_pct", "sales_growth_3y",
           "profit_growth_3y", "market_cap_cr", "price", "book_value", "dividend_yield"}


def _clean_company(c: dict) -> dict | None:
    sym = str(c.get("symbol", "")).upper().strip()
    if not sym or not sym.replace("-", "").replace("&", "").isalnum() or len(sym) > 32:
        return None
    out = {"symbol": sym, "source": str(c.get("source", "browser"))[:32]}
    for k in NUMERIC:
        if k in c:
            try:
                out[k] = float(c[k])
            except (TypeError, ValueError):
                pass
    if c.get("notes"):
        out["notes"] = str(c["notes"])[:2000]
    return out


def import_file(path) -> int:
    data = json.loads(path.read_text())
    day = dt.date.fromisoformat(str(data["date"])[:10])
    rows = []
    if data.get("market"):
        rows.append(("market", None, {k: v for k, v in data["market"].items()
                                      if isinstance(v, (int, float, str))}))
    for c in data.get("companies", []):
        cc = _clean_company(c)
        if cc:
            rows.append((cc.pop("source"), cc["symbol"], cc))
    for sc in data.get("screens", []):
        syms = [s.upper() for s in sc.get("symbols", []) if isinstance(s, str)][:500]
        rows.append(("screen:" + str(sc.get("name", "unnamed"))[:24], None, {"symbols": syms}))
    if data.get("tomorrow"):
        rows.append(("tomorrow", None, {"items": [str(x)[:300] for x in data["tomorrow"]][:50]}))
    init_db()
    n = 0
    with Session() as s:
        for source, sym, payload in rows:
            row = s.scalar(select(BrowserCapture).where(BrowserCapture.captured_on == day,
                                                        BrowserCapture.source == source,
                                                        BrowserCapture.symbol.is_(None) if sym is None
                                                        else BrowserCapture.symbol == sym))
            if row:
                row.data = payload
            else:
                s.add(BrowserCapture(captured_on=day, source=source, symbol=sym, data=payload))
                n += 1
        s.commit()
    return n


# Screener screen export (CSV): column name, lower case -> our field
_CSV = {"nse code": "symbol", "price to earning": "pe", "return on capital employed": "roce", "return on equity": "roe",
        "debt to equity": "debt_to_equity", "pledged percentage": "pledged_pct", "promoter holding": "promoter_holding",
        "profit growth 3years": "profit_growth_3y", "sales growth 3years": "sales_growth_3y",
        "market capitalization": "market_cap_cr", "profit growth": "profit_growth_1y",
        "cash from operations last year": "_cfo", "profit after tax last year": "_pat",
        "profit after tax preceding year": "_pat_prev"}
CSV_NEEDED = ("NSE Code", "Return on equity", "Return on capital employed", "Debt to equity", "Pledged percentage",
              "Price to Earning", "Cash from operations last year", "Profit after tax last year",
              "Profit after tax preceding year")


def import_screener_csv(text: str, day: dt.date | None = None) -> dict:
    """The owner's own Screener screen export, private research only. Returns {"rows": n, "missing": [columns]}."""
    import csv
    import io
    import math
    day = day or dt.date.today()
    rd = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    names = {c: _CSV[c.strip().lower()] for c in rd.fieldnames or [] if c and c.strip().lower() in _CSV}
    if "symbol" not in names.values():
        raise ValueError("no 'NSE Code' column: export the screen from Screener as CSV")
    missing = [c for c in CSV_NEEDED if _CSV[c.lower()] not in names.values()]
    init_db()
    n = 0
    with Session() as s:
        have = {x.symbol: x for x in s.scalars(select(BrowserCapture).where(
            BrowserCapture.captured_on == day, BrowserCapture.source == "screener-csv"))}
        for raw in rd:
            row = {}
            for c, k in names.items():
                v = (raw.get(c) or "").strip()
                if k == "symbol":
                    row[k] = v.upper()
                    continue
                try:
                    x = float(v.replace(",", ""))
                except ValueError:
                    continue
                if math.isfinite(x):
                    row[k] = x
            sym = row.pop("symbol", "")
            if not sym or len(sym) > 32 or not sym.replace("-", "").replace("&", "").isalnum():
                continue
            cfo, pat, prev = row.pop("_cfo", None), row.pop("_pat", None), row.pop("_pat_prev", None)
            if pat is not None:
                row["net_profit_fy"] = pat
                if cfo is not None and pat > 0:
                    row["cfo_to_profit"] = round(cfo / pat, 2)
                if prev is not None:
                    row["profit_years"], row["loss_years"] = 2, int(pat <= 0) + int(prev <= 0)
            if not row:
                continue
            if sym in have:
                have[sym].data = row
            else:
                have[sym] = BrowserCapture(captured_on=day, source="screener-csv", symbol=sym, data=row)
                s.add(have[sym])
            n += 1
        s.commit()
    return {"rows": n, "missing": missing}


def run() -> int:
    FOLDER.mkdir(parents=True, exist_ok=True)
    total = 0
    for p in sorted(FOLDER.glob("*.json")):
        try:
            total += import_file(p)
        except Exception as e:
            log.warning("skip %s: %s", p.name, e)
    return total


def latest_day() -> dict:
    init_db()
    with Session() as s:
        day = s.scalar(select(BrowserCapture.captured_on).order_by(BrowserCapture.captured_on.desc()).limit(1))
        if not day:
            return {}
        rows = s.scalars(select(BrowserCapture).where(BrowserCapture.captured_on == day)).all()
    return {"date": day, "rows": [(r.source, r.symbol, r.data) for r in rows]}


def screen_symbols(days: int = 7) -> set[str]:
    """Symbols from your saved screens in the last week — added to the prediction universe."""
    init_db()
    since = dt.date.today() - dt.timedelta(days=days)
    with Session() as s:
        rows = s.scalars(select(BrowserCapture).where(BrowserCapture.captured_on >= since,
                                                      BrowserCapture.source.like("screen:%"))).all()
    return {sym for r in rows for sym in r.data.get("symbols", [])}
