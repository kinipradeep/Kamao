"""Is every stock's fundamental data here, how old is it, where did it come from, and what's missing?

"Complete" means the entry gate had every figure it needs (kindex.fundamental_gate gave pass or fail, not "no data").
A daily snapshot (kept 120 days) lets the page and the Home banner warn when coverage drops, a feed stops, filings are
overdue or two sources disagree.
"""
from __future__ import annotations
import datetime as dt
import json
import logging
import pandas as pd
from sqlalchemy import select
from .kite import settings
from .kite.store import CompanySite, IrDocument, Session, init_db

log = logging.getLogger("coverage")
FILE = settings.PRIVATE_DIR / "coverage.json"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
GRACE = 7                                    # days after SEBI's deadline before a filing counts as overdue


def focus(limit: int = 50) -> list[str]:
    """What matters most first: stocks you hold, then the index and its waiting list, then today's picks, then the
    most traded stocks."""
    from . import kindex, scanner
    from .kite.store import AutoPosition, IndexHolding, Recommendation
    from .kite.sync import holdings_frame
    init_db()
    out: list[str] = []
    try:
        h = holdings_frame()
        out += [] if h.empty else list(h.tradingsymbol)
    except Exception as e:
        log.info("holdings unavailable: %s", e)
    with Session() as s:
        out += list(s.scalars(select(IndexHolding.symbol).where(IndexHolding.qty > 0)))
        out += list(s.scalars(select(AutoPosition.symbol).where(AutoPosition.status == "open")))
        last = kindex.latest_rebalance()
        out += [m["symbol"] for m in (last.members if last else [])]
        out += [w["symbol"] for w in ((kindex.state().get("scores") or {}).get("waiting") or [])]
        day = s.scalar(select(Recommendation.run_on).where(Recommendation.horizon == "long").order_by(Recommendation.run_on.desc()).limit(1))
        if day:
            out += list(s.scalars(select(Recommendation.symbol).where(Recommendation.run_on == day,
                                                                      Recommendation.horizon.in_(("short", "long")))))
    out += scanner.saved_universe()
    return list(dict.fromkeys(out))[:limit]


def expected(today: dt.date) -> dict[str, dt.date]:
    """The newest quarter whose filing should be in by now: shareholding 21 days after the quarter, results 45 (60 for March)."""
    ends = []
    y, q = today.year, (today.month - 1) // 3 * 3
    for _ in range(4):
        if q == 0:
            y, q = y - 1, 12
        ends.append(pd.Timestamp(year=y, month=q, day=1) + pd.offsets.MonthEnd(0))
        q -= 3
    ends = [e.date() for e in ends]
    pick = lambda days: next(e for e in ends if (today - e).days > days(e) + GRACE)
    return {"shareholding": pick(lambda e: 21), "results": pick(lambda e: 60 if e.month == 3 else 45)}


def table(symbols: list[str], today: dt.date | None = None) -> list[dict]:
    from . import exchange_fundamentals, kindex
    today = today or dt.datetime.now(IST).date()
    init_db()
    fund = kindex.load_fundamentals(symbols, today)
    raw = exchange_fundamentals.for_symbols(symbols)
    facts = kindex.company_facts(symbols)
    sectors = facts.industry.map(kindex.sector_of)
    gate = kindex.fundamental_gate(symbols, fund, sectors, kindex.cfg())
    due = expected(today)
    with Session() as s:
        sites = {r.symbol: r for r in s.scalars(select(CompanySite).where(CompanySite.symbol.in_(symbols)))}
        docs: dict[str, dict] = {}
        for d in s.scalars(select(IrDocument).where(IrDocument.symbol.in_(symbols)).order_by(IrDocument.read_at)):
            docs.setdefault(d.symbol, {})[d.kind] = {"status": d.status, "url": d.url, "note": d.note,
                                                     "period": d.period_end.isoformat() if d.period_end else None}
    closes = _closes(symbols)
    out = []
    for sym in symbols:
        f, r, site = fund.get(sym) or {}, raw.get(sym) or {}, sites.get(sym)
        late = []
        if not f.get("pledge_date") or f["pledge_date"] < due["shareholding"].isoformat():
            late.append(f"shareholding for {due['shareholding']:%b %Y}")
        if not r.get("results_date") or r["results_date"] < due["results"].isoformat():
            late.append(f"results for {due['results']:%b %Y}")
        sh, px = facts.shares_cr.get(sym), closes.get(sym)
        profit = f.get("net_profit_ttm") if kindex._have(f.get("net_profit_ttm")) else f.get("net_profit_fy")
        pe = None
        if kindex._have(sh) and px and kindex._have(profit) and profit > 0:
            pe = round(sh * px / profit, 1)
        rnd = lambda k: round(f[k], 1) if kindex._have(f.get(k)) else None
        out.append({"symbol": sym, "status": gate[sym][0], "why": gate[sym][1], "complete": gate[sym][0] != "no data",
                    "roe": rnd("roe"), "roce": rnd("roce"), "de": rnd("debt_to_equity"), "pledge": rnd("pledged_pct"), "pe": pe,
                    "fy": f.get("fy_end"), "results": r.get("results_date"), "pledge_date": f.get("pledge_date"),
                    "sources": f.get("sources") or ("Screener" if f else None), "conflict": f.get("conflict"), "late": late,
                    "compared": r.get("compared", 0), "agreed": r.get("agreed", 0),
                    "site": site.website if site else None, "site_status": site.status if site else None,
                    "site_note": site.note if site else None, "docs": docs.get(sym, {})})
    return out


