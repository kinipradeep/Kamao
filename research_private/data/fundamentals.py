"""Fundamentals loader.

Primary source: Screener.in "Export to Excel" files (premium users get the full
10-year 'Data Sheet'). Save them to inbox/ as <SYMBOL>.xlsx. The parser reads the
Data Sheet's P&L, Balance Sheet and Cash Flow blocks into one tidy frame per company.

Anything else (StockEdge, ET, annual reports) can be supplied as a CSV in the common
schema below: inbox/fundamentals_<SYMBOL>.csv with one row per fiscal year.

Common schema (crore, per fiscal year, oldest -> newest):
  year, sales, net_profit, operating_profit, interest, depreciation, pbt, tax,
  eps, dividend_payout, equity_capital, reserves, borrowings, other_liabilities,
  total_assets, net_block, cwip, investments, receivables, inventory, cash,
  other_assets, cfo, capex, shares_cr, price, market_cap
"""
from __future__ import annotations
import pandas as pd
from .. import config

# Screener Data Sheet row label  ->  schema column
SCREENER_MAP = {
    "sales": "sales", "net profit": "net_profit", "interest": "interest",
    "depreciation": "depreciation", "profit before tax": "pbt", "tax": "tax",
    "dividend amount": "dividend_amount", "equity share capital": "equity_capital",
    "reserves": "reserves", "borrowings": "borrowings", "other liabilities": "other_liabilities",
    "total": "total_assets", "net block": "net_block", "capital work in progress": "cwip",
    "investments": "investments", "other assets": "other_assets", "receivables": "receivables",
    "inventory": "inventory", "cash & bank": "cash",
    "no. of equity shares": "shares_raw", "cash from operating activity": "cfo",
    "cash from investing activity": "cfi", "market capitalization": "market_cap",
    "current price": "price", "raw material cost": "raw_material",
    "employee cost": "employee_cost", "other mfr. exp": "other_mfr", "power and fuel": "power",
    "selling and admin": "sga", "other expenses": "other_exp", "other income": "other_income",
    "change in inventory": "chg_inv",
}


def parse_screener_xlsx(path) -> pd.DataFrame:
    raw = pd.read_excel(path, sheet_name="Data Sheet", header=None)
    out, date_row = {}, None
    for _, row in raw.iterrows():
        label = str(row.iloc[0]).strip().lower()
        if label in ("report date", "date"):
            date_row = row.iloc[1:].tolist()
        key = SCREENER_MAP.get(label)
        if key and key not in out:            # first block wins (annual P&L before quarters)
            out[key] = pd.to_numeric(row.iloc[1:], errors="coerce").tolist()
    n = max(len(v) for v in out.values())
    df = pd.DataFrame({k: v + [None] * (n - len(v)) for k, v in out.items()})
    if date_row is not None:
        df["year"] = pd.to_datetime(pd.Series(date_row[:n]), errors="coerce").dt.year
    df = df.dropna(subset=["sales"]).reset_index(drop=True)
    if "shares_raw" in df:
        df["shares_cr"] = df["shares_raw"] / 1e7
    exp_cols = [c for c in ("raw_material", "power", "other_mfr", "employee_cost",
                            "sga", "other_exp") if c in df]
    if exp_cols:
        # Screener: expenses = sum(cost rows) - change in inventory
        chg = df["chg_inv"].fillna(0) if "chg_inv" in df else 0
        df["operating_profit"] = df["sales"] - df[exp_cols].fillna(0).sum(axis=1) + chg
    else:
        df["operating_profit"] = df["pbt"] + df.get("interest", 0) + df.get("depreciation", 0)
    if "cfi" in df:
        df["capex"] = -df["cfi"]            # proxy; replace with fixed-asset purchase if available
    df["eps"] = df["net_profit"] / df["shares_cr"]
    if "dividend_amount" in df:
        df["dividend_payout"] = df["dividend_amount"] / df["net_profit"]
    return df


def load(symbol: str) -> pd.DataFrame | None:
    x = config.INBOX / f"{symbol}.xlsx"
    c = config.INBOX / f"fundamentals_{symbol}.csv"
    if x.exists():
        return parse_screener_xlsx(x)
    if c.exists():
        return pd.read_csv(c).sort_values("year").reset_index(drop=True)
    return None


def available_symbols() -> list[str]:
    syms = {p.stem for p in config.INBOX.glob("*.xlsx")}
    syms |= {p.stem.replace("fundamentals_", "") for p in config.INBOX.glob("fundamentals_*.csv")}
    return sorted(syms)
