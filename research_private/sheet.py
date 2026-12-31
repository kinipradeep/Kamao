"""Fundamentals by spreadsheet (owner decision, 31 Dec 2026): export the stocks that lack data, fill the file in (by hand or
with Claude's help), upload it back. An optional extra source for the private app; Kamao's own collection doesn't depend on it.

Every row passes figures.check before it is stored, with its document link. NSE's figures come first, then the company's own
site; uploaded ones only fill gaps, and a disagreement of more than 2% with either blocks the stock like any other conflict.
"""
from __future__ import annotations
import datetime as dt
import io
import logging
from sqlalchemy import delete, select
from . import figures
from .kite.store import Session, SheetFigure, init_db

log = logging.getLogger("sheet")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def needed(limit: int = 0) -> list[dict]:
    """Rows for the workbook: every followed stock whose fundamentals are incomplete, most important first."""
    from . import coverage, exchange_fundamentals, kindex
    today = dt.datetime.now(IST).date()
    symbols = [s for s in kindex.equities_only(coverage.focus(figures.MAX_ROWS)) if not kindex.NOT_A_COMPANY.search(s)]
    fund = kindex.load_fundamentals(symbols, today)
    sectors = kindex.company_facts(symbols).industry.map(kindex.sector_of)
    gate = kindex.fundamental_gate(symbols, fund, sectors, kindex.cfg())
    names, why = _names(symbols), _priority()
    raw = exchange_fundamentals.for_symbols(symbols)
    out = []
    for s in symbols:
        if gate[s][0] != "no data":
            continue
        name, isin = names.get(s, (None, None))
        out.append({"symbol": s, "company": name, "isin": isin, "priority": why.get(s, "Followed"),
                    "type": "Lender" if sectors.get(s) == "Financials" else "Company",
                    "missing": gate[s][1].removeprefix("missing: "),
                    "note": f"Kamao has accounts to {raw[s]['fy_end']}" if (raw.get(s) or {}).get("fy_end") else None})
    return out[:limit] if limit else out


def _names(symbols: list[str]) -> dict[str, tuple[str, str]]:
    try:
        from invplat.db import Company, Session as Pub
        with Pub() as s:
            return {sym: (n, i) for sym, n, i in s.execute(select(Company.nse_symbol, Company.name, Company.isin)
                                                           .where(Company.nse_symbol.in_(symbols)))}
    except Exception as e:
        log.info("company names unavailable: %s", e)
        return {}


def _priority() -> dict[str, str]:
    from . import kindex
    from .kite.store import AutoPosition, IndexHolding
    from .kite.sync import holdings_frame
    last = kindex.latest_rebalance()
    out = {w["symbol"]: "Waiting list" for w in ((kindex.state().get("scores") or {}).get("waiting") or [])}
    out |= {m["symbol"]: "Index" for m in (last.members if last else [])}
    try:
        h = holdings_frame()
        out |= {} if h.empty else {s: "Held" for s in h.tradingsymbol}
    except Exception as e:
        log.info("holdings unavailable: %s", e)
    with Session() as s:
        for col, cond in ((IndexHolding.symbol, IndexHolding.qty > 0), (AutoPosition.symbol, AutoPosition.status == "open")):
            out |= {x: "Held" for x in s.scalars(select(col).where(cond))}
    return out


def export() -> bytes:
    buf = io.BytesIO()
    figures.write(needed(), buf)
    return buf.getvalue()


