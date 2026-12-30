"""Market context: indices, VIX, sectors, commodities and the rupee, and how their moves spill over to each stock.

Series (all daily closes, private, from Kite)
  indices     NIFTY 50, NIFTY BANK, NIFTY FIN SERVICE, sector indices (IT, Pharma, Metal, Auto, FMCG, Energy,
              Realty, PSU Bank, Media) and INDIA VIX: ordinary NSE index candles
  futures     MCX gold, silver, crude oil, natural gas, copper and NSE currency USDINR: the near contract's
              continuous daily series (Kite stitches the expiries; not back-adjusted, so a roll can add a small
              jump). MCX trades until 23:30, so the day's close already holds the evening's news before our open.

Per stock, every feature on day t uses closes up to and including t only; a decision on day d reads the last row
before d (the lab reads the signal day's row, decided at that day's close). Nothing is looked up from the future.

  index      mkt_mom5, mkt_trend (NIFTY vs its 50-day average), bank_mom5, vix_chg5, vix_rel (vs its 1-year median)
  sector     the sector index the stock has moved with most over the last 250 days (highest correlation of daily
             returns), then sec_mom5, sec_trend and rs_sec20 (the stock's 20-day return minus its sector's)
  commodity  cmd_push5: the 5-day move each commodity / USDINR implies for this stock through its own 250-day beta,
             summed (betas with |correlation| < 0.15 count as zero)
  spillover  spill_gap1: what yesterday's sector and commodity moves implied for the stock (betas x returns) minus
             what it actually did. Positive = the stock lagged its drivers (it may catch up); negative = it ran ahead
  fund_news  fund (fundamentals score at pick time), sent (decayed news sentiment), news_n5 (items in 5 days)

The decision engine and the learned model receive these as inputs; learn_ml keeps a group only while it improves
the out-of-sample Brier score. They can change P(win) only, never limits, stops or switches.
"""
from __future__ import annotations

import datetime as dt
import logging
import math

import numpy as np
import pandas as pd

log = logging.getLogger("market")

INDICES = ["NIFTY 50", "NIFTY BANK", "NIFTY FIN SERVICE", "INDIA VIX"]
SECTORS = ["NIFTY IT", "NIFTY PHARMA", "NIFTY METAL", "NIFTY AUTO", "NIFTY FMCG", "NIFTY ENERGY", "NIFTY REALTY",
           "NIFTY PSU BANK", "NIFTY MEDIA", "NIFTY BANK", "NIFTY FIN SERVICE"]
FUTURES = {"GOLD": "MCX", "SILVER": "MCX", "CRUDEOIL": "MCX", "NATURALGAS": "MCX", "COPPER": "MCX", "USDINR": "CDS"}
DRIVERS = list(FUTURES)                                   # commodity / currency drivers
WINDOW, MIN_OBS, MIN_CORR = 250, 120, 0.15

GROUPS = {
    "index": ["mkt_mom5", "mkt_trend", "bank_mom5", "vix_chg5", "vix_rel"],
    "sector": ["sec_mom5", "sec_trend", "rs_sec20"],
    "commodity": ["cmd_push5"],
    "spillover": ["spill_gap1"],
    "fund_news": ["fund", "sent", "news_n5"],
}
FEATURES = [f for g in GROUPS.values() for f in g]
PRICE_GROUPS = ("index", "sector", "commodity", "spillover")      # rebuildable from history for the lab rows


# ------------------------------------------------------------------ sync
def _near_future(rows: list[dict], name: str, today: dt.date) -> dict | None:
    futs = [r for r in rows if r.get("name") == name and r.get("instrument_type") == "FUT"
            and r.get("expiry") and pd.Timestamp(r["expiry"]).date() >= today]
    return min(futs, key=lambda r: pd.Timestamp(r["expiry"])) if futs else None