def _closes(symbols: list[str]) -> dict[str, float]:
    from .kite.sync import candles
    out = {}
    for sym in symbols:
        try:
            c = candles(sym, "day")
            out[sym] = float(c.close.iat[-1])
        except Exception:
            continue
    return out


def totals(rows: list[dict]) -> dict:
    n, read = len(rows), [r for r in rows if r["site_status"]]
    comp, ok = sum(r["compared"] for r in rows), sum(r["agreed"] for r in rows)
    return {"n": n, "complete": sum(r["complete"] for r in rows), "pass": sum(r["status"] == "pass" for r in rows),
            "pct": round(100 * sum(r["complete"] for r in rows) / n) if n else 0,
            "conflicts": sum(bool(r["conflict"]) for r in rows), "late": sum(bool(r["late"]) for r in rows),
            "sites_read": len(read), "sites_ok": sum(r["site_status"] == "ok" for r in read),
            "compared": comp, "agree_pct": round(100 * ok / comp) if comp else None}


def _plain(message: str | None) -> str | None:
    """A feed's own error, in words when it's the usual one."""
    if message and any(x in message for x in ("Read timed out", "isn't answering", "Connection aborted", "RemoteDisconnected")):
        return "NSE isn't answering this server, so no filings arrive from it. Use a Screener export or the spreadsheet on this page"
    return message or None


def feeds() -> list[dict]:
    """The NSE feeds: last check, and files that couldn't be read."""
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    try:
        from invplat.db import AgentRun, Company, FeedDoc, Session as Pub
        from sqlalchemy import func
        with Pub() as s:
            n = s.scalar(select(func.count()).select_from(Company).where(Company.nse_symbol.is_not(None))) or 0
            r = s.scalars(select(AgentRun).where(AgentRun.agent == "company_master").order_by(AgentRun.started_at.desc()).limit(1)).first()
            at = r and (r.started_at if r.started_at.tzinfo else r.started_at.replace(tzinfo=dt.timezone.utc))
            full = n >= 1000
            out.append({"feed": "Company list", "last": at.astimezone(IST).strftime("%d %b %H:%M") if at else None, "read": n, "failed": 0,
                        "ok": full, "blind": not full, "note": None if full else
                        (f"holds {n} companies, so no filing can be matched to a stock. " + ((_plain(r.message) if r else None) or "Loading it is retried every 30 minutes")
                         + ". If NSE isn't answering this server, load it by hand on the members' site: Admin > Load the company list by hand")})
            for agent, kinds, label in (("fundamentals", ("results", "annual"), "Results and annual reports"),
                                        ("shareholding", ("shareholding",), "Shareholding and pledges")):
                r = s.scalars(select(AgentRun).where(AgentRun.agent == agent).order_by(AgentRun.started_at.desc()).limit(1)).first()
                at = r and (r.started_at if r.started_at.tzinfo else r.started_at.replace(tzinfo=dt.timezone.utc))
                count = lambda st: s.scalar(select(func.count()).select_from(FeedDoc).where(FeedDoc.kind.in_(kinds), FeedDoc.status == st)) or 0
                out.append({"feed": label, "last": at.astimezone(IST).strftime("%d %b %H:%M") if at else None, "read": count("ok"),
                            "failed": count("failed"), "ok": bool(r and r.ok and now - at < dt.timedelta(hours=2)),
                            "note": _plain(r.message) if r else "has never run: is the worker container up?"})
    except Exception as e:
        log.warning("NSE filings can't be read: %s", e)
        note = ("Kamao isn't allowed to read its own filings database. Run sudo kamao-update on the server"
                if "permission denied" in str(e) else f"Kamao's filings database can't be reached ({type(e).__name__})")
        out.append({"feed": "NSE filings", "last": None, "read": 0, "failed": 0, "ok": False, "note": note, "blind": True})
    return out


def history() -> list[dict]:
    try:
        return json.loads(FILE.read_text())
    except (OSError, ValueError):
        return []


def warnings(tot: dict, feed: list[dict], hist: list[dict], today: dt.date) -> list[str]:
    out = [f"{f['feed']}: " + (f["note"] or f"no successful check in the last 2 hours (last {f['last']})") for f in feed if not f["ok"]]
    before = [h for h in hist if h["day"] < today.isoformat()]
    if before and before[-1]["pct"] - tot["pct"] >= 5:
        out.append(f"complete data fell from {before[-1]['pct']}% to {tot['pct']}% of stocks since {before[-1]['day']}")
    if tot["conflicts"]:
        out.append(f"{tot['conflicts']} stock(s) where NSE and the company's own document disagree: blocked until settled")
    if tot["n"] and tot["late"] > tot["n"] / 2 and not any(f.get("blind") for f in feed):     # else it's one fault, not 50
        out.append(f"{tot['late']} of {tot['n']} stocks lack their latest results or shareholding. NSE's feeds only carry new "
                   "filings, so older ones come from company sites or arrive with the next quarter")
    return out


def snapshot(today: dt.date | None = None, symbols: list[str] | None = None) -> dict:
    """Once a day: today's numbers and warnings, kept for the Home banner."""
    from .ir_reader import COMPANIES
    today = today or dt.datetime.now(IST).date()
    tot, hist = totals(table(symbols or focus(COMPANIES), today)), history()
    row = {"day": today.isoformat(), **tot, "warnings": warnings(tot, feeds(), hist, today)}
    FILE.write_text(json.dumps(([h for h in hist if h["day"] != row["day"]] + [row])[-120:]))
    return row
