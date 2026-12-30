"""Strategy lab: backtest every Autopilot strategy on Zerodha candles, after charges and slippage, and judge it
on data it was not designed on. Only strategies that pass may trade real money (paper trading is always on).

Rules of the lab
  * signals use only information available at the decision time (yesterday's close for next-day entries;
    the bar's close for intraday); entries are at the next open (swing) or the signal price plus slippage;
  * stop before target when both fall inside one bar (conservative);
  * every trade pays Zerodha's real charges (costs.py) on a ₹10,000 position, so fixed fees like the DP
    charge weigh as they will on a small account;
  * the first 60% of the period is "in-sample", the last 40% "out-of-sample"; a strategy passes only if
    both halves are profitable and the out-of-sample half has >= 30 trades and a profit factor >= 1.15
    (momentum rotation: beats NIFTY out-of-sample with a positive return);
  * on top of that, the chance that the edge is real and not the luckiest of everything ever tried must be 95% (luck.py,
    owner decision, 30 Dec 2026). Results saved before this rule don't unlock real money or trailing stops.
Strategies
  swing_breakout     20-day high on 1.5x volume above the 50-day; stop 10-day low / 1.5 ATR (max 8%); 2R; 10 days
  swing_pullback     2-day RSI under 10 above the 200-day; stop 2 ATR (max 8%); exit above the 5-day average or 5 days
  btst_strong_close  up >= 2%, close in the top 15% of the day's range on 1.5x volume above the 20-day; buy the
                     close, stop today's low / 1 ATR (max 4%); sell next morning (next open)
  momentum_6m        monthly: top 10 by 6-month return (skipping the last month) among stocks above their 200-day
  intraday_orb       15-minute opening range breakout before 11:00 on above-average volume; stop range low
                     (max 1.5%); 2R; out at 15:15 (needs 15-minute candles)
  intraday_orb_short the mirror image: opening range breakdown before 11:00 on above-average volume; sold
                     short at the bar's close, stop range high (max 1.5% above), target 2R below, bought back at
                     15:15 (MIS charges, slippage on both legs). Tested on every day, not only weak ones, so it
                     has to work without the live market filter's help.
Every strategy except BTST and momentum is also run with trailing stops (trail.py, name + "_trail"): no fixed
target, the stop tightens from +1R. Real money trails only where that version passed and beat the fixed exits.
  intraday_late_<slot>        later-in-the-day setups, per slot (midday 11:00-13:00, afternoon 13:00-14:30), on
  intraday_late_short_<slot>  15-minute candles: a bar closing at a new high (low) of the day, >= 1% up (down) on
                              the day, above (below) VWAP on above-average volume; stop at VWAP (max 1.5%), 2R,
                              out at 15:15. The Autopilot uses real money on a later slot only if its test passed.
  intraday_open_inside        3-minute candles: the 09:18 bar inside the 09:15 bar, then a bar starting before
  intraday_open_inside_short  09:27 closes above (below) the 09:15 bar; entry at that close, stop the other side of
                              the 09:15 bar (max 1.5%), 2R, out at 15:15. Gates real-money Autopilot entries before
                              09:25 (Chartink opening scans); paper may enter them earlier regardless.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
from typing import Callable
import numpy as np
import pandas as pd
from . import costs, luck, safety, trail as trailing

log = logging.getLogger("lab")
POSITION_VALUE = 10_000.0
OOS_SHARE = 0.40
MIN_OOS_TRADES = 30
MIN_PROFIT_FACTOR = 1.15


# ------------------------------------------------------------------ indicator series (no look-ahead)
def frame(px: pd.DataFrame, bench: pd.DataFrame | None = None) -> pd.DataFrame:
    d = px.sort_values("date").reset_index(drop=True).copy()
    d["date"] = pd.to_datetime(d["date"])
    c, h, l, v = d.close, d.high, d.low, d.volume.astype(float)
    for n in (5, 20, 50, 150, 200):
        d[f"sma{n}"] = c.rolling(n).mean()
    d["ema20"] = c.ewm(span=20, adjust=False).mean()
    delta = c.diff()
    for n in (2, 14):
        up = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
        dn = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
        d[f"rsi{n}"] = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    d["atr"] = tr.rolling(14).mean()
    d["atr_pct"] = d.atr / c * 100
    d["vol_ratio"] = v / v.shift(1).rolling(20).mean()
    d["prior_high20"] = h.shift(1).rolling(20).max()
    d["low10"] = l.rolling(10).min()
    d["hi52"] = h.rolling(250, min_periods=200).max()
    d["lo52"] = l.rolling(250, min_periods=200).min()
    for name, n in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126)):
        d[name] = c / c.shift(n) - 1
    d["ret_6m_skip1"] = c.shift(21) / c.shift(126) - 1
    d["chg_pct"] = (c / c.shift(1) - 1) * 100
    d["gap_pct"] = (d.open / c.shift(1) - 1) * 100
    d["close_in_range"] = (c - l) / (h - l).replace(0, np.nan)
    d["value_cr"] = (c * v).rolling(20).mean() / 1e7
    d["sma200_slope"] = d.sma200 / d.sma200.shift(20) - 1
    d["dist_52wh"] = c / d.hi52 - 1
    if bench is not None and len(bench):
        b = bench.sort_values("date").copy()
        b["date"] = pd.to_datetime(b["date"])
        b = b.set_index("date").close
        bc = b.reindex(d.date).ffill().values
        bs = pd.Series(bc)
        d["rs_3m"] = d.ret_3m - (bs / bs.shift(63) - 1).values
        d["rs_6m"] = d.ret_6m - (bs / bs.shift(126) - 1).values
    else:
        d["rs_3m"], d["rs_6m"] = d.ret_3m, d.ret_6m
    d["unsafe"] = safety.unsafe(d)
    return d


# ------------------------------------------------------------------ trade simulation
def simulate(d: pd.DataFrame, signal: pd.Series, *, entry: str, stop_fn: Callable, target_r: float | None,
             hold: int, exit_signal: pd.Series | None = None, product: str = "CNC", next_open_exit: bool = False,
             symbol: str = "", trail: bool = False) -> list[dict]:
    """Walk one stock's signals forward. entry: 'next_open' | 'close'. One position at a time."""
    trades, i, n = [], 0, len(d)
    idx = np.flatnonzero(signal.fillna(False).to_numpy())
    busy_until = -1
    for s in idx:
        if s <= busy_until:
            continue
        e_i = s + 1 if entry == "next_open" else s
        if e_i >= n:
            break
        e_px = float(d.open.iat[e_i] if entry == "next_open" else d.close.iat[s])
        stop = float(stop_fn(d, s, e_px))
        if not (0 < stop < e_px):
            continue
        risk = e_px - stop
        init_stop, best = stop, e_px
        target = e_px + target_r * risk if target_r and not trail else None   # trailing: no cap, let it run
        first = e_i if entry == "next_open" else e_i + 1          # bars the trade can exit on
        out_px, reason, j, stuck = None, "time", None, False
        for j in range(first, n):
            if j >= first + hold and not stuck:
                j -= 1
                break
            if trail and j > first:                              # only what was known at yesterday's close
                best = max(best, float(d.high.iat[j - 1]))
                stop = trailing.level("BUY", e_px, init_stop, best, stop, "CNC", low10=float(d.low10.iat[j - 1]),
                                      atr=float(d.atr.iat[j - 1]) if pd.notna(d.atr.iat[j - 1]) else None)
            lo, hi = float(d.low.iat[j]), float(d.high.iat[j])
            if j and safety.locked_down(lo, hi, float(d.close.iat[j]), float(d.close.iat[j - 1])):
                stuck = True                                     # lower circuit all day: no sell order would fill
                continue
            if stuck:                                            # first day it trades again: out at the open
                out_px, reason = float(d.open.iat[j]), "stop"
                break
            if next_open_exit:                                   # BTST: sell at the next open unless gapped below stop
                o = float(d.open.iat[j])
                out_px, reason = (o, "stop") if o <= stop else (o, "time")
                break
            if lo <= stop:
                out_px, reason = min(stop, float(d.open.iat[j])) if float(d.open.iat[j]) < stop else stop, "stop"
                break
            if target and hi >= target:
                out_px, reason = max(target, float(d.open.iat[j])) if float(d.open.iat[j]) > target else target, "target"
                break
            if exit_signal is not None and bool(exit_signal.iat[j]):
                out_px, reason = float(d.close.iat[j]), "signal"
                break
        if out_px is None:
            if j is None or first + hold > n or stuck:
                break                                            # not finished yet: don't count it
            out_px = float(d.close.iat[j])
        busy_until = j if j is not None else s
        trades.append({"symbol": symbol, "date": d.date.iat[s], "entry": e_px, "exit": out_px, "reason": reason,
                       "net": costs.net_return(e_px, out_px, product=product, value=POSITION_VALUE),
                       "r": (out_px - e_px) / risk})
    return trades


