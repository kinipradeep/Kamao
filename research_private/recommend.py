"""Daily stock recommendations for your own trading: a short-term list (about 2 weeks) and a long-term
list (about 6 months), each with entry, stop, target, reward:risk and a suggested quantity.

Pipeline (python -m research_private.kite recommend, or "Run now" on the Recommendations page):
  1. scanner     liquid NSE universe from Kite, candles topped up, Chartink-style setups, plus your
                 Screener / Chartink lists                                       -> candidates
  2. evidence    forecast engine (P(up) 5d / 20d, expected move, 80% range), relative strength,
                 volume, fundamentals (Screener export or daily capture), news sentiment, upcoming
                 results / board meetings, governance filings
  3. score       short = setups 35% + forecast 25% + relative strength 20% + volume 10% + news 10%
                 long  = fundamentals 35% + trend 30% + relative strength 20% + forecast 15%
                 minus penalties (results within 5 days, governance filings, negative news, very
                 volatile), times what the learning loop has learned about each setup
     A stock that fails the safety check (safety.py: recent circuit locks, crashes, thin trading, over-stretched)
     is left out before scoring, whatever list or scan it came from. The long list takes only stocks whose
     fundamentals are complete and pass every minimum (kindex.fundamental_gate); the short list drops stocks with a
     known severe weakness. A possible trap (crowding.py, 50+) is left out too, and 25+ is a warning. A setup whose own backtest failed costs 15 points and is labelled.
  4. plan        short: stop under the 10-day swing low or 1.5 ATR (max 8% risk), target 2R
                 long:  stop under the 150-day average or 3 ATR (max 20% risk), target 3R or the
                        52-week high, whichever is further
  5. AI review   the top names go to your configured models (Anthropic / Gemini / OpenAI) with the
                 numbers above and recent headlines/filings: take / watch / avoid, conviction,
                 thesis, risks and whether the plan makes sense. Their probabilities are logged and
                 scored live like every other forecast.
  6. learning    every recommendation becomes a scored trade idea, taken or not, so each setup earns
                 or loses weight from real outcomes (R-multiples) and the AI writes post-mortems.
Nothing is ordered automatically: you pick, you size, you confirm.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
import os
import pandas as pd
from sqlalchemy import delete, select
from . import bot, llm, scanner
from .kite import settings

log = logging.getLogger("recommend")
TOP_N = int(os.getenv("RECO_TOP_N", "10"))
MIN_SCORE = float(os.getenv("RECO_MIN_SCORE", "45"))
HOLD = {"short": 10, "long": 120}           # trading days before a time exit
FC_H = {"short": 5, "long": 20}             # forecast horizon used for each list


# ------------------------------------------------------------------ evidence
def fundamentals_map(symbols) -> dict[str, float]:
    """0-100 per symbol. Two views, averaged when both exist:
      * the company's own exchange filings (results + annual-report XBRL: ROE, ROCE, debt, cash conversion,
        growth, latest quarter vs a year ago) overlaid on the browser-capture ratios (P/E, promoter holding)
      * the Graham/Piotroski/Buffett composite from a Screener export, if you dropped one in"""
    from .browser_capture import latest_day
    from .data import fundamentals as screener
    from .exchange_fundamentals import for_symbols
    from .review import fundamental_from_capture, merged_fundamentals
    from .scoring.scores import scorecard
    caps = {sym: d for _src, sym, d in latest_day().get("rows", []) if sym}
    exch = for_symbols(symbols)
    out = {}
    for sym in symbols:
        views = []
        score, _ = fundamental_from_capture(merged_fundamentals(caps.get(sym), exch.get(sym)))
        if score is not None:
            views.append(float(score))
        try:
            df = screener.load(sym)
            if df is not None:
                views.append(float(scorecard(df)["composite_value_score"]))
        except Exception:
            pass
        if views:
            out[sym] = sum(views) / len(views)
    return out


def lists_map(days: int = 7) -> dict[str, set[str]]:
    """Your Screener / Chartink screens from the last week: {screen name: symbols}."""
    from .kite.store import BrowserCapture, Session, init_db
    init_db()
    since = dt.date.today() - dt.timedelta(days=days)
    out: dict[str, set[str]] = {}
    with Session() as s:
        for r in s.scalars(select(BrowserCapture).where(BrowserCapture.captured_on >= since,
                                                        BrowserCapture.source.like("screen:%"))):
            if (r.data or {}).get("mode") in ("intraday", "ishort"):
                continue                                   # day-trade alerts are for that morning only
            out.setdefault(r.source.split(":", 1)[1], set()).update(r.data.get("symbols", []))
    return out


def upcoming_events(days: int = 7) -> dict[str, list[str]]:
    """Results / board meetings / AGMs in the next `days` from the filings database."""
    try:
        from invplat.db import Company, Event, Session as PubSession
        today = dt.date.today()
        with PubSession() as s:
            rows = s.execute(select(Company.nse_symbol, Event.kind, Event.event_date)
                             .join(Company, Company.isin == Event.isin)
                             .where(Event.event_date >= today, Event.event_date <= today + dt.timedelta(days=days))).all()
    except Exception as e:
        log.info("events unavailable: %s", e)
        return {}
    out: dict[str, list[str]] = {}
    for sym, kind, d in rows:
        if sym:
            out.setdefault(sym, []).append(f"{kind.replace('_', ' ')} on {d:%d %b}")
    return out


def governance_flags(days: int = 180) -> dict[str, list[str]]:
    try:
        from .daily import events_frame
        ev = events_frame()
    except Exception:
        return {}
    if ev.empty:
        return {}
    ev = ev[pd.to_datetime(ev.filed_at, utc=True) >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)]
    ev = ev[ev.kind.isin(["auditor", "pledge", "kmp_exit"])]
    return {sym: sorted({k.replace("_", " ") + " filing" for k in g.kind}) for sym, g in ev.groupby("symbol")}


def sentiment_map() -> dict[str, float]:
    try:
        from . import sentiment
        df = sentiment.latest()
        return {r.symbol: float(r.sent) for r in df.itertuples()}
    except Exception:
        return {}


def forecasts(prices: dict[str, pd.DataFrame], bench: pd.DataFrame | None, candidates: list[str]) -> pd.DataFrame | None:
    """Forecast engine over the candidates (trained on them plus the most liquid names for breadth)."""
    if bench is None or len(prices) < 8:
        return None
    try:
        from . import sentiment
        from .daily import events_frame
        from .predict import v2
        train = list(dict.fromkeys(candidates + list(prices)))[:300]
        sub = {k: prices[k] for k in train if k in prices}
        try:
            sent, ev = sentiment.daily(), events_frame()
        except Exception:
            sent, ev = None, None
        return v2.run(sub, bench, sent, ev, (5, 20))["predictions"]
    except Exception as e:
        log.warning("forecast engine skipped: %s", e)
        return None


# ------------------------------------------------------------------ plans and scores
def plan(x: dict, horizon: str) -> dict:
    close, atr = x["close"], max(x["atr"], x["close"] * 0.005)
    if horizon == "short":
        stop = max(min(x["low10"], close - 1.5 * atr), close * 0.92)
        risk = max(close - stop, atr * 0.5)
        stop = close - risk
        target = close + 2 * risk
    else:
        stop = max(min(x["sma150"] * 0.97, close - 3 * atr), close * 0.80)
        risk = max(close - stop, atr)
        stop = close - risk
        target = max(close + 3 * risk, x["hi52"] if x["hi52"] > close * 1.05 else 0)
    return {"entry": round(close, 2), "stop": round(stop, 2), "target": round(target, 2),
            "rr": round((target - close) / risk, 2), "hold_days": HOLD[horizon]}


def _clip(v, lo=0.0, hi=1.0):
    return float(min(max(v, lo), hi))


def _fc(fc_row: dict | None, h: int):
    if not fc_row:
        return None, None
    p, e = fc_row.get(f"p_up_{h}d"), fc_row.get(f"exp_pct_{h}d")
    return (None if p is None or pd.isna(p) else float(p)), (None if e is None or pd.isna(e) else float(e))


def score(row: dict, horizon: str, fc_row: dict | None, sent: float | None, events: list[str],
          gov: list[str], weights: dict[str, float]) -> tuple[float, list[str], list[str]]:
    p, exp = _fc(fc_row, FC_H[horizon])
    s_fc = _clip((p - 0.45) / 0.25) if p is not None else 0.5
    s_sent = _clip(0.5 + sent) if sent is not None else 0.5
    reasons, flags = [], []
    if horizon == "short":
        n = len(row["short_setups"])
        val = 0.35 * min(n, 2) / 2 + 0.25 * s_fc + 0.20 * row["rs_rank_3m"] + \
            0.10 * _clip((row["vol_ratio"] - 1) / 1.5) + 0.10 * s_sent
        keys = row["short_setups"]
    else:
        fund = row.get("fund_score")
        s_fund = fund / 100 if fund is not None else 0.5
        if fund is None:
            flags.append("no fundamentals data yet (add a Screener export or the daily capture)")
        stage2 = "stage2_trend" in row["long_setups"]
        s_trend = 1.0 if stage2 else 0.6 if row["close"] > row["sma200"] and row["sma200_slope"] > 0 else 0.2
        val = 0.35 * s_fund + 0.30 * s_trend + 0.20 * row["rs_rank_6m"] + 0.15 * s_fc
        keys = row["long_setups"]
    val *= 100
    reasons += [n for n in row["setup_notes"] if scanner.SETUP_BY_KEY[_key_of(n)].horizon == horizon]
    if row["lists"]:
        val += 5
        reasons.append("in your list(s): " + ", ".join(row["lists"]))
    if p is not None:
        reasons.append(f"forecast {FC_H[horizon]}d: P(up) {p:.0%}, median {exp:+.1f}%")
    reasons.append(f"relative strength: top {max(1, round((1 - row['rs_rank_3m' if horizon == 'short' else 'rs_rank_6m']) * 100))}% "
                   f"of the scanned market ({row['rs_3m' if horizon == 'short' else 'rs_6m']:+.0%} vs NIFTY)")
    if sent is not None and abs(sent) >= 0.1:
        reasons.append(f"news sentiment {sent:+.2f}")
    if horizon == "short" and events:
        val -= 10
        flags.append("event risk: " + "; ".join(events))
    if gov:
        val -= 15 if horizon == "short" else 20
        flags.append("governance: " + ", ".join(gov))
    if sent is not None and sent < -0.2:
        val -= 10
        flags.append(f"negative news flow ({sent:+.2f})")
    if horizon == "short" and row["atr_pct"] > 6:
        val -= 5
        flags.append(f"very volatile (daily range {row['atr_pct']:.1f}%)")
    w = [weights.get(f"scan:{k}") for k in keys if weights.get(f"scan:{k}")]
    if w:
        m = _clip(math.sqrt(max(w)), 0.6, 1.5)
        val *= m
        if abs(m - 1) > 0.05:
            reasons.append(f"learning: this setup has {'worked' if m > 1 else 'underperformed'} recently (x{m:.2f})")
    return round(val, 1), reasons, flags


def _key_of(note: str) -> str:
    label = note.split(":", 1)[0]
    return next(s.key for s in scanner.SETUPS if s.label == label)


# ------------------------------------------------------------------ AI review
SYSTEM = ("You are a disciplined, sceptical equity trader reviewing Indian (NSE) stock setups for a private "
          "investor. Use only the facts given; do not invent prices, news or numbers. Most setups fail; say "
          "'avoid' or 'watch' freely. Return JSON only.")
PROMPT = """{horizon_text} candidate: {symbol} (NSE), close {close} on {date}.
Setups: {setups}
Trade plan: entry {entry}, stop {stop} ({risk_pct:.1f}% risk), target {target}, reward:risk {rr}, hold up to {hold_days} trading days.
Technicals: 50/150/200-day averages {sma50:.1f} / {sma150:.1f} / {sma200:.1f}; RSI(14) {rsi14:.0f}; ATR {atr_pct:.1f}% of price;
volume today {vol_ratio:.1f}x the 20-day average; 52-week range {lo52:.1f} to {hi52:.1f}; returns 1m {ret_1m:+.1%}, 3m {ret_3m:+.1%}, 6m {ret_6m:+.1%};
vs NIFTY 3m {rs_3m:+.1%}, 6m {rs_6m:+.1%}.
Model forecast: {forecast}. Fundamentals score: {fund}. News sentiment: {sent}.
Known risks: {flags}
Recent headlines and filings (newest first):
{items}
Lessons from our past trades:
{lessons}

