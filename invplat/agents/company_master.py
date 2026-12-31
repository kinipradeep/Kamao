"""Company master: every listed equity, keyed by ISIN.

NSE: the public equity list CSV. BSE: download the scrip list from bseindia.com
(Markets > Equity > List of Scrips > Download) and save it to data/inbox/bse_scrips.csv
— it's merged by ISIN to fill in BSE codes and industry.
Industry otherwise comes from NSE's NIFTY Total Market list (about 1,000 companies).

Every other agent matches filings to companies through this list, so an empty one silently stops them all: ensure() fills it
as soon as the worker starts and keeps retrying, a failed run is recorded, and files that found no company are retried.
"""
from __future__ import annotations
import io
import logging
import pandas as pd
from sqlalchemy import func, select
from .. import fetch, settings
from ..db import AgentRun, Company, FeedDoc, Session

log = logging.getLogger("company_master")
NSE_LIST = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
INDUSTRY_LIST = "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv"
ENOUGH = 1000                          # NSE lists over 2,000 companies: far fewer means the list isn't really there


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


def load_industries(csv_text: str | None = None) -> dict[str, str]:
    """{isin: industry}; empty when the list can't be fetched (the company list still loads)."""
    try:
        df = pd.read_csv(io.StringIO(csv_text if csv_text is not None else fetch.get(INDUSTRY_LIST).text))
        rows = zip(df[_col(df, "isin")], df[_col(df, "industry")])
        return {str(i).strip(): str(v).strip() for i, v in rows if isinstance(i, str) and isinstance(v, str)}
    except Exception as e:
        log.warning("industry list unavailable: %s", e)
        return {}


def count() -> int:
    with Session() as s:
        return s.scalar(select(func.count()).select_from(Company).where(Company.nse_symbol.is_not(None))) or 0


def ensure() -> int:
    """Load the list now if it's missing; does nothing once it's there."""
    return 0 if count() >= ENOUGH else run()


def run(nse_csv_text: str | None = None, industry_csv_text: str | None = None) -> int:
    try:
        nse = load_nse(nse_csv_text)
        if nse_csv_text is None and len(nse) < ENOUGH:
            raise ValueError(f"NSE's list held only {len(nse)} companies")
        industries = load_industries(industry_csv_text) if nse_csv_text is None or industry_csv_text is not None else {}
        return _store(nse, industries)
    except Exception as e:
        with Session() as s:
            s.add(AgentRun(agent="company_master", ok=False, message=f"{type(e).__name__}: {e}"[:300]))
            s.commit()
        raise


def load_files(texts: list[str]) -> int:
    """The two lists, downloaded from NSE in the owner's own browser: some servers can't reach NSE at all.
    The company list is needed the first time; the industry list on its own only updates industries."""
    nse = ind = None
    for t in texts:
        head = t.lstrip("\ufeff")[:300].splitlines()[0].upper() if t.strip() else ""
        if "NAME OF COMPANY" in head and "ISIN" in head:
            nse = t.lstrip("\ufeff")
        elif "INDUSTRY" in head and "ISIN" in head:
            ind = t.lstrip("\ufeff")
        else:
            raise ValueError("one of the files isn't NSE's EQUITY_L.csv or its Total Market list")
    if nse is None:
        if count() < ENOUGH:
            raise ValueError("EQUITY_L.csv is needed first")
        got = load_industries(ind)
        with Session() as s:
            rows = [c for c in s.scalars(select(Company)) if c.isin in got]
            for c in rows:
                c.industry = got[c.isin]
            s.add(AgentRun(agent="company_master", rows=len(rows), message="industries, from an uploaded file"))
            s.commit()
        return len(rows)
    if len(load_nse(nse)) < ENOUGH:
        raise ValueError(f"EQUITY_L.csv holds only {len(load_nse(nse))} companies: download it again")
    return run(nse, ind)


def _store(nse: pd.DataFrame, industries: dict[str, str]) -> int:
    bse = load_bse()
    merged = nse.merge(bse[["isin", "bse_code", "industry"]], on="isin", how="outer")
    bse_only = bse.set_index("isin")["name"]
    n = 0
    with Session() as s:
        existing = {c.isin: c for c in s.scalars(select(Company))}
        before = sum(c.nse_symbol is not None for c in existing.values())
        now_at = {r.nse_symbol: r.isin for r in nse.itertuples(index=False) if isinstance(r.nse_symbol, str)}
        for c in existing.values():             # a split or rename moves a symbol to a new ISIN: free it first
            if c.nse_symbol and now_at.get(c.nse_symbol, c.isin) != c.isin:
                c.nse_symbol = None
        s.flush()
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
            c.industry = r.industry if isinstance(r.industry, str) else industries.get(r.isin) or c.industry
            c.source_url = NSE_LIST
            s.add(c)
            n += 1
        if before < ENOUGH:                    # filings read while the list was missing matched nobody: read them again
            for d in s.scalars(select(FeedDoc).where(FeedDoc.status == "unmatched")):
                d.tries = 0
        s.add(AgentRun(agent="company_master", rows=n))
        s.commit()
    return n