def stats(trades: list[dict]) -> dict:
    if not trades:
        return {"trades": 0}
    r = np.array([t["net"] for t in trades])
    wins, losses = r[r > 0], r[r <= 0]
    pf = float(wins.sum() / abs(losses.sum())) if losses.sum() < 0 else float("inf") if len(wins) else 0.0
    eq = np.cumsum(r * 0.2)                                        # 20% of capital per trade, simple sum
    dd = float((eq - np.maximum.accumulate(np.r_[0, eq])[1:]).min())
    return {"trades": int(len(r)), "win_rate": float((r > 0).mean()), "avg_net_pct": float(r.mean() * 100),
            "profit_factor": round(pf, 3) if math.isfinite(pf) else 99.0,
            "avg_r": float(np.mean([t["r"] for t in trades])),
            "stops": int(sum(t["reason"] == "stop" for t in trades)),
            "targets": int(sum(t["reason"] == "target" for t in trades)),
            "max_drawdown_pct": round(dd * 100, 2)}


def split_judge(trades: list[dict], cut: pd.Timestamp, style: str = "intraday") -> tuple[bool, dict]:
    ins = [t for t in trades if t["date"] < cut]
    oos = [t for t in trades if t["date"] >= cut]
    a, b = stats(ins), stats(oos)
    ok = (b.get("trades", 0) >= MIN_OOS_TRADES and b.get("profit_factor", 0) >= MIN_PROFIT_FACTOR
          and b.get("avg_net_pct", -1) > 0 and a.get("avg_net_pct", -1) > 0)
    return ok, {"in_sample": a, "out_of_sample": b, "cut": str(cut.date()),
                "evidence": luck.evidence(luck.periods(trades, style))}


