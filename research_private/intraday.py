"""Live-market scans on Zerodha quotes (needs that morning's Kite login).

  day trade  (09:25 IST)  10 minutes after the open: gap-and-go, breaking yesterday's high on heavy
                          early volume, gap-down reversal. Intraday (MIS) plans: stop under the day's low /
                          VWAP (max 1.5% risk), target 2R, exit by 15:15.
  day shorts (09:25 IST)  the mirror image, saved as their own list ("ishort"): breaking yesterday's low,
                          gap-down-and-go, failed gap-up, heavy selling below VWAP. Only on weak days (NIFTY
                          below its 200-day average or below today's open and yesterday's close), only very
                          liquid stocks (F&O list when known; >= SHORT_MIN_VALUE_CR crore traded a day), never
                          within 3% of the upper circuit or with results/board meetings due. Plans: stop above
                          the day's high / VWAP (max 1.5%), target 2R, bought back by 15:15.
  BTST       (15:00 IST)  "buy today, sell tomorrow": strong close near the day's high on heavy volume,
                          or a fresh 20-day breakout today. Delivery (CNC) plans: stop under today's low or
                          1 ATR (max 4% risk), target 1.5R, sell the next trading day.

One quote call per 500 stocks gives today's open/high/low/last price, volume and VWAP for the whole liquid
universe; yesterday's daily candles (already stored) give prior highs, average volume, ATR and trend.
  rolling    (every 10 min, 09:35-14:30) the same day-trade + short scan again, plus setups that suit later in the
             day (pullback to VWAP in a trending stock, new high / low of the day). Picks are tagged with their
             time slot (open < 11:00, midday < 13:00, afternoon) and each setup learns per slot ("hod_break@midday").
             New picks are added to today's lists (earlier picks stay); only new ones get the AI review.

Each pick gets the AI review and becomes a scored trade idea (intraday ideas are scored on the same day's
candle, BTST on the next day's). Nothing is ordered automatically.
"""
from __future__ import annotations
import datetime as dt
import logging
import os
import pandas as pd
from . import bot, recommend, scanner
from .kite import settings

log = logging.getLogger("intraday")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
OPEN, CLOSE = dt.time(9, 15), dt.time(15, 30)
TOP_N = int(os.getenv("INTRADAY_TOP_N", "8"))
MIN_SCORE = float(os.getenv("INTRADAY_MIN_SCORE", "40"))


class MarketClosed(RuntimeError):
    pass


# ------------------------------------------------------------------ live data
QUOTE_COLS = ["symbol", "ltp", "open", "high", "low", "prev_close", "volume", "vwap", "upper_circuit", "lower_circuit", "ts"]


from .scanner import PLAN_HINT, NoQuotes  # noqa: E402  (one error type for "Zerodha gave no prices")


def live_quotes(kite, symbols: list[str]) -> pd.DataFrame:
    rows, errors = [], []
    for i in range(0, len(symbols), 500):
        keys = [f"NSE:{x}" for x in symbols[i:i + 500]]
        try:
            got = kite.quote(keys)
        except Exception as e:
            log.warning("quote chunk %d failed: %s", i, e)
            errors.append(f"{type(e).__name__}: {e}")
            continue
        for key, q in got.items():
            o = q.get("ohlc") or {}
            rows.append({"symbol": key.split(":", 1)[1], "ltp": q.get("last_price"), "open": o.get("open"),
                         "high": o.get("high"), "low": o.get("low"), "prev_close": o.get("close"),
                         "volume": q.get("volume") or 0, "vwap": q.get("average_price"),
                         "upper_circuit": q.get("upper_circuit_limit"),
                         "lower_circuit": q.get("lower_circuit_limit"), "ts": q.get("timestamp")})
    df = pd.DataFrame(rows, columns=QUOTE_COLS)
    df = df.dropna(subset=["ltp", "open", "high", "low", "prev_close"])
    if df.empty and symbols:
        why = errors[0] if errors else "Zerodha returned no prices"
        raise NoQuotes(f"No live prices from Zerodha for {len(symbols)} stocks ({why[:200]}). {PLAN_HINT}")
    return df


def session_fraction(now: dt.datetime) -> float:
    """Share of the 375-minute session elapsed (for relative volume)."""
    t = now.astimezone(IST)
    mins = (t.hour * 60 + t.minute) - (OPEN.hour * 60 + OPEN.minute)
    return min(max(mins, 5), 375) / 375