def sync(kite, years: int = 3, today: dt.date | None = None) -> dict[str, int]:
    """Daily, after the close (and before the lab): index candles + continuous futures closes. Incremental."""
    from sqlalchemy import func, select
    from .kite.store import MarketSeries, Session, init_db
    from .kite.sync import sync_history
    init_db()
    today = today or dt.date.today()
    out: dict[str, int] = {}
    errors: dict[str, str] = {}
    for name in dict.fromkeys(INDICES + SECTORS):
        try:
            out[name] = sync_history(kite, name, "day", start=today - dt.timedelta(days=365 * years), today=today)
        except Exception as e:                                     # an index Kite doesn't list: skip, keep going
            log.info("index %s: %s", name, e)
            errors[name] = f"{type(e).__name__}: {e}"[:240]
            out[name] = -1
    dumps: dict[str, list] = {}
    for name, ex in FUTURES.items():
        try:
            if ex not in dumps:
                dumps[ex] = kite.instruments(ex)
            inst = _near_future(dumps[ex], name, today)
            if inst is None:
                raise KeyError("no live contract in the instrument list")
            with Session() as s:
                last = s.scalar(select(func.max(MarketSeries.day)).where(MarketSeries.name == name))
            frm, n = (last or today - dt.timedelta(days=365 * years)), 0
            while frm <= today:
                to = min(frm + dt.timedelta(days=1999), today)
                try:
                    rows = kite.historical_data(inst["instrument_token"], frm, to, "day", continuous=True)
                except Exception as e:             # no continuous series: the near contract's own candles
                    errors[name] = f"continuous series refused ({type(e).__name__}: {e}); used the near contract"[:240]
                    rows = kite.historical_data(inst["instrument_token"], max(frm, today - dt.timedelta(days=90)),
                                                to, "day")
                with Session() as s:
                    have = {d for (d,) in s.execute(select(MarketSeries.day).where(
                        MarketSeries.name == name, MarketSeries.day >= frm, MarketSeries.day <= to))}
                    for r in rows:
                        d = pd.Timestamp(r["date"]).date()
                        if d in have:
                            s.query(MarketSeries).filter_by(name=name, day=d).update({"close": float(r["close"])})
                        else:
                            s.add(MarketSeries(name=name, day=d, close=float(r["close"])))
                            n += 1
                    s.commit()
                frm = to + dt.timedelta(days=1)
            out[name] = n
        except Exception as e:                                     # MCX / CDS not in this Kite plan: context without it
            log.info("future %s: %s", name, e)
            errors[name] = f"{type(e).__name__}: {e}"[:240]
            out[name] = -1
    _save_errors(errors)
    return out


def _errors_file():
    from .kite import settings as ks
    return ks.PRIVATE_DIR / "market_sync.json"


def _save_errors(errors: dict) -> None:
    import json
    try:
        _errors_file().write_text(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(), "errors": errors}))
    except OSError:
        pass


def sync_errors() -> dict:
    import json
    try:
        return json.loads(_errors_file().read_text())
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ panel
_PANEL: dict = {}


def panel(refresh: bool = False) -> pd.DataFrame:
    """Daily closes, one column per series, indexed by date (cached for the day)."""
    key = dt.date.today()
    if not refresh and _PANEL.get("key") == key:
        return _PANEL["df"]
    from sqlalchemy import select
    from .kite.store import MarketSeries, Session, init_db
    from .kite.sync import candles
    init_db()
    cols = {}
    for name in dict.fromkeys(INDICES + SECTORS):
        try:
            c = candles(name)
            if len(c):
                cols[name] = pd.Series(c.close.to_numpy(float), index=pd.to_datetime(c.date).dt.normalize())
        except Exception:
            pass
    with Session() as s:
        rows = s.execute(select(MarketSeries.name, MarketSeries.day, MarketSeries.close)).all()
    if rows:
        f = pd.DataFrame(rows, columns=["name", "day", "close"])
        for name, g in f.groupby("name"):
            cols[name] = pd.Series(g.close.to_numpy(float), index=pd.to_datetime(g.day))
    df = pd.DataFrame(cols).sort_index()
    df = df[~df.index.duplicated(keep="last")]
    _PANEL.update(key=key, df=df)
    return df


def _ret(s: pd.Series, n: int) -> pd.Series:
    return s / s.shift(n) - 1


def _beta_corr(y: pd.Series, x: pd.Series) -> tuple[pd.Series, pd.Series]:
    cov = y.rolling(WINDOW, min_periods=MIN_OBS).cov(x)
    var = x.rolling(WINDOW, min_periods=MIN_OBS).var()
    corr = y.rolling(WINDOW, min_periods=MIN_OBS).corr(x)
    return cov / var.replace(0, np.nan), corr


def market_frame(pan: pd.DataFrame) -> pd.DataFrame:
    """Stock-independent features per date."""
    out = pd.DataFrame(index=pan.index)
    if "NIFTY 50" in pan:
        n = pan["NIFTY 50"]
        out["mkt_mom5"] = _ret(n, 5)
        out["mkt_trend"] = n / n.rolling(50, min_periods=40).mean() - 1
    if "NIFTY BANK" in pan:
        out["bank_mom5"] = _ret(pan["NIFTY BANK"], 5)
    if "INDIA VIX" in pan:
        v = pan["INDIA VIX"]
        out["vix_chg5"] = _ret(v, 5)
        out["vix_rel"] = v / v.rolling(WINDOW, min_periods=MIN_OBS).median() - 1
    return out