# ------------------------------------------------------------------ daily strategies
def _cap(lo: float, e: float, max_pct: float) -> float:
    return max(lo, e * (1 - max_pct))


DAILY = {
    "swing_breakout": dict(
        style="swing", entry="next_open", target_r=2.0, hold=10,
        signal=lambda d: (d.close > d.prior_high20) & (d.vol_ratio >= 1.5) & (d.close > d.sma50),
        stop=lambda d, s, e: _cap(min(float(d.low10.iat[s]), e - 1.5 * float(d.atr.iat[s])), e, 0.08)),
    "swing_pullback": dict(
        style="swing", entry="next_open", target_r=None, hold=5,
        signal=lambda d: (d.close > d.sma200) & (d.rsi2 < 10) & (d.sma50 > d.sma200) & (d.ret_1m > -0.10)
        & (d.close >= 0.88 * d.prior_high20),                       # same as the scanner's setup
        exit=lambda d: d.close > d.sma5,
        stop=lambda d, s, e: _cap(e - 2 * float(d.atr.iat[s]), e, 0.08)),
    "btst_strong_close": dict(
        style="btst", entry="close", target_r=None, hold=1, next_open_exit=True, product="BTST",
        signal=lambda d: (d.chg_pct >= 2) & (d.close_in_range >= 0.85) & (d.vol_ratio >= 1.5) & (d.close > d.sma20),
        stop=lambda d, s, e: _cap(min(float(d.low.iat[s]), e - float(d.atr.iat[s])), e, 0.04)),
}


def run_daily(name: str, frames: dict[str, pd.DataFrame], signal_override=None, trail: bool = False) -> tuple[bool, dict]:
    spec = DAILY.get(name, DAILY["swing_breakout"])
    trades = []
    for sym, d in frames.items():
        sig = (signal_override or spec["signal"])(d)
        if "unsafe" in d:                                    # the live lists leave these out, so the test does too
            sig = sig & ~d.unsafe
        trades += simulate(d, sig, entry=spec["entry"], stop_fn=spec["stop"], target_r=spec["target_r"],
                           hold=spec["hold"], exit_signal=spec["exit"](d) if "exit" in spec else None,
                           next_open_exit=spec.get("next_open_exit", False), symbol=sym, trail=trail,
                           product=spec.get("product", "CNC"))
    dates = sorted({x for d in frames.values() for x in d.date})
    if not dates:
        return False, {"note": "no data"}
    cut = dates[int(len(dates) * (1 - OOS_SHARE))]
    ok, m = split_judge(trades, cut, spec["style"])
    m["rules"] = safety.RULES
    m["symbols"], m["period"] = len(frames), [str(dates[0].date()), str(dates[-1].date())]
    return ok, m