def features(q: dict, daily: pd.DataFrame, frac: float, today: dt.date) -> dict | None:
    """Live quote + the stock's prior daily candles (today's candle excluded if already stored)."""
    d = daily.sort_values("date")
    d = d[pd.to_datetime(d.date).dt.date < today] if len(d) else d
    if len(d) < 60:
        return None
    c, h, l, v = d.close, d.high, d.low, d.volume.astype(float)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = float(tr.tail(14).mean())
    ltp, prev = float(q["ltp"]), float(q["prev_close"])
    avg_vol = float(v.tail(20).mean()) or 1.0
    rng = max(float(q["high"]) - float(q["low"]), 1e-9)
    vwap = float(q["vwap"]) if q.get("vwap") else ltp
    return {**{k: q[k] for k in ("symbol", "ltp", "open", "high", "low", "prev_close", "volume")},
            "vwap": vwap, "upper_circuit": q.get("upper_circuit"),
            "chg_pct": (ltp / prev - 1) * 100, "gap_pct": (float(q["open"]) / prev - 1) * 100,
            "rel_vol": float(q["volume"]) / (avg_vol * frac), "close_in_range": (ltp - float(q["low"])) / rng,
            "prev_high": float(h.iloc[-1]), "prev_low": float(l.iloc[-1]), "high20": float(h.tail(20).max()),
            "sma20": float(c.tail(20).mean()), "sma50": float(c.tail(50).mean()), "atr": atr,
            "atr_pct": atr / ltp * 100, "ret_3m": float(c.iloc[-1] / c.iloc[-64] - 1) if len(c) > 64 else 0.0,
            "value_cr": float((c * v).tail(20).mean() / 1e7)}


# ------------------------------------------------------------------ setups
INTRADAY = {
    "gap_and_go": ("Gap up and holding", lambda x: x["gap_pct"] >= 1 and x["ltp"] > x["open"] and x["ltp"] >= x["high"] * 0.995
                   and x["ltp"] > x["vwap"] and x["rel_vol"] >= 2,
                   "opened {gap_pct:+.1f}% higher and is holding near the high above VWAP on {rel_vol:.1f}x volume"),
    "prev_high_break": ("Breaking yesterday's high", lambda x: x["ltp"] > x["prev_high"] and x["ltp"] >= x["high"] * 0.997
                        and x["ltp"] > x["vwap"] and x["rel_vol"] >= 1.5,
                        "trading above yesterday's high ({prev_high:.2f}) on {rel_vol:.1f}x early volume"),
    "gap_down_reversal": ("Gap-down reversal", lambda x: x["gap_pct"] <= -1 and x["ltp"] > x["prev_close"] and x["ltp"] > x["vwap"],
                          "opened {gap_pct:+.1f}% lower but is now above yesterday's close and VWAP"),
}
BTST = {
    "strong_close": ("Strong close near the high", lambda x: x["chg_pct"] >= 2 and x["close_in_range"] >= 0.85
                     and x["ltp"] > x["vwap"] and x["rel_vol"] >= 1.5 and x["ltp"] > x["sma20"],
                     "up {chg_pct:+.1f}%, in the top {top_pct:.0f}% of today's range, above VWAP, {rel_vol:.1f}x volume"),
    "breakout_today": ("20-day breakout today", lambda x: x["ltp"] > x["high20"] and x["rel_vol"] >= 1.5 and x["close_in_range"] >= 0.75,
                       "broke above its 20-day high ({high20:.2f}) today on {rel_vol:.1f}x volume"),
}


