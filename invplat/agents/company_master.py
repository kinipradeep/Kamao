"""Company master: every listed equity, keyed by ISIN.

NSE: the public equity list CSV. BSE: download the scrip list from bseindia.com
(Markets > Equity > List of Scrips > Download) and save it to data/inbox/bse_scrips.csv
— it's merged by ISIN to fill in BSE codes and industry.
"""
from __future__ import annotations
import io
import pandas as pd
from sqlalchemy import select
from .. import fetch, settings
from ..db import AgentRun, Company, Session

NSE_LIST = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"


def _col(df, *names):
    cols = {c.strip().lower(): c for c in df.columns}
    for n in names:
        for k, c in cols.items():
            if n in k:
                return c
    return None


def load_nse(csv_text: str | None = None) -> pd.DataFrame:
    if csv_text is None:
        csv_text = fetch.get(NSE_LIST, warmup="https://www.nseindia.com").text
    df = pd.read_csv(io.StringIO(csv_text))
    df.columns = [c.strip() for c in df.columns]
    return pd.DataFrame({
        "isin": df[_col(df, "isin")].str.strip(),
        "name": df[_col(df, "name of company")].str.strip(),
        "nse_symbol": df[_col(df, "symbol")].str.strip(),
        "series": df[_col(df, "series")].str.strip(),
        "listing_date": pd.to_datetime(df[_col(df, "date of listing")], errors="coerce", dayfirst=True).dt.date,
        "face_value": pd.to_numeric(df[_col(df, "face value")], errors="coerce"),
    })


def load_bse() -> pd.DataFrame:
    p = settings.INBOX / "bse_scrips.csv"
    if not p.exists():
        return pd.DataFrame(columns=["isin", "bse_code", "name", "industry"])
    df = pd.read_csv(p)
    out = pd.DataFrame({
        "isin": df[_col(df, "isin")].astype(str).str.strip(),
        "bse_code": df[_col(df, "security code", "scrip code")].astype(str).str.strip(),
        "name": df[_col(df, "issuer name", "security name", "company name")].astype(str).str.strip(),
    })
    ind = _col(df, "industry", "sector")
    out["industry"] = df[ind].astype(str).str.strip() if ind else None
    status = _col(df, "status")
    if status:
        out = out[df[status].astype(str).str.lower().str.startswith("active")]
    return out[out["isin"].str.len() == 12]


def run(nse_csv_text: str | None = None) -> int:
    nse = load_nse(nse_csv_text)
    bse = load_bse()
    merged = nse.merge(bse[["isin", "bse_code", "industry"]], on="isin", how="outer")
    bse_only = bse.set_index("isin")["name"]
    n = 0
    with Session() as s:
        existing = {c.isin: c for c in s.scalars(select(Company))}
        for r in merged.itertuples(index=False):
            if not isinstance(r.isin, str) or len(r.isin) != 12:
                continue
            c = existing.get(r.isin) or Company(isin=r.isin)
            c.name = r.name if isinstance(r.name, str) else bse_only.get(r.isin, r.isin)
            c.nse_symbol = r.nse_symbol if isinstance(r.nse_symbol, str) else c.nse_symbol
            c.series = r.series if isinstance(r.series, str) else c.series
            c.listing_date = r.listing_date if pd.notna(r.listing_date) else c.listing_date
            c.face_value = float(r.face_value) if pd.notna(r.face_value) else c.face_value
            c.bse_code = r.bse_code if isinstance(r.bse_code, str) else c.bse_code
            c.industry = r.industry if isinstance(r.industry, str) else c.industry
            c.source_url = NSE_LIST
            s.add(c)
            n += 1
        s.add(AgentRun(agent="company_master", rows=n))
        s.commit()
    return n