def run_momentum(frames: dict[str, pd.DataFrame], bench: pd.DataFrame | None, top: int = 10) -> tuple[bool, dict]:
    """Monthly rotation; portfolio returns after charges vs NIFTY."""
    panel = pd.concat([d.assign(symbol=s)[["date", "symbol", "open", "close", "sma200", "ret_6m_skip1", "value_cr", "unsafe"]]
                       for s, d in frames.items()])
    panel["month"] = panel.date.dt.to_period("M")
    firsts = panel.groupby("month").date.min().sort_values()
    rets, held, months, lead = [], set(), [], []
    index = None
    if bench is not None and len(bench):
        index = bench.assign(date=pd.to_datetime(bench["date"])).sort_values("date").set_index("date").close.astype(float)
    for m, day in firsts.items():
        nxt = firsts[firsts > day]
        if nxt.empty:
            break
        day_rows = panel[panel.date == day].dropna(subset=["ret_6m_skip1", "sma200"])
        pick = day_rows[(day_rows.close > day_rows.sma200) & (day_rows.value_cr >= 2) & ~day_rows.unsafe.astype(bool)] \
            .nlargest(top, "ret_6m_skip1").symbol.tolist()
        if not pick:
            continue
        end = nxt.iloc[0]
        r = []
        for sym in pick:
            a = panel[(panel.symbol == sym) & (panel.date == day)]
            b = panel[(panel.symbol == sym) & (panel.date == end)]
            if a.empty or b.empty:
                continue
            gross = float(b.open.iat[0]) / float(a.open.iat[0]) - 1
            changed = sym not in held
            cost = (costs.round_trip(POSITION_VALUE, POSITION_VALUE * (1 + gross)) / POSITION_VALUE) if changed else 0.0
            r.append(gross - cost - 2 * costs.SLIPPAGE * changed)
        if r:
            rets.append(float(np.mean(r)))
            months.append(day)
            held = set(pick)
            a, b = (index[:day], index[:end]) if index is not None else ((), ())
            lead.append(rets[-1] - (float(b.iat[-1] / a.iat[-1] - 1) if len(a) else 0.0))
    if len(rets) < 12:
        return False, {"note": f"only {len(rets)} months of data"}
    s = pd.Series(rets, index=months)
    cut = s.index[int(len(s) * (1 - OOS_SHARE))]

    def summary(x: pd.Series):
        eq = (1 + x).cumprod()
        b_ret = None
        if bench is not None and len(bench):
            bb = bench.sort_values("date").copy()
            bb["date"] = pd.to_datetime(bb["date"])
            bb = bb.set_index("date").close
            start, stop_ = x.index[0], x.index[-1] + pd.offsets.MonthEnd(1)
            seg = bb[(bb.index >= start) & (bb.index <= stop_)]
            b_ret = float(seg.iat[-1] / seg.iat[0] - 1) if len(seg) > 1 else None
        return {"months": int(len(x)), "total_return_pct": float((eq.iat[-1] - 1) * 100),
                "avg_month_pct": float(x.mean() * 100), "win_months": float((x > 0).mean()),
                "max_drawdown_pct": float(((eq / eq.cummax()) - 1).min() * 100),
                "benchmark_return_pct": None if b_ret is None else b_ret * 100}
    a, b = summary(s[s.index < cut]), summary(s[s.index >= cut])
    ok = b["total_return_pct"] > 0 and (b["benchmark_return_pct"] is None or b["total_return_pct"] > b["benchmark_return_pct"])
    return ok, {"in_sample": a, "out_of_sample": b, "cut": str(cut.date()), "symbols": len(frames), "rules": safety.RULES,
                "evidence": luck.evidence(lead)}


def _vwap(g: pd.DataFrame) -> pd.Series:
    tp = (g.high + g.low + g.close) / 3
    return (tp * g.volume).cumsum() / g.volume.cumsum().replace(0, np.nan)


def _trail_step(trail, side, g, m, k, e, init_stop, stop, best, vw):
    """Trailing in the intraday lab: from the bar after entry, using only the previous bar (and VWAP so far)."""
    if not trail or m <= k + 1:
        return stop, best
    hi, lo = float(g.high.iat[m - 1]), float(g.low.iat[m - 1])
    best = min(best, lo) if side == "SELL" else max(best, hi)
    v = float(vw.iat[m - 1]) if pd.notna(vw.iat[m - 1]) else None
    return trailing.level(side, e, init_stop, best, stop, "MIS", bar_low=lo, bar_high=hi, vwap=v), best