def load(data: bytes) -> dict:
    """Check and store an uploaded workbook. {"saved", "ready", "problems": [(symbol, [reasons])], "empty"}."""
    rows = figures.read(io.BytesIO(data))
    today = dt.datetime.now(IST).date()
    got = [(r, figures.check(r, today)) for r in rows if figures.filled(r)]
    seen, twice = set(), set()
    for _, c in got:
        (twice if c["symbol"] in seen else seen).add(c["symbol"])
    known = _names([c["symbol"] for _, c in got])
    size = _market_caps([c["symbol"] for _, c in got if c["accounts"]])
    problems, saved, ready = [], 0, 0
    init_db()
    with Session() as s:
        for raw, c in got:
            sym, why = c["symbol"], list(c["problems"])
            if sym in twice:
                problems.append((sym, ["listed more than once: keep one row"]))
                continue
            isin = str(raw.get("isin") or "").strip().upper()
            if known and (sym not in known or (isin and isin != known[sym][1])):
                problems.append((sym or "?", ["not a company Kamao knows, or the ISIN is another company's"]))
                continue
            if c["accounts"] and (odd := _wrong_unit(c["accounts"]["items"], size.get(sym))):
                why.append(odd)
                c["accounts"] = None
            for kind, key in (("accounts", "end"), ("holding", "quarter_end")):
                if d := c[kind]:
                    s.execute(delete(SheetFigure).where(SheetFigure.symbol == sym, SheetFigure.kind == kind))
                    s.add(SheetFigure(symbol=sym, kind=kind, period_end=dt.date.fromisoformat(d[key]), data=d, source_url=d["url"]))
            saved += bool(c["accounts"] or c["holding"])
            ready += not why
            if why:
                problems.append((sym, why))
        s.commit()
    return {"saved": saved, "ready": ready, "problems": problems, "empty": len(rows) - len(got)}


def _market_caps(symbols: list[str]) -> dict[str, float]:
    from . import coverage, kindex
    shares, close = kindex.company_facts(symbols).shares_cr if symbols else {}, coverage._closes(symbols)
    return {s: float(shares[s]) * close[s] for s in close if kindex._have(shares.get(s))}


def _wrong_unit(items: dict, mcap: float | None) -> str | None:
    """Figures typed in lakh or million instead of crore still add up; against the market value they stand out."""
    eq, np_ = items.get("total_equity"), items.get("net_profit")
    if mcap and eq and eq > 0 and not 0.1 <= mcap / eq <= 200:
        return f"check the unit: equity of ₹{eq:,.0f} cr against a market value of ₹{mcap:,.0f} cr"
    if mcap and np_ and np_ > 0 and mcap / np_ < 1.5:
        return f"check the unit: profit of ₹{np_:,.0f} cr against a market value of ₹{mcap:,.0f} cr"
    return None


def _stored(symbols, kind: str) -> list[SheetFigure]:
    init_db()
    with Session() as s:
        return list(s.scalars(select(SheetFigure).where(SheetFigure.symbol.in_(list(symbols)), SheetFigure.kind == kind)))


def rows(symbols) -> dict[str, list[tuple]]:
    """{symbol: [(period_end, "FY", consolidated, item, value)]}, the shape of the exchange filings."""
    out = {}
    for f in _stored(symbols, "accounts"):
        d, end = f.data, f.period_end
        before = end.replace(year=end.year - 1, day=28 if end.month == 2 else end.day)
        out[f.symbol] = [(end, "FY", d["consolidated"], k, v) for k, v in d["items"].items()] \
            + [(before, "FY", d["consolidated"], k, v) for k, v in d["prev"].items()]
    return out


def holdings(symbols) -> dict[str, dict]:
    return {f.symbol: f.data for f in _stored(symbols, "holding")}


def uploaded() -> list[dict]:
    init_db()
    with Session() as s:
        out: dict[str, dict] = {}
        for f in s.scalars(select(SheetFigure).order_by(SheetFigure.symbol)):
            out.setdefault(f.symbol, {"symbol": f.symbol, "at": f.added_at})[f.kind] = {"period": f.period_end, "url": f.source_url}
    return list(out.values())


def remove(symbol: str) -> int:
    init_db()
    with Session() as s:
        n = s.execute(delete(SheetFigure).where(SheetFigure.symbol == symbol)).rowcount
        s.commit()
    return n