LATE = {
    "vwap_pullback": ("Pullback to VWAP in an up-trend", lambda x: x["chg_pct"] >= 1 and x["ltp"] > x["vwap"]
                      and x["ltp"] <= x["vwap"] * 1.005 and x["high"] > x["vwap"] * 1.01 and x["rel_vol"] >= 1.2,
                      "up {chg_pct:+.1f}% and pulled back to VWAP ({vwap:.2f}) on {rel_vol:.1f}x volume"),
    "hod_break": ("New high of the day", lambda x: x["ltp"] >= x["high"] * 0.998 and x["chg_pct"] >= 1
                  and x["ltp"] > x["vwap"] and x["rel_vol"] >= 1.5,
                  "making a new high of the day, up {chg_pct:+.1f}%, above VWAP, {rel_vol:.1f}x volume"),
}
LATE_SHORTS = {
    "vwap_reject": ("Rejected at VWAP in a down-trend", lambda x: x["chg_pct"] <= -1 and x["ltp"] < x["vwap"]
                    and x["ltp"] >= x["vwap"] * 0.995 and x["low"] < x["vwap"] * 0.99 and x["rel_vol"] >= 1.2,
                    "down {chg_pct:+.1f}% and turned back at VWAP ({vwap:.2f}) on {rel_vol:.1f}x volume"),
    "lod_break": ("New low of the day", lambda x: x["ltp"] <= x["low"] * 1.002 and x["chg_pct"] <= -1
                  and x["ltp"] < x["vwap"] and x["rel_vol"] >= 1.5,
                  "making a new low of the day, down {chg_pct:+.1f}%, below VWAP, {rel_vol:.1f}x volume"),
}
SLOTS = (("open", dt.time(11, 0)), ("midday", dt.time(13, 0)), ("afternoon", dt.time(23, 59)))
ROLLING_END = dt.time(14, 30)
ROLLING_TOP_N = int(os.getenv("ROLLING_TOP_N", "3"))


def slot_of(t: dt.datetime | dt.time) -> str:
    tt = t.astimezone(IST).time() if isinstance(t, dt.datetime) else t
    return next(name for name, end in SLOTS if tt < end)


def _slotted(hits: list[tuple[str, str]], slot: str) -> list[tuple[str, str]]:
    """After the open, every setup learns separately per time slot: 'hod_break' at 12:10 -> 'hod_break@midday'."""
    return hits if slot == "open" else [(f"{k}@{slot}", why) for k, why in hits]


def _hits(x: dict, setups: dict) -> list[tuple[str, str]]:
    out = []
    for key, (label, test, why) in setups.items():
        try:
            if test(x):
                out.append((key, f"{label}: " + why.format(top_pct=(1 - x["close_in_range"]) * 100 or 1, **x)))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
    return out


def plan(x: dict, mode: str) -> dict:
    entry, atr = float(x["ltp"]), max(float(x["atr"]), float(x["ltp"]) * 0.005)
    if mode == "intraday":
        stop = max(min(float(x["low"]), float(x["vwap"])), entry - 0.5 * atr, entry * 0.985)
        risk = max(entry - stop, entry * 0.003)
        target = entry + 2 * risk
        hold = 0
    else:
        stop = max(min(float(x["low"]), entry - atr), entry * 0.96)
        risk = max(entry - stop, entry * 0.005)
        target = entry + 1.5 * risk
        hold = 1
    return {"entry": round(entry, 2), "stop": round(entry - risk, 2), "target": round(target, 2),
            "rr": round((target - entry) / risk, 2), "hold_days": hold}


def score(x: dict, keys: list[str], rs_rank: float, sent: float | None, events: list[str], gov: list[str],
          weights: dict, mode: str) -> tuple[float, list[str]]:
    val = 100 * (0.35 * min(len(keys), 2) / 2 + 0.25 * min(max((x["rel_vol"] - 1) / 3, 0), 1)
                 + 0.20 * rs_rank + 0.10 * min(max(x["close_in_range"], 0), 1)
                 + 0.10 * (min(max(0.5 + sent, 0), 1) if sent is not None else 0.5))
    flags = []
    if events:
        val -= 15
        flags.append("event risk: " + "; ".join(events))
    if gov:
        val -= 15
        flags.append("governance: " + ", ".join(gov))
    if sent is not None and sent < -0.2:
        val -= 10
        flags.append(f"negative news flow ({sent:+.2f})")
    if x.get("upper_circuit") and x["ltp"] >= float(x["upper_circuit"]) * 0.995:
        val -= 30
        flags.append("at the upper circuit: you may not get a fill")
    prefix = "intraday" if mode == "intraday" else "btst"
    w = [weights[f"{prefix}:{k}"] for k in keys if f"{prefix}:{k}" in weights]
    if w:
        val *= min(max(max(w) ** 0.5, 0.6), 1.5)
    return round(val, 1), flags