def run_orb(intraday: dict[str, pd.DataFrame], side: str = "BUY", trail: bool = False) -> tuple[bool, dict]:
    """Opening-range breakout (BUY) or breakdown (SELL, intraday short) on 15-minute candles (MIS charges)."""
    if side == "SELL":
        return _run_orb_short(intraday, trail)
    trades = []
    for sym, df in intraday.items():
        d = df.sort_values("date").copy()
        d["date"] = pd.to_datetime(d["date"])
        d["day"] = d.date.dt.date
        avg_vol = d.groupby("day").volume.mean().shift(1).rolling(10).mean()
        for day, g in d.groupby("day"):
            g = g.reset_index(drop=True)
            if len(g) < 10 or pd.isna(avg_vol.get(day)):
                continue
            hi, lo = float(g.high.iat[0]), float(g.low.iat[0])
            for k in range(1, len(g)):
                t = g.date.iat[k].time()
                if t >= dt.time(11, 0):
                    break
                if g.close.iat[k] > hi and g.volume.iat[k] > avg_vol[day]:
                    e = float(g.close.iat[k])
                    stop = max(lo, e * 0.985)
                    if stop >= e:
                        break
                    tgt = e + 2 * (e - stop)
                    out, why = None, "time"
                    init_stop, best, vw = stop, e, _vwap(g)
                    for m in range(k + 1, len(g)):
                        stop, best = _trail_step(trail, "BUY", g, m, k, e, init_stop, stop, best, vw)
                        if g.low.iat[m] <= stop:
                            out, why = stop, "stop" if stop == init_stop else "trail"
                            break
                        if not trail and g.high.iat[m] >= tgt:
                            out, why = tgt, "target"
                            break
                        if g.date.iat[m].time() >= dt.time(15, 15):
                            out = float(g.close.iat[m])
                            break
                    out = out if out is not None else float(g.close.iat[-1])
                    trades.append({"symbol": sym, "date": pd.Timestamp(day), "entry": e, "exit": out, "reason": why,
                                   "net": costs.net_return(e, out, product="MIS", value=POSITION_VALUE),
                                   "r": (out - e) / (e - init_stop)})
                    break
    if not trades:
        return False, {"note": "no 15-minute candles yet (the lab downloads them when you're logged in to Zerodha)"}
    days = sorted({t["date"] for t in trades})
    ok, m = split_judge(trades, days[int(len(days) * (1 - OOS_SHARE))])
    m["symbols"] = len(intraday)
    return ok, m


def _run_orb_short(intraday: dict[str, pd.DataFrame], trail: bool = False) -> tuple[bool, dict]:
    trades = []
    for sym, df in intraday.items():
        d = df.sort_values("date").copy()
        d["date"] = pd.to_datetime(d["date"])
        d["day"] = d.date.dt.date
        avg_vol = d.groupby("day").volume.mean().shift(1).rolling(10).mean()
        for day, g in d.groupby("day"):
            g = g.reset_index(drop=True)
            if len(g) < 10 or pd.isna(avg_vol.get(day)):
                continue
            hi, lo = float(g.high.iat[0]), float(g.low.iat[0])
            for k in range(1, len(g)):
                if g.date.iat[k].time() >= dt.time(11, 0):
                    break
                if g.close.iat[k] < lo and g.volume.iat[k] > avg_vol[day]:
                    e = float(g.close.iat[k])
                    stop = min(hi, e * 1.015)
                    if stop <= e:
                        break
                    tgt = e - 2 * (stop - e)
                    out, why = None, "time"
                    init_stop, best, vw = stop, e, _vwap(g)
                    for m in range(k + 1, len(g)):
                        stop, best = _trail_step(trail, "SELL", g, m, k, e, init_stop, stop, best, vw)
                        if g.high.iat[m] >= stop:              # stop first if both fall in one bar
                            out, why = max(stop, float(g.open.iat[m])), "stop" if stop == init_stop else "trail"
                            break
                        if not trail and g.low.iat[m] <= tgt:
                            out, why = tgt, "target"
                            break
                        if g.date.iat[m].time() >= dt.time(15, 15):
                            out = float(g.close.iat[m])
                            break
                    out = out if out is not None else float(g.close.iat[-1])
                    trades.append({"symbol": sym, "date": pd.Timestamp(day), "entry": e, "exit": out, "reason": why,
                                   "net": costs.net_return(e, out, product="MIS", value=POSITION_VALUE, side="SELL"),
                                   "r": (e - out) / (init_stop - e)})
                    break
    if not trades:
        return False, {"note": "no 15-minute candles yet (the lab downloads them when you're logged in to Zerodha)"}
    days = sorted({t["date"] for t in trades})
    ok, m = split_judge(trades, days[int(len(days) * (1 - OOS_SHARE))])
    m["symbols"] = len(intraday)
    return ok, m


