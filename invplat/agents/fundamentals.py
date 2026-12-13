"""Fundamentals from exchange XBRL filings (public disclosures under SEBI LODR).

Two kinds of filing, both found through NSE's official RSS feeds (no page scraping):
  * Integrated Filing - Financials (quarterly results from the March 2025 quarter on; SEBI "in-capmkt"
    taxonomy): P&L for the quarter and the year to date, the balance sheet at the period end and the
    half-year / full-year cash flow. Carries ISIN, NSE symbol and BSE scrip code.
    feed https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml
  * Annual Report XBRL (the audited annual accounts; MCA Ind-AS taxonomy): P&L, balance sheet and cash
    flow for the year and the year before. Names the company by CIN only, so the NSE symbol is taken from
    the file name (AR_XBRL_<SYMBOL>_<timestamp>.xml).
    feed https://nsearchives.nseindia.in//content/RSS/Annual_Reports_XBRL.xml
Files can also be dropped in data/inbox/xbrl/*.xml (old-style results XBRL works too).

Values are stored in INR crore (per-share items as they are) in `financials`, one row per company,
period end, period type, standalone/consolidated and line item, each with the filing's URL as its source.
Period types: Q (3 months), H (6), 9M (9), FY (12); balance-sheet figures take the type of the longest
period ending on the same date in that filing (FY in an annual report, H in a half-year filing).

Screener exports (private research) are NOT loaded here: they're Screener's data and
can't be republished on the public site.
"""
from __future__ import annotations
import datetime as dt
import logging
import re
from collections import defaultdict
from urllib.parse import urlparse
from defusedxml import ElementTree as ET   # untrusted XML: no entity expansion / XXE
from sqlalchemy import select
from .. import fetch, settings
from ..db import AgentRun, Company, Financial, Session

log = logging.getLogger("fundamentals")
FEEDS = {"results": "https://nsearchives.nseindia.com/content/RSS/Integrated_Filing_Financials.xml",
         "annual": "https://nsearchives.nseindia.in//content/RSS/Annual_Reports_XBRL.xml"}
MAX_DOCS = 60                       # per run; the feeds are polled twice a day, so this keeps up politely
MAX_BYTES = 15 * 1024 * 1024

# XBRL local name -> our line item. First match wins when several names map to one item.
TAGS = {
    # profit and loss
    "RevenueFromOperations": "sales", "OtherIncome": "other_income", "Income": "total_income",
    "CostOfMaterialsConsumed": "raw_material", "EmployeeBenefitExpense": "employee_cost",
    "FinanceCosts": "interest", "DepreciationDepletionAndAmortisationExpense": "depreciation",
    "Expenses": "total_expenses", "ProfitBeforeExceptionalItemsAndTax": "pbt_before_exceptional",
    "ExceptionalItemsBeforeTax": "exceptional_items", "ProfitBeforeTax": "pbt", "TaxExpense": "tax",
    "ProfitLossForPeriod": "net_profit", "ProfitOrLossAttributableToOwnersOfParent": "net_profit_owners",
    "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations": "eps_basic",
    "BasicEarningsLossPerShareFromContinuingOperations": "eps_basic",
    "DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations": "eps_diluted",
    "DilutedEarningsLossPerShareFromContinuingOperations": "eps_diluted",
    "PaidUpValueOfEquityShareCapital": "equity_capital", "EquityShareCapital": "equity_capital",
    "FaceValueOfEquityShareCapital": "face_value",
    # balance sheet
    "Assets": "total_assets", "CurrentAssets": "current_assets", "NoncurrentAssets": "noncurrent_assets",
    "PropertyPlantAndEquipment": "ppe", "Goodwill": "goodwill", "Inventories": "inventories",
    "TradeReceivablesCurrent": "trade_receivables", "CashAndCashEquivalents": "cash",
    "CurrentInvestments": "current_investments", "Equity": "total_equity",
    "EquityAttributableToOwnersOfParent": "equity_owners", "NonControllingInterest": "minority_interest",
    "BorrowingsNoncurrent": "borrowings_noncurrent", "BorrowingsCurrent": "borrowings_current",
    "CurrentLiabilities": "current_liabilities", "Liabilities": "total_liabilities",
    "TradePayablesCurrent": "trade_payables",
    # cash flow
    "CashFlowsFromUsedInOperatingActivities": "cfo", "CashFlowsFromUsedInInvestingActivities": "cfi",
    "CashFlowsFromUsedInFinancingActivities": "cff",
    "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities": "capex",
    "DividendsPaidClassifiedAsFinancingActivities": "dividends_paid",
}
PER_SHARE = {"eps_basic", "eps_diluted", "face_value"}
FILE_SYMBOL = re.compile(r"AR_XBRL_([A-Z0-9&\-]+)_\d{8,}", re.I)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(el) -> str:
    return (el.text or "").strip()