Reply: {{"verdict": "take" | "watch" | "avoid", "conviction": 1-5, "p_up": probability the price is higher after {fc_h} trading days,
"thesis": "<= 45 words", "risks": ["...", "..."], "plan_ok": true | false, "plan_note": "<= 25 words on entry/stop/target"}}"""


def review(provider: llm.Provider, rec: dict, items: list[str], lessons: list[str]) -> dict | None:
    x = rec["facts"]
    try:
        out = provider.complete_json(SYSTEM, PROMPT.format(
            horizon_text="Short-term swing (days to 2 weeks)" if rec["horizon"] == "short" else "Long-term position (months)",
            symbol=rec["symbol"], setups="; ".join(rec["reasons"][:4]) or "your list only", fc_h=FC_H[rec["horizon"]],
            risk_pct=(rec["entry"] - rec["stop"]) / rec["entry"] * 100,
            forecast=(f"P(up) {rec['p_up']:.0%}, median {rec['exp_pct']:+.1f}%" if rec.get("p_up") is not None else "n/a"),
            fund=("n/a" if x.get("fund_score") is None else f"{x['fund_score']:.0f}/100"),
            sent=("n/a" if rec.get("sent") is None else f"{rec['sent']:+.2f}"),
            flags="; ".join(rec["flags"]) or "none found",
            items="\n".join(f"- {i}" for i in items[:10]) or "- none",
            lessons="\n".join(f"- {i}" for i in lessons) or "- none yet",
            **{k: rec[k] for k in ("entry", "stop", "target", "rr", "hold_days")}, **x), max_tokens=500)
        verdict = str(out.get("verdict", "watch")).lower()
        return {"verdict": verdict if verdict in ("take", "watch", "avoid") else "watch",
                "conviction": int(_clip(float(out.get("conviction", 2)), 1, 5)),
                "p_up": float(_clip(float(out.get("p_up", 0.5)), 0.02, 0.98)),
                "thesis": str(out.get("thesis", ""))[:400],
                "risks": [str(r)[:140] for r in out.get("risks", [])][:4],
                "plan_ok": bool(out.get("plan_ok", True)), "plan_note": str(out.get("plan_note", ""))[:200]}
    except Exception as e:
        log.warning("%s review failed for %s: %s", provider.id, rec["symbol"], e)
        return None


# Values a trade plan and score can't do without, and values that are simply neutral when unknown
# (e.g. the 200-day trend of a stock listed less than ~11 months ago).
ESSENTIAL = ("close", "atr", "atr_pct", "low10", "sma50", "sma150", "sma200", "hi52", "lo52", "rsi14",
             "vol_ratio", "rs_rank_3m", "rs_rank_6m")
NEUTRAL_IF_MISSING = ("sma200_slope", "rs_3m", "rs_6m", "ret_1m", "ret_3m", "ret_6m", "value_cr")


# ------------------------------------------------------------------ run
LAB_OF = {"breakout_volume": "swing_breakout", "oversold_in_uptrend": "swing_pullback"}


def failed_setups() -> set[str]:
    """Setups whose latest backtest lost money out of sample."""
    try:
        from . import lab
        got = lab.latest()
        return {k for k, name in LAB_OF.items() if name in got
                and not (got[name].metrics or {}).get("basic", got[name].passed)}
    except Exception as e:
        log.info("lab results unavailable: %s", e)
        return set()


def fundamentals_gate(symbols: list[str], today: dt.date) -> dict[str, tuple[str, str]]:
    """{symbol: ("pass" | "fail" | "no data" | "severe", why)} with the index's minimums."""
    from . import kindex
    conf = kindex.cfg()
    fund = kindex.load_fundamentals(symbols, today)
    facts = kindex.company_facts(symbols)
    sectors = facts.industry.map(kindex.sector_of) if "industry" in facts else pd.Series(dtype=str)
    out = kindex.fundamental_gate(symbols, fund, sectors, conf)
    for sym in symbols:
        f, bad = fund.get(sym) or {}, []
        lender = sectors.get(sym) == "Financials"
        num = lambda k: f[k] if kindex._have(f.get(k)) else None
        if num("roe") is not None and f["roe"] < 0 or (f.get("loss_years") or 0) >= 2:
            bad.append("loss-making")
        if not lender and num("debt_to_equity") is not None and (f["debt_to_equity"] > 2 or f["debt_to_equity"] < 0):
            bad.append(f"debt/equity {f['debt_to_equity']:.1f}")
        if num("pledged_pct") is not None and f["pledged_pct"] > conf["max_pledge"]:
            bad.append(f"promoter pledge {f['pledged_pct']:.0f}%")
        if bad and not f.get("conflict"):
            out[sym] = ("severe", ", ".join(bad))
    return out


