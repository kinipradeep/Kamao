"""Fundamentals from exchange XBRL filings (public disclosures under SEBI LODR).

Companies file quarterly/annual results as XBRL with the exchanges (Ind-AS taxonomy).
Point this at XBRL files — downloaded by the filings agent, from a vendor feed, or saved to
data/inbox/xbrl/*.xml — and it writes the key line items (INR crore) to `financials`.

Screener exports (private research) are NOT loaded here: they're Screener's data and
can't be republished on the public site.
"""
from __future__ import annotations
import datetime as dt
from defusedxml import ElementTree as ET   # untrusted XML: no entity expansion / XXE
from collections import defaultdict
from sqlalchemy import select
from .. import settings
from ..db import AgentRun, Company, Financial, Session

TAGS = {  # Ind-AS XBRL local names -> our line items
    "RevenueFromOperations": "sales", "OtherIncome": "other_income", "Income": "total_income",
    "FinanceCosts": "interest", "DepreciationDepletionAndAmortisationExpense": "depreciation",
    "EmployeeBenefitExpense": "employee_cost", "CostOfMaterialsConsumed": "raw_material",
    "Expenses": "total_expenses", "ProfitBeforeTax": "pbt", "TaxExpense": "tax",
    "ProfitLossForPeriod": "net_profit",
    "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations": "eps_basic",
    "PaidUpValueOfEquityShareCapital": "equity_capital",
}
PER_SHARE = {"eps_basic"}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_xbrl(xml: str | bytes) -> dict:
    root = ET.fromstring(xml)
    ctx = {}
    for c in root.iter():
        if _local(c.tag) != "context":
            continue
        has_dim = any(_local(e.tag) in ("explicitMember", "typedMember") for e in c.iter())
        start = end = None
        for e in c.iter():
            if _local(e.tag) == "startDate":
                start = e.text
            elif _local(e.tag) in ("endDate", "instant"):
                end = e.text
        ctx[c.get("id")] = (start, end, has_dim)
    meta = {"symbol": None, "consolidated": True, "scrip": None}
    vals = defaultdict(dict)
    for el in root.iter():
        name = _local(el.tag)
        if name == "Symbol" and el.text:
            meta["symbol"] = el.text.strip()
        elif name == "ScripCode" and el.text:
            meta["scrip"] = el.text.strip()
        elif name == "NatureOfReportStandaloneConsolidated" and el.text:
            meta["consolidated"] = el.text.strip().lower().startswith("consolidated")
        if name in TAGS and el.text and el.get("contextRef") in ctx:
            start, end, dim = ctx[el.get("contextRef")]
            if dim or not end:
                continue
            try:
                v = float(el.text)
            except ValueError:
                continue
            item = TAGS[name]
            vals[(start, end)][item] = v if item in PER_SHARE else v / 1e7   # rupees -> crore
    if not vals:
        return {**meta, "periods": []}
    periods = []
    for (start, end), items in vals.items():
        days = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days if start else 0
        periods.append({"period_end": dt.date.fromisoformat(end), "period_type": "FY" if days > 300 else "Q",
                        "items": items})
    return {**meta, "periods": periods}


def store(parsed: dict, isin: str, source_url: str) -> int:
    n = 0
    with Session() as s:
        for p in parsed["periods"]:
            for item, v in p["items"].items():
                key = dict(isin=isin, period_end=p["period_end"], period_type=p["period_type"],
                           consolidated=parsed["consolidated"], line_item=item)
                row = s.scalar(select(Financial).filter_by(**key)) or Financial(**key)
                row.value, row.source_url = v, source_url
                s.add(row)
                n += 1
        s.commit()
    return n


def run_inbox() -> int:
    n = 0
    folder = settings.INBOX / "xbrl"
    folder.mkdir(exist_ok=True)
    with Session() as s:
        sym = dict(s.execute(select(Company.nse_symbol, Company.isin)).all())
        bse = dict(s.execute(select(Company.bse_code, Company.isin)).all())
    for p in folder.glob("*.xml"):
        parsed = parse_xbrl(p.read_bytes())
        isin = sym.get(parsed["symbol"]) or bse.get(parsed["scrip"])
        if isin:
            n += store(parsed, isin, f"file://xbrl/{p.name}")
    with Session() as s:
        s.add(AgentRun(agent="fundamentals", rows=n))
        s.commit()
    return n