# ------------------------------------------------------------------ shorts (intraday only)
SHORT_MIN_VALUE_CR = float(os.getenv("SHORT_MIN_VALUE_CR", "25"))
SHORT_TOP_N = int(os.getenv("SHORT_TOP_N", "5"))
SHORTS = {
    "prev_low_break": ("Breaking yesterday's low", lambda x: x["ltp"] < x["prev_low"] and x["ltp"] <= x["low"] * 1.003
                       and x["ltp"] < x["vwap"] and x["rel_vol"] >= 1.5,
                       "trading below yesterday's low ({prev_low:.2f}) on {rel_vol:.1f}x early volume"),
    "gap_down_go": ("Gap down and falling", lambda x: x["gap_pct"] <= -1 and x["ltp"] < x["open"] and x["ltp"] <= x["low"] * 1.005
                    and x["ltp"] < x["vwap"] and x["rel_vol"] >= 2,
                    "opened {gap_pct:+.1f}% lower and is holding near the low below VWAP on {rel_vol:.1f}x volume"),
    "gap_up_fade": ("Failed gap up", lambda x: x["gap_pct"] >= 1 and x["ltp"] < x["prev_close"] and x["ltp"] < x["vwap"],
                    "opened {gap_pct:+.1f}% higher but is now below yesterday's close and VWAP"),
    "vwap_selling": ("Heavy selling below VWAP", lambda x: x["ltp"] < x["vwap"] * 0.995 and x["chg_pct"] <= -1.5
                     and x["rel_vol"] >= 2 and x["close_in_range"] <= 0.25,
                     "down {chg_pct:+.1f}% in the bottom quarter of today's range, below VWAP, {rel_vol:.1f}x volume"),
}


def short_plan(x: dict) -> dict:
    entry, atr = float(x["ltp"]), max(float(x["atr"]), float(x["ltp"]) * 0.005)
    stop = min(max(float(x["high"]), float(x["vwap"])), entry + 0.5 * atr, entry * 1.015)
    risk = max(stop - entry, entry * 0.003)
    target = entry - 2 * risk
    return {"entry": round(entry, 2), "stop": round(entry + risk, 2), "target": round(target, 2),
            "rr": round((entry - target) / risk, 2), "hold_days": 0, "side": "SELL"}


def short_score(x: dict, keys: list[str], rs_rank: float, sent: float | None, weights: dict) -> tuple[float, list[str]]:
    """Mirror of score(): weak relative strength, close near the day's low and soft news help a short."""
    val = 100 * (0.35 * min(len(keys), 2) / 2 + 0.25 * min(max((x["rel_vol"] - 1) / 3, 0), 1)
                 + 0.20 * (1 - rs_rank) + 0.10 * min(max(1 - x["close_in_range"], 0), 1)
                 + 0.10 * (min(max(0.5 - sent, 0), 1) if sent is not None else 0.5))
    flags = ["intraday short (MIS): needs 'Allow short selling' on your account; bought back by 15:15"]
    if sent is not None and sent > 0.2:
        val -= 10
        flags.append(f"positive news flow ({sent:+.2f}): squeeze risk")
    w = [weights[f"ishort:{k}"] for k in keys if f"ishort:{k}" in weights]
    if w:
        val *= min(max(max(w) ** 0.5, 0.6), 1.5)
    return round(val, 1), flags


def market_weak(kite=None, bench: pd.DataFrame | None = None, today: dt.date | None = None) -> tuple[bool, str]:
    """Shorts only on weak days: NIFTY below its 200-day average, or trading below today's open and yesterday's close."""
    why = []
    try:
        if bench is None:
            from .kite.sync import candles
            bench = candles(settings.BENCHMARK)
        b = bench.sort_values("date")
        if today is not None:
            b = b[pd.to_datetime(b.date).dt.date < today]
        if len(b) >= 200 and float(b.close.iat[-1]) < float(b.close.tail(200).mean()):
            why.append("NIFTY below its 200-day average")
    except Exception:
        pass
    if kite is not None:
        key = f"NSE:{settings.BENCHMARK}"
        try:
            q = kite.quote([key]).get(key, {})
            o = q.get("ohlc") or {}
            if q.get("last_price") and o.get("open") and o.get("close") and \
                    q["last_price"] < o["open"] and q["last_price"] < o["close"]:
                why.append("NIFTY below today's open and yesterday's close")
        except Exception:
            pass
    return bool(why), " and ".join(why) or "market not weak (NIFTY above its 200-day average and holding up today)"


_FNO: dict = {}


