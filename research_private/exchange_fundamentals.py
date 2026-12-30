"""Fundamental ratios from the companies' own exchange filings (results + annual-report XBRL stored by
invplat's fundamentals agent). Read-only; nothing here is shown on the members' site.

Per symbol (consolidated figures when the company files them, else standalone):
  roe                net profit / average equity, latest full year (%)
  roce               (profit before tax + interest) / (equity + borrowings) (%)
  debt_to_equity     borrowings / equity
  cfo_to_profit      operating cash flow / net profit (earnings quality; Piotroski's accrual test)
  current_ratio      current assets / current liabilities
  sales_growth_1y, profit_growth_1y      latest full year vs the year before (%)
  q_sales_yoy, q_profit_yoy              latest quarter vs the same quarter a year earlier (%), when both are filed
  net_profit_fy      latest full year (₹ crore); profit_years / loss_years: years filed / with a loss, of the last two
  results_date       period end of the latest quarter (for staleness)
These merge into the same scorecard as the browser-capture ratios (review.fundamental_from_capture).
"""
from __future__ import annotations
import datetime as dt
import logging
from collections import defaultdict
from sqlalchemy import select

log = logging.getLogger("exchange_fundamentals")


def _pct(a, b):
    return (a / b - 1) * 100 if a is not None and b not in (None, 0) and b > 0 else None


def _div(a, b):
    return a / b if a is not None and b not in (None, 0) else None


def ratios(rows: list[tuple]) -> dict:
    """rows: (period_end, period_type, consolidated, line_item, value) for one company."""
    cons = any(r[2] for r in rows)
    data: dict = defaultdict(dict)
    for end, ptype, c, item, v in rows:
        if c == cons:
            data[(ptype, end)][item] = v
    fy = sorted(e for t, e in data if t == "FY")
    out: dict = {}
    if fy:
        cur = data[("FY", fy[-1])]
        prev = data[("FY", fy[-2])] if len(fy) > 1 else {}
        eq = cur.get("total_equity")
        avg_eq = (eq + prev["total_equity"]) / 2 if eq and prev.get("total_equity") else eq
        debt = (cur.get("borrowings_noncurrent") or 0) + (cur.get("borrowings_current") or 0)
        np_ = cur.get("net_profit_owners", cur.get("net_profit"))
        out["roe"] = _div(np_, avg_eq) * 100 if _div(np_, avg_eq) is not None and avg_eq > 0 else None
        if cur.get("pbt") is not None and eq:
            out["roce"] = (cur["pbt"] + (cur.get("interest") or 0)) / (eq + debt) * 100 if eq + debt > 0 else None
        out["debt_to_equity"] = _div(debt, eq) if eq and eq > 0 else None
        out["cfo_to_profit"] = _div(cur.get("cfo"), np_) if np_ and np_ > 0 else None
        out["current_ratio"] = _div(cur.get("current_assets"), cur.get("current_liabilities"))
        out["sales_growth_1y"] = _pct(cur.get("sales"), prev.get("sales"))
        out["profit_growth_1y"] = _pct(cur.get("net_profit"), prev.get("net_profit"))
        out["net_profit_fy"] = np_                       # ₹ crore
        profits = [data[("FY", e)].get("net_profit") for e in fy[-2:]]
        out["profit_years"] = sum(p is not None for p in profits)
        out["loss_years"] = sum(p is not None and p <= 0 for p in profits)
        out["fy_end"] = fy[-1].isoformat()
    qs = sorted(e for t, e in data if t == "Q")
    if qs:
        last = qs[-1]
        year_ago = next((e for e in qs if abs((last - e).days - 365) <= 10), None)
        if year_ago:
            out["q_sales_yoy"] = _pct(data[("Q", last)].get("sales"), data[("Q", year_ago)].get("sales"))
            out["q_profit_yoy"] = _pct(data[("Q", last)].get("net_profit"), data[("Q", year_ago)].get("net_profit"))
        out["results_date"] = last.isoformat()
    out["consolidated"] = cons
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in out.items() if v is not None}


def for_symbols(symbols, since_years: int = 3) -> dict[str, dict]:
    """{symbol: ratios} for the symbols that have exchange filings stored."""
    try:
        from invplat.db import Company, Financial, Session as PubSession
        since = dt.date.today() - dt.timedelta(days=365 * since_years + 30)
        with PubSession() as s:
            got = s.execute(select(Company.nse_symbol, Financial.period_end, Financial.period_type, Financial.consolidated,
                                   Financial.line_item, Financial.value)
                            .join(Company, Company.isin == Financial.isin)
                            .where(Company.nse_symbol.in_(list(symbols)), Financial.period_end >= since)).all()
    except Exception as e:                              # public DB not reachable (local dev): no exchange data
        log.info("exchange fundamentals unavailable: %s", e)
        return {}
    by: dict[str, list] = defaultdict(list)
    for sym, end, ptype, cons, item, v in got:
        if v is not None:
            by[sym].append((end, ptype, cons, item, v))
    return {sym: ratios(rows) for sym, rows in by.items()}
