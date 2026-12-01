"""Bulk & block deals — NSE (auto) and BSE (auto best-effort, else CSV in inbox/).

NSE publishes the current day's files at archives.nseindia.com; history comes from the
NSE JSON API, which needs a cookie warm-up on the home page first. BSE endpoints change
often, so if the auto-fetch fails, download the CSV from bseindia.com > Markets >
Equity > Bulk/Block Deals and drop it in inbox/ named bse_bulk_*.csv / bse_block_*.csv.
"""
from __future__ import annotations
import datetime as dt
import io
import pandas as pd
import requests
from .. import config

NSE_HOME = "https://www.nseindia.com"
NSE_ARCHIVE = "https://archives.nseindia.com/content/equities/{kind}.csv"     # bulk / block
NSE_API = NSE_HOME + "/api/historical/{kind}-deals?from={f}&to={t}"           # bulk / block

COLS = ["date", "exchange", "kind", "symbol", "client", "side", "qty", "price"]


def _nse_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(config.HTTP_HEADERS)
    s.get(NSE_HOME, timeout=15)          # sets nsit / nseappid cookies
    return s


def _norm(df: pd.DataFrame, exchange: str, kind: str) -> pd.DataFrame:
    m = {c: c.strip().lower() for c in df.columns}
    df = df.rename(columns=m)
    pick = lambda *names: next((c for c in df.columns for n in names if n in c), None)
    out = pd.DataFrame({
        "date": pd.to_datetime(df[pick("date")], dayfirst=True, errors="coerce"),
        "symbol": df[pick("symbol", "scrip code", "security code")].astype(str).str.strip(),
        "client": df[pick("client")].astype(str).str.strip(),
        "side": df[pick("buy/sell", "deal type", "buy / sell")].astype(str).str.upper().str[0],
        "qty": pd.to_numeric(df[pick("quantity", "qty")].astype(str).str.replace(",", ""), errors="coerce"),
        "price": pd.to_numeric(df[pick("price", "trade price")].astype(str).str.replace(",", ""), errors="coerce"),
    })
    out["exchange"], out["kind"] = exchange, kind
    out["value_cr"] = out["qty"] * out["price"] / 1e7
    return out[COLS + ["value_cr"]]


def nse_today(kind: str = "bulk") -> pd.DataFrame:
    r = _nse_session().get(NSE_ARCHIVE.format(kind=kind), timeout=20)
    r.raise_for_status()
    return _norm(pd.read_csv(io.StringIO(r.text)), "NSE", kind)


def nse_history(kind: str = "bulk", days: int = 30) -> pd.DataFrame:
    t = dt.date.today()
    f = t - dt.timedelta(days=days)
    s = _nse_session()
    r = s.get(NSE_API.format(kind=kind, f=f.strftime("%d-%m-%Y"), t=t.strftime("%d-%m-%Y")),
              headers={"Referer": NSE_HOME + "/report-detail/display-bulk-and-block-deals"}, timeout=20)
    r.raise_for_status()
    data = r.json().get("data", [])
    if not data:
        return pd.DataFrame(columns=COLS + ["value_cr"])
    df = pd.DataFrame(data).rename(columns={
        "BD_DT_DATE": "date", "BD_SYMBOL": "symbol", "BD_CLIENT_NAME": "client",
        "BD_BUY_SELL": "buy/sell", "BD_QTY_TRD": "quantity", "BD_TP_WATP": "price"})
    return _norm(df, "NSE", kind)


def bse_from_inbox() -> pd.DataFrame:
    frames = []
    for p in config.INBOX.glob("bse_*.csv"):
        kind = "block" if "block" in p.name.lower() else "bulk"
        frames.append(_norm(pd.read_csv(p), "BSE", kind))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLS + ["value_cr"])


def all_deals(days: int = 30) -> pd.DataFrame:
    frames, errors = [], []
    for kind in ("bulk", "block"):
        try:
            frames.append(nse_history(kind, days))
        except Exception as e:                    # fall back to today's archive file
            errors.append(f"NSE {kind} history: {e}")
            try:
                frames.append(nse_today(kind))
            except Exception as e2:
                errors.append(f"NSE {kind} today: {e2}")
    frames.append(bse_from_inbox())
    for e in errors:
        print("[deals] warning:", e)
    df = pd.concat([f for f in frames if not f.empty], ignore_index=True) if frames else pd.DataFrame()
    return df.drop_duplicates()


# Names worth flagging when they show up as buyers. Extend freely.
SMART_MONEY_HINTS = ["MUTUAL FUND", " MF", "INSURANCE", "LIC ", "GOLDMAN", "MORGAN STANLEY",
                     "SOCIETE GENERALE", "BNP", "NOMURA", "CITIGROUP", "GOVERNMENT OF SINGAPORE",
                     "ABU DHABI", "NORGES", "VANGUARD", "BLACKROCK", "FIDELITY", "PLUTUS",
                     "ASHISH KACHOLIA", "VIJAY KEDIA", "MUKUL AGRAWAL", "DOLLY KHANNA", "PORINJU"]


def summarise(df: pd.DataFrame) -> pd.DataFrame:
    """Net buy value per symbol + a flag for institutional / well-known buyers."""
    if df.empty:
        return df
    d = df.copy()
    d["signed_cr"] = d["value_cr"].where(d["side"] == "B", -d["value_cr"])
    d["smart_buy"] = (d["side"] == "B") & d["client"].str.upper().apply(
        lambda c: any(h in f" {c} " for h in SMART_MONEY_HINTS))
    g = d.groupby("symbol").agg(net_cr=("signed_cr", "sum"), deals=("signed_cr", "size"),
                                smart_buys=("smart_buy", "sum"), last=("date", "max"))
    return g.sort_values("net_cr", ascending=False).reset_index()