def fno_symbols(kite=None) -> set[str]:
    """Stocks with F&O contracts (tight spreads, enough lenders for intraday shorts). Empty when unknown."""
    today = dt.date.today()
    if _FNO.get("day") == today:
        return _FNO["syms"]
    syms: set[str] = set()
    if kite is not None:
        try:
            syms = {i["name"] for i in kite.instruments("NFO") if i.get("segment") == "NFO-FUT" and i.get("name")}
        except Exception as e:
            log.info("F&O list unavailable: %s", e)
    _FNO.update(day=today, syms=syms)
    return syms


def build_shorts(feats: list[dict], rs: pd.Series, sents: dict, events: dict, gov: dict, weights: dict,
                 sizing: tuple, fno: set[str] | None = None, top_n: int = SHORT_TOP_N,
                 chartink: dict[str, list[str]] | None = None, slot: str = "open", at: str = "") -> list[dict]:
    """chartink: {symbol: [scan names]} from today's "DS ..." alerts; each scan counts as a short setup (the
    weak-market, liquidity, circuit and results rules still apply)."""
    from .chartink import setup_key
    from .trading import size_position
    equity, risk_pct, max_value, _held = sizing
    out = []
    for x in feats:
        sym = x["symbol"]
        if x["value_cr"] < SHORT_MIN_VALUE_CR or (fno and sym not in fno):
            continue
        if events.get(sym) or gov.get(sym):
            continue                                    # results / board meeting / governance: gap risk both ways
        if x.get("upper_circuit") and x["ltp"] >= float(x["upper_circuit"]) * 0.97:
            continue
        hits = _hits(x, SHORTS if slot == "open" else {**SHORTS, **LATE_SHORTS})
        for scan in (chartink or {}).get(sym, []):
            hits.append((setup_key(scan), f"Chartink alert: {scan}"))
        hits = _slotted(hits, slot)
        if not hits:
            continue
        keys = [k for k, _ in hits]
        val, flags = short_score(x, keys, float(rs[sym]), sents.get(sym), weights)
        if val < MIN_SCORE:
            continue
        pl = short_plan(x)
        qty = size_position(equity, risk_pct / 2, pl["entry"], pl["stop"], max_value) if equity else 0
        facts = scanner.clean({k: x[k] for k in ("ltp", "open", "high", "low", "prev_close", "vwap", "chg_pct", "gap_pct",
                                                 "rel_vol", "close_in_range", "prev_high", "prev_low", "high20", "sma20",
                                                 "sma50", "atr_pct", "ret_3m", "value_cr")})
        facts.update(side="SELL", slot=slot, at=at)
        reasons = [why for _, why in hits] + [f"3-month weakness: bottom {max(1, round(rs[sym] * 100))}% of the scan"]
        if slot != "open":
            reasons.append(f"picked at {at} ({slot} slot)")
        out.append({"symbol": sym, "horizon": "ishort", "score": val, "close": x["ltp"], **pl, "qty": int(qty),
                    "p_up": None, "exp_pct": None, "sent": sents.get(sym), "setups": keys,
                    "reasons": reasons, "flags": flags, "facts": facts, "llm": {}})
    return sorted(out, key=lambda r: r["score"], reverse=True)[:top_n]


# ------------------------------------------------------------------ run
PROMPT = """{mode_text} candidate: {symbol} (NSE) at {time} IST, last price {ltp}.
Today: open {open}, high {high}, low {low}, VWAP {vwap:.2f}, change {chg_pct:+.1f}% vs yesterday's close {prev_close},
gap at the open {gap_pct:+.1f}%, volume {rel_vol:.1f}x normal for this time of day, price in the top {top:.0f}% of today's range.
Context: yesterday's high {prev_high}, 20-day high {high20:.2f}, 20/50-day averages {sma20:.1f}/{sma50:.1f},
daily ATR {atr_pct:.1f}%, 3-month return {ret_3m:+.1%}.
Setups: {setups}
Plan: entry {entry}, stop {stop} ({risk_pct:.1f}% risk), target {target}, reward:risk {rr}, {exit_text}.
Known risks: {flags}
Recent headlines and filings:
{items}

Reply: {{"verdict": "take" | "watch" | "avoid", "conviction": 1-5, "p_up": probability the target is hit before the stop,
"thesis": "<= 40 words", "risks": ["...", "..."], "plan_ok": true | false, "plan_note": "<= 25 words"}}"""