def stock_frame(close: pd.Series, pan: pd.DataFrame) -> pd.DataFrame:
    """Every market feature for one stock, per date, each row using data up to and including that date."""
    close = close[~close.index.duplicated(keep="last")].sort_index()
    p = pan.reindex(close.index).ffill(limit=3)                 # other calendars (MCX, holidays): carry 3 days
    r = np.log(close).diff()
    R = np.log(p).diff()
    out = market_frame(pan).reindex(close.index).ffill(limit=3)
    for c in GROUPS["index"]:
        if c not in out:
            out[c] = np.nan
    secs = [s for s in dict.fromkeys(SECTORS) if s in p and p[s].notna().sum() >= MIN_OBS]
    out["sec_mom5"] = out["sec_trend"] = out["rs_sec20"] = np.nan
    implied1 = pd.Series(0.0, index=close.index)
    have_driver = pd.Series(False, index=close.index)
    if secs:
        betas, corrs = {}, {}
        for s in secs:
            betas[s], corrs[s] = _beta_corr(r, R[s])
        cmat = pd.DataFrame(corrs)
        best = cmat.fillna(-9).to_numpy().argmax(axis=1)
        valid = cmat.notna().any(axis=1).to_numpy()
        pick = lambda frame: pd.Series(np.where(valid, frame.to_numpy()[np.arange(len(frame)), best], np.nan),
                                       index=close.index)
        mom5 = pd.DataFrame({s: _ret(p[s], 5) for s in secs})
        trend = pd.DataFrame({s: p[s] / p[s].rolling(50, min_periods=40).mean() - 1 for s in secs})
        r20 = pd.DataFrame({s: _ret(p[s], 20) for s in secs})
        ret1 = pd.DataFrame({s: _ret(p[s], 1) for s in secs})
        out["sec_mom5"], out["sec_trend"] = pick(mom5), pick(trend)
        out["rs_sec20"] = _ret(close, 20) - pick(r20)
        b = pick(pd.DataFrame(betas))
        implied1 = implied1 + (b * pick(ret1)).fillna(0.0)
        have_driver |= b.notna()
    push = pd.Series(0.0, index=close.index)
    any_cmd = pd.Series(False, index=close.index)
    for d in DRIVERS:
        if d not in p or p[d].notna().sum() < MIN_OBS:
            continue
        b, c = _beta_corr(r, R[d])
        b = b.where(c.abs() >= MIN_CORR, 0.0)
        push = push + (b * _ret(p[d], 5)).fillna(0.0)
        implied1 = implied1 + (b * _ret(p[d], 1)).fillna(0.0)
        any_cmd |= b.notna()
        have_driver |= b.notna()
    out["cmd_push5"] = push.where(any_cmd)
    out["spill_gap1"] = (implied1 - _ret(close, 1)).where(have_driver)
    return out[[c for g in PRICE_GROUPS for c in GROUPS[g]]]


# ------------------------------------------------------------------ live / point-in-time lookups
_FRAMES: dict = {}


def asof(symbol: str, day: dt.date, pan: pd.DataFrame | None = None) -> dict:
    """Price-based market features for `symbol` from the last row strictly before `day` (known at decision time)."""
    key = (symbol, dt.date.today())
    if key not in _FRAMES:
        try:
            from .kite.sync import candles
            c = candles(symbol)
            pan = panel() if pan is None else pan
            _FRAMES[key] = stock_frame(pd.Series(c.close.to_numpy(float), index=pd.to_datetime(c.date).dt.normalize()),
                                       pan) if len(c) and len(pan.columns) else None
        except Exception as e:
            log.debug("market features %s: %s", symbol, e)
            _FRAMES[key] = None
        if len(_FRAMES) > 2000:
            _FRAMES.clear()
    f = _FRAMES.get(key)
    if f is None or f.empty:
        return {}
    f = f[f.index < pd.Timestamp(day)]
    if f.empty:
        return {}
    row = f.iloc[-1]
    return {k: float(v) for k, v in row.items() if pd.notna(v)}


_SENT: dict = {}


def sentiment_asof(symbol: str, day: dt.date) -> dict:
    """News sentiment and item count from headlines published before `day`."""
    key = dt.date.today()
    if _SENT.get("key") != key:
        try:
            from . import sentiment
            d = sentiment.daily()
            _SENT.update(key=key, df={s: g.set_index("date").sort_index() for s, g in d.groupby("symbol")})
        except Exception:
            _SENT.update(key=key, df={})
    g = _SENT["df"].get(symbol)
    if g is None:
        return {}
    g = g[g.index < pd.Timestamp(day)]
    if g.empty:
        return {}
    return {"sent": float(g.sent.iat[-1]), "news_n5": math.log1p(float(g.sent_n5.iat[-1]))}