def build(table: pd.DataFrame, fc: pd.DataFrame | None, sents: dict, events: dict, gov: dict,
          weights: dict, equity: float, risk_pct: float, max_value: float, held: set[str], top_n: int = TOP_N,
          gate: dict[str, tuple[str, str]] | None = None, failed: set[str] | None = None) -> dict:
    """gate: fundamentals result per stock (None: not checked). failed: setups that lost money in their backtest."""
    from .trading import size_position
    fcm = {r["symbol"]: r for r in fc.to_dict("records")} if fc is not None and not fc.empty else {}
    lists = {"short": [], "long": []}
    for row in table.to_dict("records"):
        row = scanner.clean(row)                      # NaN (e.g. no fundamentals) -> None
        missing = [k for k in ESSENTIAL if row.get(k) is None]
        if missing:                                   # e.g. a very recent listing: can't plan a trade safely
            log.info("%s skipped: no value for %s", row.get("symbol"), ", ".join(missing))
            continue
        for k in NEUTRAL_IF_MISSING:                  # not knowable yet (short history): treat as neutral
            if row.get(k) is None:
                row[k] = 0.0
        for horizon in ("short", "long"):
            keys = row[f"{horizon}_setups"]
            if not keys and not (row["lists"] and (horizon == "short" or row["close"] > row["sma200"])):
                continue
            val, reasons, flags = score(row, horizon, fcm.get(row["symbol"]), sents.get(row["symbol"]),
                                        events.get(row["symbol"], []), gov.get(row["symbol"], []), weights)
            status, why = (gate or {}).get(row["symbol"], ("no data", "missing: everything")) if gate is not None else ("pass", "")
            if status == "severe" or (horizon == "long" and status != "pass"):
                continue
            if status != "pass":
                flags.append(f"fundamentals {status}: {why}")
            bad = [k for k in keys if k in (failed or ())]
            if bad:
                val = round(val - 15, 1)
                flags.append("lost money in its backtest: " + ", ".join(scanner.SETUP_BY_KEY[k].label for k in bad))
            if not math.isfinite(val) or val < MIN_SCORE:
                continue
            pl = plan(row, horizon)
            if row["symbol"] in held:
                flags.append("you already hold this")
            p, e = _fc(fcm.get(row["symbol"]), FC_H[horizon])
            qty = size_position(equity, risk_pct, pl["entry"], pl["stop"], max_value) if equity else 0
            facts = scanner.clean({k: row[k] for k in (
                "date", "close", "sma50", "sma150", "sma200", "rsi14", "atr_pct", "vol_ratio", "lo52", "hi52",
                "ret_1m", "ret_3m", "ret_6m", "rs_3m", "rs_6m", "fund_score", "value_cr")})
            lists[horizon].append({"symbol": row["symbol"], "horizon": horizon, "score": val, "close": row["close"],
                                   **pl, "qty": int(qty), "p_up": p, "exp_pct": e, "sent": sents.get(row["symbol"]),
                                   "setups": keys + [f"list:{n}" for n in row["lists"]],
                                   "reasons": reasons, "flags": flags, "facts": facts, "llm": {}})
    for h in lists:
        lists[h] = sorted(lists[h], key=lambda r: r["score"], reverse=True)[:top_n]
    return lists