def ai_review(recs: list[dict], mode: str, now: dt.datetime) -> None:
    provs = recommend.providers()
    if not provs or not recs:
        return
    from .daily import headlines_for
    items = headlines_for([r["symbol"] for r in recs], days=3)
    for prov in provs:
        for rec in recs:
            x = rec["facts"]
            try:
                out = prov.complete_json(recommend.SYSTEM, PROMPT.format(
                    mode_text={"intraday": "Intraday (MIS) day trade",
                               "ishort": "Intraday SHORT (MIS: sell first, buy back by 15:15; target is BELOW entry)"}
                    .get(mode, "Buy today, sell tomorrow (BTST, delivery)"),
                    time=now.astimezone(IST).strftime("%H:%M"), top=(1 - x["close_in_range"]) * 100,
                    setups="; ".join(rec["reasons"][:3]), risk_pct=abs(rec["entry"] - rec["stop"]) / rec["entry"] * 100,
                    exit_text="exit by 15:15 today" if mode in ("intraday", "ishort") else "sell tomorrow",
                    flags="; ".join(rec["flags"]) or "none found",
                    items="\n".join(f"- {i}" for i in items.get(rec["symbol"], [])[:8]) or "- none",
                    symbol=rec["symbol"], **{k: rec[k] for k in ("entry", "stop", "target", "rr")}, **x), max_tokens=400)
                v = str(out.get("verdict", "watch")).lower()
                rec["llm"][prov.id] = {"verdict": v if v in ("take", "watch", "avoid") else "watch",
                                       "conviction": int(min(max(float(out.get("conviction", 2)), 1), 5)),
                                       "p_up": float(min(max(float(out.get("p_up", 0.5)), 0.02), 0.98)),
                                       "thesis": str(out.get("thesis", ""))[:400],
                                       "risks": [str(r)[:140] for r in out.get("risks", [])][:4],
                                       "plan_ok": bool(out.get("plan_ok", True)),
                                       "plan_note": str(out.get("plan_note", ""))[:200]}
            except Exception as e:
                log.warning("%s review failed for %s: %s", prov.id, rec["symbol"], e)


def _trim(chartink: dict[str, list[str]] | None, scores: dict[str, float]) -> dict[str, list[str]] | None:
    """A scan named '... top4' keeps only its 4 stocks with the best Kamao score (stocks that didn't qualify at
    all rank last); the rest lose that scan as a setup (they can still qualify on their own setups)."""
    from .chartink import top_n as cap
    if not chartink:
        return chartink
    keep: dict[str, set[str]] = {}
    for scan in {sc for names in chartink.values() for sc in names}:
        n = cap(scan)
        if n:
            syms = sorted((s for s, names in chartink.items() if scan in names),
                          key=lambda s: (-scores.get(s, float("-inf")), s))
            keep[scan] = set(syms[:n])
    return {s: [sc for sc in names if sc not in keep or s in keep[sc]] for s, names in chartink.items()}


def build(quotes: pd.DataFrame, daily: dict[str, pd.DataFrame], mode: str, now: dt.datetime,
          sents: dict, events: dict, gov: dict, weights: dict, sizing: tuple, top_n: int = TOP_N,
          chartink: dict[str, list[str]] | None = None, shorts: dict | None = None) -> list[dict]:
    """chartink: {symbol: [scan names]} from today's Chartink alerts for this mode; each scan counts as a setup.
    shorts: for the day-trade scan, {"weak": bool, "fno": set} -> the short list is written into shorts["recs"].
    A scan with a 'topN' cap (chartink.top_n) is first scored in full, then only its N best stocks keep it."""
    from .chartink import top_n as cap
    args = (quotes, daily, mode, now, sents, events, gov, weights, sizing)
    ck_short = (shorts or {}).get("chartink")
    if any(cap(sc) for d in (chartink or {}, ck_short or {}) for names in d.values() for sc in names):
        probe = {**shorts, "short_top_n": 10 ** 6} if shorts is not None else None
        first = _build(*args, top_n=10 ** 6, chartink=chartink, shorts=probe)
        chartink = _trim(chartink, {r["symbol"]: r["score"] for r in first})
        if shorts is not None and ck_short:
            trimmed = {**shorts, "chartink": _trim(ck_short, {r["symbol"]: r["score"] for r in probe.get("recs", [])})}
            out = _build(*args, top_n=top_n, chartink=chartink, shorts=trimmed)
            shorts["recs"] = trimmed.get("recs", [])           # the caller reads the short list from its own dict
            return out
    return _build(*args, top_n=top_n, chartink=chartink, shorts=shorts)


