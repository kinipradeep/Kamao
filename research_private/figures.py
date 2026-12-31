"""The fundamentals workbook: its columns, how to write and read it, and the checks every row must pass.

Used by Kamao (sheet.py) and, as an identical copy, by the Claude plugin (plugin/kamao-fundamentals), so a row that passes
while it is being filled passes in Kamao too. Needs only openpyxl. Run it on a file to see what would be accepted:
    python figures.py kamao-fundamentals.xlsx
Rules: figures are in Rs crore, as printed. Blank means "not found" and is never read as zero; type 0 when the document
shows nil. A block (profit, balance sheet, cash flow, shareholding) whose figures don't add up is refused, not repaired.
"""
from __future__ import annotations
import calendar
import datetime as dt
import math
import re
import sys
import zipfile
from urllib.parse import urlparse

SHEET = "Fundamentals"
MAX_ROWS, MAX_UNZIPPED = 4000, 60_000_000
# (heading, key, width). The first block is Kamao's; the rest is to fill in.
COLUMNS = [
    ("Symbol", "symbol", 14), ("Company", "company", 30), ("ISIN", "isin", 15), ("Why it matters", "priority", 16),
    ("Type", "type", 11), ("Missing now", "missing", 38),
    ("Basis", "basis", 14), ("Year end", "year_end", 12), ("Sales", "sales", 12), ("Profit before tax", "pbt", 12),
    ("Interest", "interest", 11), ("Tax", "tax", 11), ("Net profit", "net_profit", 12), ("Total equity", "total_equity", 12),
    ("Total liabilities", "total_liabilities", 13), ("Total assets", "total_assets", 12),
    ("Borrowings, non-current", "borrowings_noncurrent", 14), ("Borrowings, current", "borrowings_current", 14),
    ("Cash from operations", "cfo", 13), ("Cash from investing", "cfi", 13), ("Cash from financing", "cff", 13),
    ("Net change in cash", "net_cash_change", 13), ("Net profit, year before", "prev_net_profit", 13),
    ("Total equity, year before", "prev_total_equity", 13), ("Accounts link", "accounts_url", 34), ("Accounts pages", "accounts_pages", 14),
    ("Shareholding quarter end", "quarter_end", 14), ("Promoter %", "promoter", 11), ("Public %", "public", 11),
    ("Promoter shares pledged %", "pledged", 14), ("Shareholding link", "holding_url", 34), ("Note", "note", 26)]
KAMAO = 6                                                  # columns filled in by the export
TEXT = {"symbol", "company", "isin", "priority", "type", "missing", "basis", "accounts_url", "accounts_pages", "holding_url", "note"}
DATES = {"year_end", "quarter_end"}
PL, CF = ("sales", "pbt", "interest", "tax", "net_profit"), ("cfo", "cfi", "cff", "net_cash_change")
BS = ("total_equity", "total_liabilities", "total_assets")
DEBT = ("borrowings_noncurrent", "borrowings_current")
HOLDING = ("promoter", "public", "pledged")
MAX_AGE = {"accounts": 550, "holding": 200}
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,31}$")
HELP = [
    "One row per stock. Fill in the white columns; leave the grey ones alone.",
    "All money is in Rs crore. If the document is in lakh, divide by 100; in million, divide by 10.",
    "Blank means 'not found'. Type 0 only when the document shows nil or no such line. Kamao never treats a blank as zero.",
    "Basis: Consolidated when the company publishes group accounts, otherwise Standalone. Use one basis for the whole row.",
    "Year end: the last full financial year, usually 31 March. Use audited annual results or the annual report.",
    "Net profit is profit for the year after tax, before splitting out minority interests, so profit before tax - tax = net profit. "
    "If there is a share of associates or a discontinued business, include it in profit before tax and say so in the note.",
    "Total liabilities leaves out equity: total equity + total liabilities = total assets.",
    "Borrowings leave out lease liabilities. Lenders (Type = Lender) don't need borrowings, interest or cash flow.",
    "Cash from operations + investing + financing = net change in cash. All four are needed for the cash flow to count.",
    "Promoter shares pledged %: share of the PROMOTERS' holding that is pledged or otherwise encumbered, not of the whole company.",
    "Give the https link of the document each block came from. Company sites, NSE and BSE are best.",
    "Then upload the file in Kamao: Research > Data coverage. Each row is checked, and refused rows come back with the reason.",
    "Quicker for many stocks: if you have a Screener account, export a screen with the needed columns as CSV and upload that instead."]