OPEN_INSIDE, OPEN_INSIDE_SHORT = "intraday_open_inside", "intraday_open_inside_short"


def run_open_inside(c3: dict[str, pd.DataFrame], side: str = "BUY", trail: bool = False) -> tuple[bool, dict]:
    """Opening inside bar on 3-minute candles, broken in the trade's direction before 09:27 (MIS charges)."""
    short = side == "SELL"
    trades = []
    for sym, df in c3.items():
        d = df.sort_values("date").copy()
        d["date"] = pd.to_datetime(d["date"])
        if d.date.dt.tz is not None:
            d["date"] = d.date.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        d["day"] = d.date.dt.date
        for day, g in d.groupby("day"):
            g = g.reset_index(drop=True)
            if len(g) < 20 or g.date.iat[0].time() != dt.time(9, 15):
                continue
            mh, ml = float(g.high.iat[0]), float(g.low.iat[0])
            if not (float(g.high.iat[1]) <= mh and float(g.low.iat[1]) >= ml):
                continue
            for k in range(2, len(g)):
                if g.date.iat[k].time() >= dt.time(9, 27):
                    break
                c = float(g.close.iat[k])
                if not ((c < ml) if short else (c > mh)):
                    continue
                stop = min(mh, c * 1.015) if short else max(ml, c * 0.985)
                risk = abs(c - stop)
                if risk <= 0:
                    break
                tgt = c - 2 * risk if short else c + 2 * risk
                out, why = None, "time"
                init_stop, best, vw = stop, c, _vwap(g)
                for m in range(k + 1, len(g)):
                    stop, best = _trail_step(trail, side, g, m, k, c, init_stop, stop, best, vw)
                    hi, lo = float(g.high.iat[m]), float(g.low.iat[m])
                    if (hi >= stop) if short else (lo <= stop):       # stop first if both fall in one bar
                        out, why = stop, "stop" if stop == init_stop else "trail"
                        break
                    if not trail and ((lo <= tgt) if short else (hi >= tgt)):
                        out, why = tgt, "target"
                        break
                    if g.date.iat[m].time() >= dt.time(15, 15):
                        out = float(g.close.iat[m])
                        break
                out = out if out is not None else float(g.close.iat[-1])
                trades.append({"symbol": sym, "date": pd.Timestamp(day), "entry": c, "exit": out, "reason": why,
                               "net": costs.net_return(c, out, product="MIS", value=POSITION_VALUE, side=side),
                               "r": ((c - out) if short else (out - c)) / risk})
                break
    if not trades:
        return False, {"note": "no opening inside bars in the 3-minute candles yet (downloaded when you're logged in)"}
    days = sorted({t["date"] for t in trades})
    ok, m = split_judge(trades, days[int(len(days) * (1 - OOS_SHARE))])
    m["symbols"] = len(c3)
    return ok, m


LATE_SLOTS = {"midday": (dt.time(11, 0), dt.time(13, 0)), "afternoon": (dt.time(13, 0), dt.time(14, 30))}


