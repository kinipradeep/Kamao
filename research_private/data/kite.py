"""Zerodha Kite Connect: login, instruments, quotes, daily history.

Kite access tokens expire every day (~6 AM IST). Run `python -m stockagent.agent login`
once each morning: it prints the login URL, you paste back the request_token.
Historical data needs the Kite Connect historical-data add-on.
"""
from __future__ import annotations
import datetime as dt
import time
import pandas as pd
from .. import config


def _kite():
    from kiteconnect import KiteConnect
    if not config.KITE_API_KEY:
        raise RuntimeError("KITE_API_KEY missing in .env")
    k = KiteConnect(api_key=config.KITE_API_KEY)
    if config.KITE_ACCESS_TOKEN_FILE.exists():
        k.set_access_token(config.KITE_ACCESS_TOKEN_FILE.read_text().strip())
    return k


def login_interactive():
    from kiteconnect import KiteConnect
    k = KiteConnect(api_key=config.KITE_API_KEY)
    print("Open this URL, log in, then copy `request_token` from the redirect URL:\n")
    print(k.login_url())
    rt = input("\nrequest_token: ").strip()
    sess = k.generate_session(rt, api_secret=config.KITE_API_SECRET)
    config.KITE_ACCESS_TOKEN_FILE.write_text(sess["access_token"])
    print("Saved access token for today.")


def instruments(exchange: str = "NSE") -> pd.DataFrame:
    cache = config.DATA_DIR / f"instruments_{exchange}_{dt.date.today()}.csv"
    if cache.exists():
        return pd.read_csv(cache)
    df = pd.DataFrame(_kite().instruments(exchange))
    df = df[(df["instrument_type"] == "EQ") & (df["segment"] == exchange)]
    df.to_csv(cache, index=False)
    return df


def quotes(symbols: list[str], exchange: str = "NSE") -> pd.DataFrame:
    k, rows = _kite(), []
    keys = [f"{exchange}:{s}" for s in symbols]
    for i in range(0, len(keys), 500):                 # Kite limit: 500 per call
        for key, q in k.quote(keys[i:i + 500]).items():
            rows.append({"symbol": key.split(":")[1], "ltp": q["last_price"],
                         "volume": q.get("volume"), "close": q["ohlc"]["close"],
                         "chg_pct": (q["last_price"] / q["ohlc"]["close"] - 1) * 100
                         if q["ohlc"]["close"] else None})
    return pd.DataFrame(rows)


def history(symbol: str, days: int = 1500, exchange: str = "NSE") -> pd.DataFrame:
    """Daily OHLCV, cached to parquet/csv. Chunks requests (Kite caps ~2000 days/call)."""
    cache = config.DATA_DIR / f"hist_{exchange}_{symbol}.csv"
    if cache.exists() and dt.date.fromtimestamp(cache.stat().st_mtime) == dt.date.today():
        return pd.read_csv(cache, parse_dates=["date"])
    k = _kite()
    inst = instruments(exchange)
    tok = int(inst.loc[inst["tradingsymbol"] == symbol, "instrument_token"].iloc[0])
    end, frames = dt.date.today(), []
    start = end - dt.timedelta(days=days)
    while start < end:
        chunk_end = min(start + dt.timedelta(days=1900), end)
        frames.append(pd.DataFrame(k.historical_data(tok, start, chunk_end, "day")))
        start = chunk_end + dt.timedelta(days=1)
        time.sleep(0.35)                                # stay under 3 req/s
    df = pd.concat(frames, ignore_index=True)
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df.to_csv(cache, index=False)
    return df


def index_history(name: str = config.BENCHMARK, days: int = 1500) -> pd.DataFrame:
    k = _kite()
    inst = pd.DataFrame(k.instruments("NSE"))
    tok = int(inst.loc[(inst["tradingsymbol"] == name) & (inst["segment"] == "INDICES"),
                       "instrument_token"].iloc[0])
    end = dt.date.today()
    df = pd.DataFrame(k.historical_data(tok, end - dt.timedelta(days=min(days, 1900)), end, "day"))
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    return df
