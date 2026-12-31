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
  net_profit_ttm     profit of the last four quarters (or full year + this year's months - the same months last year)
  conflict           NSE's filing and the company's own document disagree by more than 2%: don't trust either yet
NSE's filings come first; periods they lack are filled from the company's own site (ir_reader.py, checked figures).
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
    newest = {c: max((r[0] for r in rows if r[2] == c and r[1] == "FY"), default=dt.date.min) for c in (True, False)}
    cons = any(r[2] for r in rows) and (newest[True] == dt.date.min or newest[True] >= newest[False])
    # (an old group report never hides a newer standalone one; no group report at all: wait for it, don't mix the two)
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
        no_debt_line = bool(cur.get("borrowings_unknown"))   # read from a PDF, but the borrowings weren't found
        debt = (cur.get("borrowings_noncurrent") or 0) + (cur.get("borrowings_current") or 0)
        np_ = cur.get("net_profit_owners", cur.get("net_profit"))
        out["roe"] = _div(np_, avg_eq) * 100 if _div(np_, avg_eq) is not None and avg_eq > 0 else None
        if cur.get("pbt") is not None and eq and not no_debt_line:
            out["roce"] = (cur["pbt"] + (cur.get("interest") or 0)) / (eq + debt) * 100 if eq + debt > 0 else None
        out["debt_to_equity"] = _div(debt, eq) if eq and eq > 0 and not no_debt_line else None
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
    out["net_profit_ttm"], ttm_end = ttm_profit(data)
    if ttm_end:
        out["ttm_end"] = ttm_end.isoformat()
    out["consolidated"] = cons
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in out.items() if v is not None}


def _profit(d: dict):
    return d.get("net_profit_owners", d.get("net_profit"))


def ttm_profit(data: dict) -> tuple[float | None, dt.date | None]:
    """(profit of the latest twelve months, their end). Only from periods that really join up."""
    got = {k: _profit(v) for k, v in data.items() if _profit(v) is not None}
    best: tuple[float | None, dt.date | None] = (None, None)
    qs = sorted((e for t, e in got if t == "Q"), reverse=True)
    if len(qs) >= 4 and all(80 <= (a - b).days <= 100 for a, b in zip(qs[:3], qs[1:4])):
        best = (sum(got[("Q", e)] for e in qs[:4]), qs[0])
    for fy in sorted((e for t, e in got if t == "FY"), reverse=True)[:1]:
        if best[1] is None or fy > best[1]:
            best = (got[("FY", fy)], fy)
        for typ, months in (("9M", 9), ("H", 6), ("Q", 3)):
            end = next((e for t, e in got if t == typ and abs((e - fy).days - months * 30.4) <= 6), None)
            prev = end and next((e for t, e in got if t == typ and abs((end - e).days - 365) <= 2), None)
            if end and prev and end > best[1]:
                best = (got[("FY", fy)] + got[(typ, end)] - got[(typ, prev)], end)
    return best


COMPARE = ("sales", "net_profit", "total_equity", "total_assets")


def reconcile(nse: list[tuple], own: list[tuple], names=("NSE", "the company's document")) -> tuple[list[tuple], str | None, int, int]:
    """(NSE rows plus the periods NSE lacks from the company's site, disagreement, figures compared, figures agreeing)."""
    have = {(e, t, c, i): v for e, t, c, i, v in nse if v is not None}
    periods = {(e, t, c) for e, t, c, *_ in nse}
    bad, n, ok = None, 0, 0
    for e, t, c, i, v in own:
        if i in COMPARE and v is not None and (x := have.get((e, t, c, i))) is not None:
            n += 1
            if abs(x - v) <= max(0.02 * max(abs(x), abs(v)), 1.0):
                ok += 1
            elif bad is None:
                bad = f"{i.replace('_', ' ')} for {t} {e:%b %Y}: {names[0]} says ₹{x:,.0f} cr, {names[1]} ₹{v:,.0f} cr"
    # a period NSE only partly covers (results without a cash flow, say) gets just the missing items
    extra = [r for r in own if (r[0], r[1], r[2], r[3]) not in have
             and not (r[3] == "borrowings_unknown" and (r[0], r[1], r[2]) in periods)]
    return nse + extra, bad, n, ok


def for_symbols(symbols, since_years: int = 3) -> dict[str, dict]:
    """{symbol: ratios} from the exchange filings, filled in from the companies' own sites."""
    from . import ir_reader, sheet
    symbols = list(symbols)
    by = _exchange_rows(symbols, since_years)
    own, typed = ir_reader.rows(symbols), sheet.rows(symbols)
    out = {}
    for sym in set(by) | set(own) | set(typed):
        nse = by.get(sym, [])
        merged, conflict, n, ok = reconcile(nse, own.get(sym, []))
        if sym in typed:                                 # an uploaded sheet only fills what the filings lack
            have, last = {r[:4] for r in merged}, max(r[0] for r in typed[sym])
            rows = [r for r in typed[sym] if r[0] == last or r[:4] not in have]     # last year's figures get restated: not a clash
            merged, clash, n2, ok2 = reconcile(merged, rows, ("the filing", "your spreadsheet"))
            conflict, n, ok = conflict or clash, n + n2, ok + ok2
        out[sym] = ratios(merged)
        if conflict:
            out[sym]["conflict"] = conflict
        out[sym]["sources"] = " + ".join(x for x, y in (("NSE", nse), ("company site", own.get(sym)),
                                                         ("spreadsheet", typed.get(sym))) if y)
        if n:
            out[sym]["compared"], out[sym]["agreed"] = n, ok
    return out


def _exchange_rows(symbols, since_years: int) -> dict[str, list]:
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
    return dict(by)
