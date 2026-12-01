"""Mutual fund data.

* NAVs: AMFI publishes every scheme's NAV daily in one text file (free, no login).
* "What are MFs buying": AMCs publish monthly portfolio disclosures (Excel) on their own
  sites by ~10th of the following month. There is no single free API, so drop two
  consecutive months of portfolio files (or a StockEdge / Screener 'MF holding' export) in
  inbox/ as mf_holdings_YYYYMM.csv with columns: fund, symbol (or isin), qty
  and this module computes adds / exits / increases.
"""
from __future__ import annotations
import io
import re
import pandas as pd
import requests
from .. import config

AMFI_NAV = "https://www.amfiindia.com/spages/NAVAll.txt"


def amfi_navs() -> pd.DataFrame:
    txt = requests.get(AMFI_NAV, headers=config.HTTP_HEADERS, timeout=30).text
    rows = [l for l in txt.splitlines() if l.count(";") >= 5 and l[:1].isdigit()]
    df = pd.read_csv(io.StringIO("\n".join(rows)), sep=";", header=None,
                     names=["code", "isin_growth", "isin_reinv", "scheme", "nav", "date"])
    df["nav"] = pd.to_numeric(df["nav"], errors="coerce")
    return df


def holdings_changes() -> pd.DataFrame:
    files = sorted(config.INBOX.glob("mf_holdings_*.csv"))
    if len(files) < 2:
        print("[mf] need two monthly files in inbox/ (mf_holdings_YYYYMM.csv)")
        return pd.DataFrame()
    prev, cur = (pd.read_csv(f) for f in files[-2:])
    key = "symbol" if "symbol" in cur.columns else "isin"
    a = prev.groupby([key, "fund"])["qty"].sum()
    b = cur.groupby([key, "fund"])["qty"].sum()
    m = pd.concat([a.rename("prev"), b.rename("cur")], axis=1).fillna(0)
    m["change"] = m["cur"] - m["prev"]
    m["action"] = m.apply(lambda r: "NEW" if r.prev == 0 and r.cur > 0 else
                          "EXIT" if r.cur == 0 and r.prev > 0 else
                          "ADD" if r.change > 0 else "TRIM" if r.change < 0 else "HOLD", axis=1)
    m = m.reset_index()
    agg = m.groupby(key).agg(funds_new=("action", lambda s: (s == "NEW").sum()),
                             funds_add=("action", lambda s: (s == "ADD").sum()),
                             funds_trim=("action", lambda s: (s == "TRIM").sum()),
                             funds_exit=("action", lambda s: (s == "EXIT").sum()),
                             net_qty=("change", "sum"))
    agg["mf_breadth"] = agg.funds_new + agg.funds_add - agg.funds_trim - agg.funds_exit
    return agg.sort_values("mf_breadth", ascending=False).reset_index()