def run(use_llm: bool = True, sync: bool = True, use_forecast: bool = True, top_n: int = TOP_N,
        kite=None, prices: dict | None = None, bench: pd.DataFrame | None = None, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    if prices is None:
        if sync and kite is None:
            from .kite.client import NotLoggedIn, get_client
            try:
                kite = get_client()
            except NotLoggedIn as e:
                log.warning("%s; scanning stored candles only", e)
        extra = set(settings.WATCHLIST) | {s for syms in lists_map().values() for s in syms}
        universe = scanner.saved_universe()
        if kite is not None:
            universe = scanner.build_universe(kite)
            scanner.refresh_history(kite, sorted(set(universe) | extra | {settings.BENCHMARK}))
        if not universe:
            from .agent import universe as starter
            universe = starter()
        prices = scanner.load_prices(sorted(set(universe) | extra))
        from .kite.sync import candles
        try:
            bench = candles(settings.BENCHMARK)
        except KeyError:
            bench = None
    try:                                              # learn from every earlier pick first (traded or not)
        from . import track
        track.score_open(use_llm=use_llm)
    except Exception as e:
        log.warning("scoring earlier picks failed: %s", e)
    fund = fundamentals_map(list(prices))
    lists = lists_map()
    try:                                              # your screens built in the app (Screeners page)
        from . import lab, screens
        if any(sc.active for sc in screens.all_screens()):
            lists.update(screens.run_active({sym: lab.frame(px, bench) for sym, px in prices.items()}))
    except Exception as e:
        log.warning("screens skipped: %s", e)
    table = scanner.scan(prices, bench, fund, lists)
    from . import safety
    blocked = {} if table.empty else {sym: why for sym in table.symbol if (why := safety.problems(prices.get(sym)))}
    if blocked:
        log.info("left out as unsafe: %s", "; ".join(f"{k} ({v[0]})" for k, v in sorted(blocked.items())))
        table = table[~table.symbol.isin(blocked)]
    from . import crowding
    traps = crowding.check(table.symbol.tolist(), today, prices) if not table.empty else {}
    if trapped := {sym: [f"possible trap ({t.score}/100)", *t.why] for sym, t in traps.items() if t.blocked}:
        log.info("left out as possible traps: %s", ", ".join(sorted(trapped)))
        blocked |= trapped
        table = table[~table.symbol.isin(trapped)]
    if table.empty:
        save(today, {"short": [], "long": []})
        return {"as_of": str(today), "scanned": len(prices), "candidates": 0, "short": [], "long": [], "blocked": blocked}
    fc = forecasts(prices, bench, table.symbol.tolist()) if use_forecast else None
    from .daily import _admin_sizing
    try:
        equity, risk_pct, max_value, held = _admin_sizing()
    except Exception:
        equity, risk_pct, max_value, held = 0.0, 1.0, 1e9, set()
    gate = fundamentals_gate(table.symbol.tolist(), today)
    out = build(table, fc, sentiment_map(), upcoming_events(), governance_flags(), bot.arm_weights(),
                equity, risk_pct, max_value, held, top_n, gate, failed_setups())
    note_traps(out, traps)
    if use_llm:
        ai_review(out, today)
    if fc is not None and not fc.empty:
        from .predict import tracker
        tracker.log(fc, "quant", today, (5, 20))
    save(today, out)
    return {"as_of": str(today), "scanned": len(prices), "candidates": len(table), "blocked": blocked,
            "fund_pass": sum(g[0] == "pass" for g in gate.values()),
            "short": [r["symbol"] for r in out["short"]], "long": [r["symbol"] for r in out["long"]]}


def note_traps(out: dict, traps: dict) -> None:
    """Every pick keeps its trap score (so the score can be tested on results later); a high one is a warning."""
    from .crowding import WARN
    for r in (r for recs in out.values() for r in recs):
        if t := traps.get(r["symbol"]):
            r["facts"] = {**(r.get("facts") or {}), "trap": t.score}
            if t.score >= WARN:
                r["flags"] = [*(r.get("flags") or []), f"crowding {t.score}/100: " + "; ".join(t.why)]


def providers() -> list:
    """AI models used for reviews: RECO_PROVIDERS, else OVERLAY_PROVIDERS; ones without a key are skipped."""
    names = (os.getenv("RECO_PROVIDERS") or os.getenv("OVERLAY_PROVIDERS") or "anthropic,gemini,openai").split(",")
    out = []
    for n in (x.strip() for x in names if x.strip() and x.strip() != "lexicon"):
        try:
            out.append(llm.get(n))
        except ValueError as e:                       # key or model not set: skip that provider
            log.info("AI review: %s skipped (%s)", n, e)
    return out


def ai_review(out: dict, today: dt.date) -> None:
    providers_ = providers()
    if not providers_:
        return
    from .daily import headlines_for
    from .predict import tracker
    syms = sorted({r["symbol"] for h in out.values() for r in h})
    items = headlines_for(syms) if syms else {}
    lessons = bot.recent_lessons()
    for horizon, recs in out.items():
        for prov in providers_:
            logged = []
            for rec in recs:
                v = review(prov, rec, items.get(rec["symbol"], []), lessons)
                if v:
                    rec["llm"][prov.id] = v
                    logged.append({"symbol": rec["symbol"], "close": rec["close"], f"p_up_{FC_H[horizon]}d": v["p_up"]})
            if logged:
                tracker.log(pd.DataFrame(logged), f"reco:{prov.id}", today, (FC_H[horizon],),
                            {r["symbol"]: rec_thesis(out[horizon], r["symbol"], prov.id) for r in logged})


def rec_thesis(recs, sym, pid):
    for r in recs:
        if r["symbol"] == sym:
            return r["llm"].get(pid, {}).get("thesis", "")
    return ""


def today_symbols(day: dt.date, horizons) -> set[str]:
    from .kite.store import Recommendation, Session, init_db
    init_db()
    with Session() as s:
        return set(s.scalars(select(Recommendation.symbol).where(Recommendation.run_on == day,
                                                                 Recommendation.horizon.in_(list(horizons)))))


def save(today: dt.date, out: dict, merge: bool = False) -> None:
    """Replace today's lists (merge=True: keep them and append new stocks), and register each pick as a scored
    trade idea for the learning loop."""
    from sqlalchemy import func
    from .kite.store import Recommendation, Session, TradeIdea, init_db
    init_db()
    with Session() as s:                              # replace only the lists being saved (other scans keep theirs)
        if not merge:
            s.execute(delete(Recommendation).where(Recommendation.run_on == today, Recommendation.horizon.in_(list(out))))
        for horizon, recs in out.items():
            start = (s.scalar(select(func.max(Recommendation.rank)).where(Recommendation.run_on == today,
                                                                          Recommendation.horizon == horizon)) or 0) \
                if merge else 0
            have = set(s.scalars(select(Recommendation.symbol).where(Recommendation.run_on == today,
                                                                     Recommendation.horizon == horizon))) if merge else set()
            recs = [r for r in recs if r["symbol"] not in have]
            for rank, r in enumerate(recs, start + 1):
                takes = [pid for pid, v in r["llm"].items() if v["verdict"] == "take"]
                same = s.scalar(select(TradeIdea).where(TradeIdea.made_on == today, TradeIdea.symbol == r["symbol"]))
                idea_id = same.id if same is not None else None
                if same is not None and (same.stop > same.entry) != (r["stop"] > r["entry"]):
                    idea_id = None                    # a long and a short on the same stock today: score only the first
                elif idea_id is None:
                    prefix = {"intraday": "intraday", "btst": "btst", "ishort": "ishort"}.get(horizon, "scan")
                    arms = [f"{prefix}:{k}" if not k.startswith("list:") else k for k in r["setups"]] or [prefix]
                    arms += [f"{prefix}+{pid}" for pid in takes]
                    idea = TradeIdea(made_on=today, symbol=r["symbol"], p_up=float(r["p_up"] if r["p_up"] is not None else 0.5),
                                     exp_pct=float(r["exp_pct"] or 0.0), entry=r["entry"], stop=r["stop"], target=r["target"],
                                     horizon=r["hold_days"], qty_suggested=r["qty"], arms=arms,
                                     made_at=(r.get("facts") or {}).get("at") or None,
                                     reasons=[f"{horizon}-term pick #{rank} (score {r['score']:.0f})"] + r["reasons"][:4])
                    s.add(idea)
                    s.flush()
                    idea_id = idea.id
                s.add(Recommendation(run_on=today, horizon=horizon, rank=rank, symbol=r["symbol"], score=r["score"],
                                     close=r["close"], entry=r["entry"], stop=r["stop"], target=r["target"], rr=r["rr"],
                                     hold_days=r["hold_days"], qty=r["qty"], p_up=r["p_up"], exp_pct=r["exp_pct"],
                                     setups=r["setups"], reasons=r["reasons"], flags=r["flags"], facts=r["facts"],
                                     llm=r["llm"], idea_id=idea_id))
        s.commit()


HORIZONS = ("short", "long", "intraday", "ishort", "btst")


def latest_days() -> dict[str, dt.date | None]:
    """Date of the most recent list for each kind (each scan runs at its own time)."""
    from sqlalchemy import func
    from .kite.store import Recommendation, Session, init_db
    init_db()
    with Session() as s:
        got = dict(s.execute(select(Recommendation.horizon, func.max(Recommendation.run_on))
                             .group_by(Recommendation.horizon)).all())
    return {h: got.get(h) for h in HORIZONS}


def latest() -> tuple[dt.date | None, dict]:
    """(most recent day, {kind: that kind's latest list})."""
    from .kite.store import Recommendation, Session
    days = latest_days()
    lists = {h: [] for h in HORIZONS}
    with Session() as s:
        for h, day in days.items():
            if day:
                lists[h] = s.scalars(select(Recommendation).where(Recommendation.run_on == day, Recommendation.horizon == h)
                                     .order_by(Recommendation.rank)).all()
    have = [d for d in days.values() if d]
    return (max(have) if have else None), lists


def add_list(name: str, text: str, today: dt.date | None = None) -> int:
    """A Chartink / Screener result pasted into the app: symbols separated by commas, spaces or new
    lines, or a CSV export with a Symbol / NSE Code column. Kept as a screen for 7 days."""
    import csv
    import io
    import re
    from .kite.store import BrowserCapture, Session, init_db
    text = (text or "")[:200_000]
    syms: list[str] = []
    rows = list(csv.reader(io.StringIO(text)))
    header = [h.strip().lower() for h in rows[0]] if rows else []
    col = next((header.index(h) for h in ("symbol", "nse code", "nsecode", "nse symbol", "ticker") if h in header), None)
    if col is not None:
        syms = [r[col] for r in rows[1:] if len(r) > col]
    else:
        syms = re.split(r"[\s,;]+", text)
    clean = []
    for sym in syms:
        sym = sym.strip().upper().removeprefix("NSE:")
        if re.fullmatch(r"[A-Z0-9&\-]{1,32}", sym) and not sym.isdigit() and sym not in clean:
            clean.append(sym)
    clean = clean[:500]
    if not clean:
        return 0
    name = re.sub(r"[^A-Za-z0-9 _\-]", "", name or "pasted list").strip()[:24] or "pasted list"
    init_db()
    day = today or dt.date.today()
    with Session() as s:
        row = s.scalar(select(BrowserCapture).where(BrowserCapture.captured_on == day,
                                                    BrowserCapture.source == f"screen:{name}"))
        if row:
            row.data = {"symbols": sorted(set(row.data.get("symbols", [])) | set(clean))}
        else:
            s.add(BrowserCapture(captured_on=day, source=f"screen:{name}", symbol=None, data={"symbols": clean}))
        s.commit()
    return len(clean)