def _near(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= max(tol * max(abs(a), abs(b)), 0.11)


def _num(v):
    """A finite number, None when blank; ValueError for anything else."""
    if v is None or (isinstance(v, str) and v.strip() in ("", "-", "—")):
        return None
    if isinstance(v, bool):
        raise ValueError
    if isinstance(v, str):
        v = v.strip().replace(",", "").replace("₹", "").rstrip("%")
        v = "-" + v[1:-1] if v.startswith("(") and v.endswith(")") else v
    x = float(v)
    if not math.isfinite(x) or abs(x) > 1e8:
        raise ValueError
    return x


def _date(v) -> dt.date | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    for f in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y"):
        try:
            return dt.datetime.strptime(str(v).strip(), f).date()
        except ValueError:
            continue
    raise ValueError


def _month_end(d: dt.date) -> bool:
    return d.day == calendar.monthrange(d.year, d.month)[1]


def _link(v) -> str | None:
    u = str(v or "").strip()
    try:
        p = urlparse(u)
    except ValueError:
        return None
    return u if p.scheme == "https" and p.hostname and "." in p.hostname and not p.username and len(u) <= 1000 else None


def check(raw: dict, today: dt.date) -> dict:
    """{"symbol", "accounts": {...} | None, "holding": {...} | None, "problems": [...]} for one row."""
    sym = str(raw.get("symbol") or "").strip().upper()
    out: dict = {"symbol": sym, "accounts": None, "holding": None, "problems": []}
    bad = out["problems"].append
    v: dict = {}
    for head, key, _ in COLUMNS:
        if key in TEXT:
            continue
        try:
            v[key] = _date(raw.get(key)) if key in DATES else _num(raw.get(key))
        except (ValueError, TypeError):
            bad(f"{head}: can't read '{str(raw.get(key))[:30]}'")
            v[key] = None
    if not SYMBOL.match(sym):
        bad("not an NSE symbol")
        return out
    lender = str(raw.get("type") or "").strip().lower() == "lender"
    _accounts(raw, v, lender, today, out, bad)
    _holding(raw, v, today, out, bad)
    if out["accounts"] and all(v[k] is None for k in HOLDING):
        bad("Shareholding is still blank: the stock stays 'no data' until the pledge is known")
    return out


def _accounts(raw, v, lender, today, out, bad) -> None:
    if all(v[k] is None for k in (*PL, *BS, *DEBT, *CF, "prev_net_profit", "prev_total_equity")):
        return
    end, basis, url = v["year_end"], str(raw.get("basis") or "").strip().lower(), _link(raw.get("accounts_url"))
    if end is None or not _month_end(end) or not 0 <= (today - end).days <= MAX_AGE["accounts"]:
        return bad("Year end must be a month end in the last 18 months")
    if basis not in ("consolidated", "standalone"):
        return bad("Basis must be Consolidated or Standalone")
    if not url:
        return bad("Accounts link must be an https address")
    items = {}
    if None in (v["pbt"], v["tax"], v["net_profit"]):
        bad("profit needs profit before tax, tax and net profit")
    elif not _near(v["pbt"] - v["tax"], v["net_profit"], 0.02):
        bad(f"profit doesn't add up: {v['pbt']:,.2f} - {v['tax']:,.2f} isn't {v['net_profit']:,.2f}")
    else:
        items.update({k: v[k] for k in PL if v[k] is not None})
        if v["interest"] is None and not lender:           # ROCE adds interest back: unknown isn't nil
            bad("Interest is blank: type 0 if there is none, or ROCE can't be worked out")
    if None in (v["total_equity"], v["total_liabilities"], v["total_assets"]):
        bad("the balance sheet needs total equity, total liabilities and total assets")
    elif v["total_assets"] <= 0 or not _near(v["total_equity"] + v["total_liabilities"], v["total_assets"], 0.005):
        bad(f"balance sheet doesn't add up: {v['total_equity']:,.2f} + {v['total_liabilities']:,.2f} isn't {v['total_assets']:,.2f}")
    else:
        items.update({k: v[k] for k in BS})
        debt = [v[k] for k in DEBT]
        if None in debt:
            items["borrowings_unknown"] = 1.0
            if not lender:
                bad("Borrowings are blank: type 0 where there are none, or debt can't be worked out")
        elif min(debt) < 0 or sum(debt) > v["total_liabilities"] * 1.005:
            items["borrowings_unknown"] = 1.0
            bad("borrowings are more than total liabilities")
        else:
            items.update({k: v[k] for k in DEBT})
    if None in [v[k] for k in CF]:
        if not lender:
            bad("the cash flow needs operations, investing, financing and net change")
    elif not _near(v["cfo"] + v["cfi"] + v["cff"], v["net_cash_change"], 0.03):
        bad("cash flow doesn't add up: operations + investing + financing isn't the net change")
    else:
        items["cfo"] = v["cfo"]
    if "interest" not in items and not lender:             # no interest figure: keep profit, but not one ROCE would be built on
        items.pop("pbt", None)
    if not {"net_profit", "total_equity"} & set(items):
        return
    prev = {k: v["prev_" + k] for k in ("net_profit", "total_equity") if v["prev_" + k] is not None}
    if "net_profit" not in prev:
        bad("Net profit for the year before is missing: two years are needed")
    out["accounts"] = {"end": end.isoformat(), "consolidated": basis == "consolidated", "items": items, "prev": prev,
                       "url": url, "pages": str(raw.get("accounts_pages") or "")[:60]}


def _holding(raw, v, today, out, bad) -> None:
    if all(v[k] is None for k in HOLDING):
        return
    q, url = v["quarter_end"], _link(raw.get("holding_url"))
    if q is None or not _month_end(q) or not 0 <= (today - q).days <= MAX_AGE["holding"]:
        return bad("Shareholding quarter end must be a month end in the last 200 days")
    if not url:
        return bad("Shareholding link must be an https address")
    pr, pu, pl = (v[k] for k in HOLDING)
    if pr is None or pu is None or min(pr, pu) < 0 or not 85 <= pr + pu <= 100.6:
        return bad("promoter % + public % should be about 100")
    if pl is None and pr == 0:
        pl = 0.0                                           # no promoters, nothing to pledge
    if pl is None:
        bad("Pledge is blank: type 0 only if the filing shows none")
    elif not 0 <= pl <= 100:
        return bad("Pledged % must be between 0 and 100")
    out["holding"] = {"quarter_end": q.isoformat(), "promoter": pr, "public": pu, "pledged": pl, "url": url}


def write(rows: list[dict], path_or_file) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    grey, blue = PatternFill("solid", fgColor="EDEDED"), PatternFill("solid", fgColor="1F3A5F")
    for i, (head, key, width) in enumerate(COLUMNS, 1):
        c = ws.cell(1, i, head)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), blue
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.row_dimensions[1].height = 45
    for r, row in enumerate(rows, 2):
        for i, (_, key, _w) in enumerate(COLUMNS, 1):
            v = row.get(key)
            c = ws.cell(r, i)
            if isinstance(v, str):
                c.value, c.data_type = v, "s"              # a name starting with "=" stays text, never a formula
            else:
                c.value = v
            if i <= KAMAO:
                c.fill = grey
            if key in DATES:
                c.number_format = "yyyy-mm-dd"
            elif key not in TEXT:
                c.number_format = "#,##0.00"
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(len(rows) + 1, 2)}"
    dv = DataValidation(type="list", formula1='"Consolidated,Standalone"', allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"G2:G{max(len(rows) + 1, 2)}")
    info = wb.create_sheet("How to fill")
    info.column_dimensions["A"].width = 120
    for i, t in enumerate(HELP, 1):
        info.cell(i, 1, t).alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(path_or_file)