def run_late(intraday: dict[str, pd.DataFrame], slot: str, side: str = "BUY", trail: bool = False) -> tuple[bool, dict]:
    """New high (BUY) / low (SELL) of the day inside one time slot, with trend, VWAP and volume filters."""
    start, end = LATE_SLOTS[slot]
    short = side == "SELL"
    trades = []
    for sym, df in intraday.items():
        d = df.sort_values("date").copy()
        d["date"] = pd.to_datetime(d["date"])
        if d.date.dt.tz is not None:
            d["date"] = d.date.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        d["day"] = d.date.dt.date
        avg_vol = d.groupby("day").volume.mean().shift(1).rolling(10).mean()
        prev_close = d.groupby("day").close.last().shift(1)
        for day, g in d.groupby("day"):
            g = g.reset_index(drop=True)
            pc = prev_close.get(day)
            if len(g) < 20 or pd.isna(avg_vol.get(day)) or pd.isna(pc):
                continue
            tp = (g.high + g.low + g.close) / 3
            vwap = (tp * g.volume).cumsum() / g.volume.cumsum().replace(0, np.nan)
            for k in range(1, len(g)):
                t = g.date.iat[k].time()
                if t < start:
                    continue
                if t >= end:
                    break
                c = float(g.close.iat[k])
                chg = c / pc - 1
                if short:
                    sig = c <= float(g.low.iloc[:k].min()) and chg <= -0.01 and c < vwap.iat[k]
                else:
                    sig = c >= float(g.high.iloc[:k].max()) and chg >= 0.01 and c > vwap.iat[k]
                if not (sig and g.volume.iat[k] > avg_vol[day]):
                    continue
                v = float(vwap.iat[k])
                stop = min(max(v, c * 1.003), c * 1.015) if short else max(min(v, c * 0.997), c * 0.985)
                risk = abs(stop - c)
                tgt = c - 2 * risk if short else c + 2 * risk
                out, why = None, "time"
                init_stop, best = stop, c
                for m in range(k + 1, len(g)):
                    stop, best = _trail_step(trail, side, g, m, k, c, init_stop, stop, best, vwap)
                    hi, lo = float(g.high.iat[m]), float(g.low.iat[m])
                    if (hi >= stop) if short else (lo <= stop):
                        out, why = stop, "stop" if stop == init_stop else "trail"
                        break
                    if not trail and ((lo <= tgt) if short else (hi >= tgt)):
                        out, why = tgt, "target"
                        break
                    if g.date.iat[m].time() >= dt.time(15, 15):
                        out = float(g.close.iat[m])
                        break
                out = out if out is not None else float(g.close.iat[-1])
                trades.append({"symbol": sym, "date": pd.Timestamp(day), "entry": c, "exit": out, "reason": why,
                               "net": costs.net_return(c, out, product="MIS", value=POSITION_VALUE, side=side),
                               "r": ((c - out) if short else (out - c)) / risk})
                break
    if not trades:
        return False, {"note": "no 15-minute candles yet (the lab downloads them when you're logged in to Zerodha)"}
    days = sorted({t["date"] for t in trades})
    ok, m = split_judge(trades, days[int(len(days) * (1 - OOS_SHARE))])
    m["symbols"] = len(intraday)
    return ok, m


def late_name(slot: str, short: bool = False) -> str:
    return f"intraday_late_{'short_' if short else ''}{slot}"


STYLE = {"swing_breakout": "swing", "swing_pullback": "swing", "btst_strong_close": "btst",
         "momentum_6m": "momentum", "intraday_orb": "intraday", "intraday_orb_short": "intraday_short",
         **{late_name(sl): "intraday" for sl in LATE_SLOTS}, **{late_name(sl, True): "intraday_short" for sl in LATE_SLOTS},
         OPEN_INSIDE: "intraday", OPEN_INSIDE_SHORT: "intraday_short"}


# ------------------------------------------------------------------ run + gate
def load(symbols: list[str]) -> tuple[dict[str, pd.DataFrame], pd.DataFrame | None]:
    from . import scanner
    from .kite import settings
    from .kite.sync import candles
    prices = scanner.load_prices(symbols)
    try:
        bench = candles(settings.BENCHMARK)
    except KeyError:
        bench = None
    return {s: frame(p, bench) for s, p in prices.items()}, bench


def intraday_candles(symbols: list[str], kite=None, days: int = 150, interval: str = "15minute") -> dict[str, pd.DataFrame]:
    from .kite.sync import candles, sync_history
    out = {}
    for sym in symbols:
        try:
            if kite is not None:
                sync_history(kite, sym, interval, start=dt.date.today() - dt.timedelta(days=days))
            df = candles(sym, interval)
        except Exception as e:
            log.info("%s candles %s: %s", interval, sym, e)
            continue
        if len(df) > 200:
            out[sym] = df
    return out