def features(symbol: str, day: dt.date, facts: dict | None = None, pan: pd.DataFrame | None = None) -> dict:
    """All context features for one pick (missing ones stay missing: NaN for the learned model)."""
    out = {k: float("nan") for k in FEATURES}
    out.update(asof(symbol, day, pan))
    out.update(sentiment_asof(symbol, day))
    fs = (facts or {}).get("fund_score")
    if fs is not None:
        out["fund"] = float(fs) / 100
    return out


def status() -> dict:
    """What the context has: last date and number of days per series."""
    pan = panel(refresh=True)
    return {c: {"last": str(pan[c].last_valid_index().date()) if pan[c].notna().any() else None,
                "days": int(pan[c].notna().sum())} for c in pan.columns}


def health(now: dt.datetime | None = None) -> list[dict]:
    """Is each input actually arriving, and if not, why? One row per feed: count in the last day / week, when it
    last arrived, and the latest run's own message (the agent log, the sentiment run, the market sync)."""
    from sqlalchemy import func, select
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = []

    def add(name, n_day, n_week, last, what, why=None):
        stale = last is None or (now - (last if last.tzinfo else last.replace(tzinfo=dt.timezone.utc))) > dt.timedelta(days=3)
        rows.append({"feed": name, "day": n_day, "week": n_week, "last": last.isoformat()[:16] if last else None,
                     "ok": not stale, "what": what, "why": why})

    def agent_note(s, AgentRun, agent):
        r = s.scalars(select(AgentRun).where(AgentRun.agent == agent).order_by(AgentRun.started_at.desc()).limit(1)).first()
        if r is None:
            return "this agent has never run: is the worker container up? (sudo docker compose ps)"
        when = r.started_at.isoformat()[:16].replace("T", " ")
        return f"last run {when} UTC: {r.rows} new" + (f"; {r.message}" if r.message else "") + ("" if r.ok else " (failed)")
    try:
        from invplat.db import AgentRun, Company, Financial, Filing, News, Session as Pub, Shareholding
        with Pub() as s:
            n_comp = s.scalar(select(func.count()).select_from(Company)) or 0
            add("Company list", n_comp, None, s.scalar(select(func.max(Company.fetched_at))), "NSE / BSE masters, 07:05 weekdays",
                agent_note(s, AgentRun, "company_master") + ("" if n_comp else
                "; without it no headline can be tied to a stock"))
            for name, model, col, what, agent in (
                    ("News headlines", News, News.published_at, "headline + link, every 10 min", "news"),
                    ("Exchange filings", Filing, Filing.fetched_at, "NSE announcements, every 15 min 08:00-22:00", "filings"),
                    ("Financial results", Financial, Financial.fetched_at, "NSE results / annual reports, every 15 min", "fundamentals"),
                    ("Shareholding and pledges", Shareholding, Shareholding.fetched_at, "NSE shareholding patterns, every 15 min", "shareholding")):
                c = [s.scalar(select(func.count()).select_from(model).where(col >= now - dt.timedelta(days=d)))
                     for d in (1, 7)]
                why = agent_note(s, AgentRun, agent)
                if agent == "news":
                    recent = s.scalars(select(News.symbols).where(News.published_at >= now - dt.timedelta(days=1))).all()
                    why += f"; {sum(1 for x in recent if x)} of {len(recent)} in 24 h name a listed stock"
                add(name, *c, s.scalar(select(func.max(col))), what, why)
    except Exception as e:
        rows.append({"feed": "Public data (news, filings, results)", "ok": False, "what": f"not reachable: {e}"[:160]})
    try:
        from . import sentiment
        from .kite.store import SentimentScore, Session
        st = sentiment.last_status()
        why = (f"last run {st['at'][:16].replace('T', ' ')} UTC with {st['provider']}: {st['items']} items, "
               f"{st['with_stocks']} naming a stock, {st['scored']} scored" + (f"; {st['note']}" if st.get("note") else "")
               ) if st else "no run recorded yet (runs at :20 past each hour, 07:20-22:20)"
        with Session() as s:
            c = [s.scalar(select(func.count()).select_from(SentimentScore).where(SentimentScore.scored_at >= now - dt.timedelta(days=d)))
                 for d in (1, 7)]
            add("News sentiment (AI)", *c, s.scalar(select(func.max(SentimentScore.scored_at))), "hourly, 07:20-22:20", why)
    except Exception as e:
        rows.append({"feed": "News sentiment (AI)", "ok": False, "what": str(e)[:160]})
    pan = panel()
    errs = sync_errors()
    for name in ("NIFTY 50", "NIFTY BANK", "INDIA VIX", "GOLD", "CRUDEOIL", "USDINR"):
        last = pan[name].last_valid_index() if name in pan else None
        last = last.to_pydatetime().replace(tzinfo=dt.timezone.utc) if last is not None else None
        add(f"Market: {name}", None, None, last, "daily close from Kite, 16:05 on days you're logged in",
            (errs.get("errors") or {}).get(name))
    return rows