def _build(quotes: pd.DataFrame, daily: dict[str, pd.DataFrame], mode: str, now: dt.datetime,
           sents: dict, events: dict, gov: dict, weights: dict, sizing: tuple, top_n: int = TOP_N,
           chartink: dict[str, list[str]] | None = None, shorts: dict | None = None) -> list[dict]:
    from .chartink import setup_key
    from .trading import size_position
    slot = slot_of(now) if mode == "intraday" else "open"
    at = now.astimezone(IST).strftime("%H:%M")
    setups = (INTRADAY if slot == "open" else {**INTRADAY, **LATE}) if mode == "intraday" else BTST
    frac = session_fraction(now)
    feats = []
    for q in quotes.to_dict("records"):
        px = daily.get(q["symbol"])
        if px is None:
            continue
        x = features(q, px, frac, now.astimezone(IST).date())
        if x:
            feats.append(x)
    if not feats:
        return []
    rs = pd.Series({x["symbol"]: x["ret_3m"] for x in feats}).rank(pct=True)
    if shorts is not None:
        shorts["recs"] = build_shorts(feats, rs, sents, events, gov, weights, sizing, shorts.get("fno"),
                                      top_n=shorts.get("short_top_n", SHORT_TOP_N),
                                      chartink=shorts.get("chartink"), slot=slot, at=at) if shorts.get("weak") else []
    equity, risk_pct, max_value, held = sizing
    from . import safety
    rows = {q["symbol"]: q for q in quotes.to_dict("records")}
    today = now.astimezone(IST).date()
    from . import crowding
    live = [x["symbol"] for x in feats if x["symbol"] in (chartink or {}) or _hits(x, setups)]
    before = {s: daily[s][pd.to_datetime(daily[s].date).dt.date < today] for s in live}
    traps = crowding.check(live, today, before)
    out = []
    for x in feats:
        hits = _hits(x, setups)
        for scan in (chartink or {}).get(x["symbol"], []):
            hits.append((setup_key(scan), f"Chartink alert: {scan}"))
        hits = _slotted(hits, slot)
        if not hits:
            continue
        px = daily[x["symbol"]]
        why = safety.problems(px[pd.to_datetime(px.date).dt.date < today], rows[x["symbol"]])
        if why:
            log.info("%s left out: %s", x["symbol"], why[0])
            continue
        trap = traps.get(x["symbol"])
        if trap and trap.blocked:
            log.info("%s left out as a possible trap (%d): %s", x["symbol"], trap.score, "; ".join(trap.why))
            continue
        keys = [k for k, _ in hits]
        val, flags = score(x, keys, float(rs[x["symbol"]]), sents.get(x["symbol"]), events.get(x["symbol"], []),
                           gov.get(x["symbol"], []), weights, mode)
        if val < MIN_SCORE:
            continue
        pl = plan(x, mode)
        if mode == "intraday":
            flags.append("intraday (MIS): needs 'Allow intraday' on your account; exit by 15:15")
        elif x["symbol"] in held:
            flags.append("you already hold this")
        qty = size_position(equity, risk_pct, pl["entry"], pl["stop"], max_value) if equity else 0
        facts = scanner.clean({k: x[k] for k in ("ltp", "open", "high", "low", "prev_close", "vwap", "chg_pct", "gap_pct",
                                                 "rel_vol", "close_in_range", "prev_high", "high20", "sma20", "sma50",
                                                 "atr_pct", "ret_3m", "value_cr")})
        reasons = [why for _, why in hits] + [f"3-month strength: top {max(1, round((1 - rs[x['symbol']]) * 100))}% of the scan"]
        if mode == "intraday":
            facts.update(slot=slot, at=at)
            if slot != "open":
                reasons.append(f"picked at {at} ({slot} slot)")
        out.append({"symbol": x["symbol"], "horizon": mode, "score": val, "close": x["ltp"], **pl, "qty": int(qty),
                    "p_up": None, "exp_pct": None, "sent": sents.get(x["symbol"]), "setups": keys,
                    "reasons": reasons, "flags": flags, "facts": facts, "llm": {}})
    return sorted(out, key=lambda r: r["score"], reverse=True)[:top_n]