def read(path_or_file) -> list[dict]:
    """Rows of the workbook as {key: value}. ValueError with a plain reason when it isn't one."""
    from openpyxl import load_workbook
    try:
        with zipfile.ZipFile(path_or_file) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
                raise ValueError("the workbook is too large")
        if hasattr(path_or_file, "seek"):
            path_or_file.seek(0)
        wb = load_workbook(path_or_file, read_only=True, data_only=True)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError("that isn't an Excel workbook (.xlsx)") from e
    if SHEET not in wb.sheetnames:
        raise ValueError(f"no '{SHEET}' sheet: use the file exported from Data coverage")
    it = wb[SHEET].iter_rows(values_only=True, max_row=MAX_ROWS + 2, max_col=60)
    key = {h.lower(): k for h, k, _ in COLUMNS}
    heads = [key.get(str(h or "").strip().lower()) for h in next(it, ())]
    if absent := [h for h, k, _ in COLUMNS if k not in heads and k not in ("company", "isin", "priority", "missing", "note", "accounts_pages")]:
        raise ValueError("columns missing: " + ", ".join(absent[:8]))
    rows = [{k: v for k, v in zip(heads, r) if k} for r in it if any(x is not None for x in r)]
    if len(rows) > MAX_ROWS:
        raise ValueError(f"more than {MAX_ROWS} rows")
    return rows


def filled(raw: dict) -> bool:
    return any(raw.get(k) not in (None, "") for k in (*PL, *BS, *DEBT, *CF, *HOLDING, "prev_net_profit", "prev_total_equity"))


def main(path: str) -> int:
    rows = read(path)
    got = [check(r, dt.date.today()) for r in rows if filled(r)]
    for r in got:
        state = "ready" if not r["problems"] else "partly usable" if r["accounts"] or r["holding"] else "refused"
        print(f"{r['symbol']}: {state}" + "".join(f"\n   - {p}" for p in r["problems"]))
    print(f"\n{sum(not r['problems'] for r in got)} ready, {sum(bool(r['problems']) for r in got)} with problems, "
          f"{len(rows) - len(got)} still empty, {len(rows)} stocks in all")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