def run(symbols: list[str] | None = None, kite=None, frames=None, bench=None, intraday=None,
        three_min=None) -> dict[str, dict]:
    """Backtest every strategy and save the results. Returns {strategy: {"passed", "metrics"}}."""
    from .kite.store import LabResult, Session, init_db
    if frames is None:
        from . import scanner
        symbols = symbols or scanner.saved_universe()[:300]
        frames, bench = load(symbols)
    results = {}
    for name in DAILY:
        ok, m = run_daily(name, frames)
        results[name] = {"passed": ok, "metrics": m}
        if name in TRAIL_DAILY:
            ok, m = run_daily(name, frames, trail=True)
            results[name + TRAIL] = {"passed": ok, "metrics": m}
    ok, m = run_momentum(frames, bench)
    results["momentum_6m"] = {"passed": ok, "metrics": m}
    if intraday is None:
        liquid = sorted(frames, key=lambda s: -float(frames[s].value_cr.iat[-1] if len(frames[s]) else 0))[:40]
        intraday = intraday_candles(liquid, kite)
    for tr in (False, True):                           # each intraday test with fixed exits, then trailing
        sfx = TRAIL if tr else ""
        ok, m = run_orb(intraday, trail=tr)
        results["intraday_orb" + sfx] = {"passed": ok, "metrics": m}
        ok, m = run_orb(intraday, side="SELL", trail=tr)
        results["intraday_orb_short" + sfx] = {"passed": ok, "metrics": m}
        for sl in LATE_SLOTS:
            for short in (False, True):
                ok, m = run_late(intraday, sl, "SELL" if short else "BUY", trail=tr)
                results[late_name(sl, short) + sfx] = {"passed": ok, "metrics": m}
    if three_min is None:
        liquid = sorted(frames, key=lambda s: -float(frames[s].value_cr.iat[-1] if len(frames[s]) else 0))[:40]
        three_min = intraday_candles(liquid, kite, days=60, interval="3minute")
    for tr in (False, True):
        sfx = TRAIL if tr else ""
        for name, side in ((OPEN_INSIDE, "BUY"), (OPEN_INSIDE_SHORT, "SELL")):
            ok, m = run_open_inside(three_min, side, trail=tr)
            results[name + sfx] = {"passed": ok, "metrics": m}
    init_db()
    tries = luck.record(luck.key(f"{name}|{r['metrics'].get('rules') or 'first'}") for name, r in results.items())
    for r in results.values():
        r["passed"], r["metrics"] = luck.judge(r["passed"], r["metrics"], tries)
    with Session() as s:
        for name, r in results.items():
            s.add(LabResult(strategy=name, style=STYLE[name.removesuffix(TRAIL)], passed=r["passed"],
                            metrics=_jsonable(r["metrics"])))
        s.commit()
    return results


def _jsonable(x):
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if not math.isfinite(float(x)) else round(float(x), 4)
    if isinstance(x, np.integer):
        return int(x)
    return x


def latest() -> dict[str, "object"]:
    """Newest result per strategy."""
    from sqlalchemy import func, select
    from .kite.store import LabResult, Session, init_db
    init_db()
    with Session() as s:
        newest = select(LabResult.strategy, func.max(LabResult.id).label("mid")).group_by(LabResult.strategy).subquery()
        rows = s.scalars(select(LabResult).join(newest, LabResult.id == newest.c.mid)).all()
    return {r.strategy: r for r in rows}


def _counts(name: str, r) -> bool:
    """A pass under today's rules: the luck test for all, and the safety check for daily and momentum tests. Anything
    older waits for the lab to run again."""
    m = r.metrics or {}
    daily = {*DAILY, *(n + TRAIL for n in DAILY), "momentum_6m"}
    return bool(r.passed and m.get("judge") == luck.RULES and (name not in daily or m.get("rules") == safety.RULES))


def passed_strategies() -> set[str]:
    return {k for k, r in latest().items() if _counts(k, r)}


TRAIL = "_trail"
TRAIL_DAILY = ("swing_breakout", "swing_pullback")      # BTST sells next morning and momentum rotates: no trailing


def _oos(r) -> float | None:
    try:
        return float(((r.metrics or {}).get("out_of_sample") or {}).get("avg_net_pct"))
    except (TypeError, ValueError):
        return None


def trailing_wins(strategies) -> bool:
    """Real money trails only where the lab's trailing version passed AND beat the fixed exits out of sample."""
    got = latest()
    for name in strategies:
        t, f = got.get(name + TRAIL), got.get(name)
        if t is None or not _counts(name + TRAIL, t) or _oos(t) is None:
            continue
        if f is None or _oos(f) is None or _oos(t) > _oos(f):
            return True
    return False
