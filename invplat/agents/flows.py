"""Bulk/block deals into the database (NSE daily files + BSE CSVs from inbox).
Stored for research; shown publicly only when SHOW_FLOWS=1 (after a data licence)."""
from __future__ import annotations
import io
import pandas as pd
from sqlalchemy import select
from .. import fetch, settings
from ..db import AgentRun, Deal, Session

NSE = "https://nsearchives.nseindia.com/content/equities/{kind}.csv"


def normalise(df: pd.DataFrame, exchange: str, kind: str, src: str) -> list[dict]:
    df = df.rename(columns={c: c.strip().lower() for c in df.columns})
    pick = lambda *n: next(c for c in df.columns for x in n if x in c)
    num = lambda c: pd.to_numeric(df[c].astype(str).str.replace(",", ""), errors="coerce")
    out = pd.DataFrame({"date": pd.to_datetime(df[pick("date")], dayfirst=True, errors="coerce").dt.date,
                        "symbol": df[pick("symbol", "scrip code", "security code")].astype(str).str.strip(),
                        "client": df[pick("client")].astype(str).str.strip(),
                        "side": df[pick("buy/sell", "deal type", "buy / sell")].astype(str).str.upper().str[0],
                        "qty": num(pick("quantity", "qty")), "price": num(pick("price"))}).dropna()
    out["exchange"], out["kind"], out["source_url"] = exchange, kind, src
    return out.to_dict("records")


def run() -> int:
    rows = []
    for kind in ("bulk", "block"):
        url = NSE.format(kind=kind)
        try:
            rows += normalise(pd.read_csv(io.StringIO(fetch.get(url, warmup="https://www.nseindia.com").text)),
                              "NSE", kind, url)
        except Exception as e:
            print(f"[flows] NSE {kind}: {e}")
    for p in settings.INBOX.glob("bse_*_deals*.csv"):
        rows += normalise(pd.read_csv(p), "BSE", "block" if "block" in p.name else "bulk", f"file://{p.name}")
    n = 0
    with Session() as s:
        for r in rows:
            exists = s.scalar(select(Deal.id).where(*(getattr(Deal, k) == r[k] for k in
                                                      ("date", "exchange", "kind", "symbol", "client", "side", "qty"))))
            if not exists:
                s.add(Deal(**r))
                n += 1
        s.add(AgentRun(agent="flows", rows=n))
        s.commit()
    return n