def _date(s: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def _ptype(days: int) -> str:
    return "Q" if days <= 100 else "H" if days <= 200 else "9M" if days <= 300 else "FY"


def parse_xbrl(xml: str | bytes, filename: str = "") -> dict:
    """{symbol, scrip, isin, cin, name, consolidated, periods: [{period_end, period_type, items}]}."""
    if isinstance(xml, str):
        xml = xml.encode("utf-8")
    start = xml.find(b"<")                       # a file saved from a browser starts with a text banner
    root = ET.fromstring(xml[start:] if start > 0 else xml)
    ctx = {}
    for c in root.iter():
        if _local(c.tag) != "context":
            continue
        has_dim = any(_local(e.tag) in ("explicitMember", "typedMember") for e in c.iter())
        d = {_local(e.tag): _date(e.text) for e in c.iter() if _local(e.tag) in ("startDate", "endDate", "instant")}
        ctx[c.get("id")] = (d.get("startDate"), d.get("endDate") or d.get("instant"), has_dim)
    meta = {"symbol": None, "scrip": None, "isin": None, "cin": None, "name": None, "consolidated": True}
    first = {"Symbol": "symbol", "ScripCode": "scrip", "ISIN": "isin", "CorporateIdentityNumber": "cin",
             "NameOfTheCompany": "name", "NameOfCompany": "name"}
    vals: dict = defaultdict(dict)
    for el in root.iter():
        name, ref = _local(el.tag), el.get("contextRef")
        if not ref or ref not in ctx:
            continue
        start_d, end_d, dim = ctx[ref]
        if dim:
            continue                                  # breakdowns (segments, subsidiaries, share classes)
        if name in first and _text(el) and not meta[first[name]]:
            meta[first[name]] = _text(el)
        elif name == "NatureOfReportStandaloneConsolidated" and _text(el):
            meta["consolidated"] = _text(el).lower().startswith("consolidated")
        if name not in TAGS or not end_d:
            continue
        unit = (el.get("unitRef") or "").lower()
        if unit and unit not in ("inr", "inrpershare") and not unit.startswith("inr"):
            continue
        try:
            v = float(_text(el))
        except ValueError:
            continue
        item = TAGS[name]
        key = (start_d, end_d)
        if item in vals[key]:
            continue                                  # first (preferred) tag wins
        vals[key][item] = v if item in PER_SHARE else v / 1e7     # rupees -> crore
    if not meta["symbol"] and filename:
        m = FILE_SYMBOL.search(filename)
        if m:
            meta["symbol"] = m.group(1).upper()
    # balance-sheet figures (instants) take the type of the longest period ending that day
    longest = {}
    for (s, e) in vals:
        if s:
            longest[e] = max(longest.get(e, 0), (e - s).days)
    periods = {}
    for (s, e), items in vals.items():
        days = (e - s).days if s else longest.get(e)
        ptype = _ptype(days) if days else "FY"
        periods.setdefault((e, ptype), {}).update(items)
    out = [{"period_end": e, "period_type": t, "items": items} for (e, t), items in sorted(periods.items())]
    return {**meta, "periods": out}


def store(parsed: dict, isin: str, source_url: str) -> int:
    n = 0
    with Session() as s:
        for p in parsed["periods"]:
            for item, v in p["items"].items():
                key = dict(isin=isin, period_end=p["period_end"], period_type=p["period_type"],
                           consolidated=parsed["consolidated"], line_item=item)
                row = s.scalar(select(Financial).filter_by(**key)) or Financial(**key)
                row.value, row.source_url = v, source_url
                row.fetched_at = dt.datetime.now(dt.timezone.utc)
                s.add(row)
                n += 1
        s.commit()
    return n


def _resolve(parsed: dict, maps: dict) -> str | None:
    if parsed.get("isin") and parsed["isin"] in maps["isins"]:
        return parsed["isin"]
    return maps["sym"].get((parsed.get("symbol") or "").upper()) or maps["bse"].get(parsed.get("scrip") or "")


def _maps() -> dict:
    with Session() as s:
        return {"sym": {k.upper(): v for k, v in s.execute(select(Company.nse_symbol, Company.isin)).all() if k},
                "bse": dict(s.execute(select(Company.bse_code, Company.isin)).all()),
                "isins": set(s.scalars(select(Company.isin)))}


def ingest(xml: bytes, source_url: str, maps: dict | None = None) -> int:
    """Parse one filing and store it. Returns rows written (0 if the company isn't in our master)."""
    parsed = parse_xbrl(xml, filename=urlparse(source_url).path.rsplit("/", 1)[-1])
    isin = _resolve(parsed, maps or _maps())
    if not isin:
        log.info("no company for %s (symbol %s, scrip %s)", source_url, parsed.get("symbol"), parsed.get("scrip"))
        return 0
    return store(parsed, isin, source_url)


# ------------------------------------------------------------------ sources
def feed_items(xml: bytes) -> list[dict]:
    """[{title, link, description, published}] from an NSE RSS feed, oldest first (revisions apply last)."""
    root = ET.fromstring(xml[xml.find(b"<"):] if b"<" in xml else xml)
    items = []
    for it in root.iter():
        if _local(it.tag) != "item":
            continue
        d = {_local(c.tag): _text(c) for c in it}
        if d.get("link"):
            items.append({"title": d.get("title", ""), "link": d["link"], "description": d.get("description", ""),
                          "published": d.get("pubDate", "")})
    return list(reversed(items))


def _seen(urls: list[str]) -> set[str]:
    with Session() as s:
        return set(s.scalars(select(Financial.source_url).where(Financial.source_url.in_(urls)).distinct()))


def run_feeds(feeds: dict | None = None, max_docs: int = MAX_DOCS) -> int:
    """Read NSE's results / annual-report XBRL feeds and store every new filing for companies we track."""
    from .digest import attachment_allowed
    maps, n, docs, errors = _maps(), 0, 0, []
    for kind, url in (feeds or FEEDS).items():
        try:
            items = feed_items(fetch.get(url, max_bytes=5 * 1024 * 1024).content)
        except Exception as e:                       # one feed down shouldn't stop the other
            log.warning("%s feed unavailable: %s", kind, e)
            errors.append(f"{kind} feed: {type(e).__name__}: {e}"[:240])
            continue
        links = [i["link"] for i in items if attachment_allowed(i["link"]) and i["link"].lower().endswith(".xml")]
        done = _seen(links)
        for link in links:
            if link in done or docs >= max_docs:
                continue
            docs += 1
            try:
                n += ingest(fetch.get(link, max_bytes=MAX_BYTES).content, link, maps)
            except Exception as e:
                log.warning("skipped %s: %s", link, e)
                if len(errors) < 4:
                    errors.append(f"{link.rsplit('/', 1)[-1]}: {type(e).__name__}: {e}"[:240])
    with Session() as s:
        s.add(AgentRun(agent="fundamentals", rows=n, ok=not errors or n > 0, message="; ".join(errors) or None))
        s.commit()
    return n


def run_inbox() -> int:
    n = 0
    folder = settings.INBOX / "xbrl"
    folder.mkdir(exist_ok=True)
    maps = _maps()
    for p in folder.glob("*.xml"):
        try:
            n += ingest(p.read_bytes(), f"file://xbrl/{p.name}", maps)
        except ET.ParseError as e:
            log.warning("not valid XBRL: %s (%s)", p.name, e)
    with Session() as s:
        s.add(AgentRun(agent="fundamentals", rows=n))
        s.commit()
    return n


def run() -> int:
    return run_feeds() + run_inbox()