def run(mode: str, kite=None, now: dt.datetime | None = None, use_llm: bool = True,
        quotes: pd.DataFrame | None = None, daily: dict | None = None, weak_market: bool | None = None,
        rolling: bool = False) -> dict:
    """mode: 'intraday' (09:25; rolling=True every 10 minutes after that) or 'btst' (15:00).
    Day-trade runs after the first one of the day ADD new stocks to today's lists (earlier picks, positions and
    decisions keep their rows); a rolling run adds at most ROLLING_TOP_N new longs and shorts."""
    assert mode in ("intraday", "btst")
    now = now or dt.datetime.now(dt.timezone.utc)
    t = now.astimezone(IST)
    try:
        from .chartink import flagged
        ck = flagged(mode, day=t.date())
        ck_short = flagged("ishort", day=t.date()) if mode == "intraday" else {}
    except Exception:
        ck, ck_short = {}, {}
    if quotes is None:
        if t.weekday() >= 5 or not (OPEN <= t.time() <= CLOSE):
            raise MarketClosed("the market isn't open right now")
        if kite is None:
            from .kite.client import get_client
            kite = get_client()                         # NotLoggedIn -> shown on the page
        universe = scanner.saved_universe()
        if not universe:
            universe = scanner.build_universe(kite)
        if not universe and not ck and not ck_short:
            raise NoQuotes("No liquid stocks passed the filters (price and traded value) - nothing to scan today")
        extra = [s for s in {**ck, **ck_short} if s not in set(universe)]
        if extra:
            _top_up_history(kite, extra[:MAX_CHARTINK_EXTRA])
        quotes = live_quotes(kite, universe + extra[:MAX_CHARTINK_EXTRA])
        if not quotes.empty and quotes.ts.notna().any():
            last = pd.to_datetime(quotes.ts.dropna()).max()
            if last.date() != t.date():
                raise MarketClosed(f"no trades today yet (last quote {last:%d %b %H:%M}); maybe a market holiday")
    if daily is None:
        daily = scanner.load_prices(quotes.symbol.tolist())
    try:
        from .daily import _admin_sizing
        sizing = _admin_sizing()
    except Exception:
        sizing = (0.0, 1.0, 1e9, set())
    if rolling and t.time() > ROLLING_END:
        raise MarketClosed("rolling scans stop at 14:30 (too little time left before the 15:15 exit)")
    sh = None
    if mode == "intraday":
        weak, why = market_weak(kite, today=t.date()) if weak_market is None else (weak_market, "given")
        sh = {"weak": weak, "why": why, "fno": fno_symbols(kite), "chartink": ck_short}
    recs = build(quotes, daily, mode, now, recommend.sentiment_map(), recommend.upcoming_events(days=1 if mode == "intraday" else 2),
                 recommend.governance_flags(), bot.arm_weights(), sizing, chartink=ck, shorts=sh)
    shorts = (sh or {}).get("recs", [])
    merge = mode == "intraday"
    if merge:                                          # keep today's earlier picks; only new stocks are added
        have = recommend.today_symbols(t.date(), ("intraday", "ishort"))
        cap = ROLLING_TOP_N if rolling else TOP_N
        recs = [r for r in recs if r["symbol"] not in have][:cap]
        shorts = [r for r in shorts if r["symbol"] not in have and r["symbol"] not in {x["symbol"] for x in recs}]
        shorts = shorts[:ROLLING_TOP_N if rolling else SHORT_TOP_N]
    if use_llm:
        ai_review(recs, mode, now)
        ai_review(shorts, "ishort", now)
    recommend.save(t.date(), {mode: recs, **({"ishort": shorts} if sh is not None else {})}, merge=merge)
    out = {"mode": mode, "at": t.strftime("%H:%M"), "slot": slot_of(t), "scanned": len(quotes),
           "picks": [r["symbol"] for r in recs],
           "chartink": sorted(ck)}
    if sh is not None:
        out["shorts"] = [r["symbol"] for r in shorts]
        out["chartink_shorts"] = sorted(ck_short)
        out["shorts_note"] = sh["why"]
    return out


MAX_CHARTINK_EXTRA = 40


def _top_up_history(kite, symbols: list[str]) -> None:
    """Chartink can flag stocks outside the liquid universe; fetch their daily candles so they can be judged."""
    from .kite import sync
    for sym in symbols:
        try:
            sync.sync_history(kite, sym, "day")
        except Exception as e:                       # unknown symbol, rate limit: skip that one
            log.info("no daily history for Chartink stock %s: %s", sym, e)
