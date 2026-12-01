"""Stock agent: one command runs the whole daily pipeline.

  python -m stockagent.agent login            # once per morning (Kite token)
  python -m stockagent.agent deals --days 30   # NSE/BSE bulk & block deals
  python -m stockagent.agent mf                # MF holding changes (needs inbox files)
  python -m stockagent.agent score TCS INFY    # Graham / Piotroski / Buffett
  python -m stockagent.agent scan              # quotes + scores for the universe
  python -m stockagent.agent predict           # walk-forward validate + rank
  python -m stockagent.agent daily             # everything -> reports/<date>.md
  python -m stockagent.agent demo              # synthetic data, no logins needed
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import sys
import numpy as np
import pandas as pd
from . import config
from .data import deals as deals_mod, fundamentals, mutualfunds
from .scoring.scores import scorecard
from .predict import engine

STARTER_UNIVERSE = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR", "ITC", "SBIN",
                    "BHARTIARTL", "KOTAKBANK", "LT", "AXISBANK", "ASIANPAINT", "MARUTI", "SUNPHARMA",
                    "TITAN", "BAJFINANCE", "NESTLEIND", "ULTRACEMCO", "WIPRO", "HCLTECH", "POWERGRID",
                    "NTPC", "ONGC", "COALINDIA", "TATASTEEL", "JSWSTEEL", "M&M", "DRREDDY", "CIPLA",
                    "PIDILITIND", "HAVELLS", "DMART", "BRITANNIA", "EICHERMOT", "HEROMOTOCO",
                    "BAJAJ-AUTO", "DIVISLAB", "TECHM", "GRASIM", "ADANIPORTS", "INDUSINDBK",
                    "APOLLOHOSP", "TATACONSUM", "SBILIFE", "HDFCLIFE", "BPCL", "PAGEIND",
                    "BERGEPAINT", "COLPAL"]


def universe() -> list[str]:
    f = config.ROOT / "universe.txt"
    if f.exists():
        return [l.strip().upper() for l in f.read_text().splitlines() if l.strip() and not l.startswith("#")]
    return STARTER_UNIVERSE


def _fmt_checks(sc: dict) -> str:
    return "\n".join(f"    {'✔' if ok else '✘'} {k}: {d}" for k, (ok, d) in sc["checks"].items())


def cmd_score(symbols, ltp: dict | None = None, verbose=True) -> pd.DataFrame:
    rows = []
    for s in symbols:
        df = fundamentals.load(s)
        if df is None:
            print(f"[score] {s}: no fundamentals in inbox/ — export it from Screener as {s}.xlsx")
            continue
        sc = scorecard(df, price=(ltp or {}).get(s))
        if verbose:
            g, b, p = sc["graham"], sc["buffett"], sc["piotroski"]
            print(f"\n=== {s}  composite {sc['composite_value_score']}/100")
            print(f"  Piotroski {p['score']}/9\n{_fmt_checks(p)}")
            print(f"  Graham {g['score']}/{g['max']}  Graham no. {g['graham_number']:.0f}  "
                  f"IV {g['intrinsic_value']:.0f}  price {g['price']:.0f}\n{_fmt_checks(g)}")
            print(f"  Buffett {b['score']}/{b['max']}  DCF/share {b['dcf_value_per_share']:.0f}\n{_fmt_checks(b)}")
        rows.append({"symbol": s, "composite": sc["composite_value_score"],
                     "piotroski": sc["piotroski"]["score"], "graham": sc["graham"]["score"],
                     "buffett": sc["buffett"]["score"], "graham_iv": sc["graham"]["intrinsic_value"],
                     "graham_mos": sc["graham"]["margin_of_safety"],
                     "dcf": sc["buffett"]["dcf_value_per_share"], "dcf_mos": sc["buffett"]["margin_of_safety"],
                     "price": sc["graham"]["price"]})
    return pd.DataFrame(rows)


def load_prices(symbols, sync: bool = True):
    """Daily candles from the private Kite store. With sync=True (and a valid Kite session)
    it first tops up any missing days incrementally."""
    from .kite import sync as ks
    from .kite.client import NotLoggedIn, get_client
    kite = None
    if sync:
        try:
            kite = get_client()
        except NotLoggedIn as e:
            print(f"[prices] {e}; using stored candles only")
    prices = {}
    for s in list(symbols) + [config.BENCHMARK]:
        try:
            if kite:
                ks.sync_history(kite, s, "day")
            df = ks.candles(s, "day")
            if not df.empty:
                prices[s] = df
        except Exception as e:
            print(f"[prices] {s}: {e}")
    bench = prices.pop(config.BENCHMARK, None)
    if bench is None:
        raise RuntimeError(f"No candles for benchmark {config.BENCHMARK}: log in and run `sync-history`")
    return prices, bench


def cmd_predict(prices, bench, extra=None):
    static = [c for c in (extra.columns if extra is not None else []) if c != "symbol"]
    panel = engine.build_panel(prices, bench, extra)
    val = engine.walk_forward(panel, static_cols=static)
    print("\nWalk-forward validation (out-of-sample):")
    print(val["folds"].round(3).to_string(index=False))
    print(f"mean AUC {val['mean_auc']:.3f} | top-minus-bottom decile excess "
          f"{val['spread_top_minus_bottom']:.2%} per {engine.HORIZON}d")
    preds = engine.fit_and_predict(panel, static_cols=static)
    return preds, val


def narrative(md: str) -> str:
    if not config.ANTHROPIC_API_KEY:
        return ""
    import anthropic
    c = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    msg = c.messages.create(model=config.CLAUDE_MODEL, max_tokens=1500, messages=[{
        "role": "user", "content": "You are an equity research assistant for Indian markets. "
        "From this daily scan, write a crisp briefing: top 5 ideas combining value score, "
        "model probability, and deal/MF flow; red flags; what to verify manually. No hype, "
        "note uncertainty.\n\n" + md}])
    return msg.content[0].text


def write_report(sections: dict, tag: str) -> str:
    md = [f"# Stock agent report — {tag}\n"]
    for title, obj in sections.items():
        md.append(f"## {title}\n")
        md.append(obj.to_markdown(index=False, floatfmt=".3f") if isinstance(obj, pd.DataFrame) and not obj.empty
                  else str(obj) if not isinstance(obj, pd.DataFrame) else "_no data_")
        md.append("")
    body = "\n".join(md)
    nar = narrative(body)
    if nar:
        body = body.replace("\n", f"\n## AI briefing\n\n{nar}\n\n", 1)
    out = config.REPORTS / f"{tag}.md"
    out.write_text(body)
    print(f"\nReport written: {out}")
    return str(out)


def cmd_daily(days=30):
    syms = universe()
    from .kite import sync as ks
    from .kite.client import get_client
    q = ks.quotes(get_client(), syms)
    ltp = dict(zip(q["symbol"], q["ltp"]))
    d = deals_mod.all_deals(days)
    dsum = deals_mod.summarise(d)
    mf = mutualfunds.holdings_changes()
    scores = cmd_score([s for s in syms if s in fundamentals.available_symbols()], ltp, verbose=False)
    prices, bench = load_prices(syms)
    extra = scores[["symbol", "composite"]] if not scores.empty else None
    preds, val = cmd_predict(prices, bench, extra)
    if not dsum.empty:
        preds = preds.merge(dsum[["symbol", "net_cr", "smart_buys"]], on="symbol", how="left")
    if not mf.empty and "symbol" in mf:
        preds = preds.merge(mf[["symbol", "mf_breadth"]], on="symbol", how="left")
    write_report({"Model ranking (P beat NIFTY next 20d)": preds.head(25),
                  "Value scorecards": scores.sort_values("composite", ascending=False) if not scores.empty else scores,
                  "Bulk/block deal flow (net ₹cr)": dsum.head(25),
                  "MF buying breadth": mf.head(25),
                  "Model validation": val["folds"]}, str(dt.date.today()))


# ------------------------------------------------------------------ demo (synthetic)
def synthetic_prices(n_sym=40, days=1400, seed=1):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=dt.date.today(), periods=days)
    mkt = np.cumsum(rng.normal(0.0004, 0.01, days))
    bench = pd.DataFrame({"date": dates, "close": 20000 * np.exp(mkt)})
    for col in ("open", "high", "low"):
        bench[col] = bench["close"]
    prices = {}
    for i in range(n_sym):
        beta, drift = rng.uniform(0.6, 1.4), rng.normal(0, 0.0003)
        # weak momentum persistence so the model has something real to find
        e = np.zeros(days)
        for t in range(1, days):
            e[t] = 0.05 * e[t - 1] + rng.normal(0, 0.015)
        r = beta * np.diff(np.r_[0, mkt]) + drift + e
        c = 100 * np.exp(np.cumsum(r))
        prices[f"SYM{i:02d}"] = pd.DataFrame({"date": dates, "open": c, "high": c * 1.01,
                                              "low": c * 0.99, "close": c,
                                              "volume": rng.integers(1e5, 1e6, days)})
    return prices, bench


def synthetic_fundamentals():
    yrs = list(range(2016, 2026))
    g = np.array([1.12 ** i for i in range(10)])
    return pd.DataFrame({
        "year": yrs, "sales": 5000 * g, "operating_profit": 1100 * g, "net_profit": 700 * g,
        "interest": 20 * np.ones(10), "depreciation": 150 * g, "pbt": 930 * g, "tax": 230 * g,
        "equity_capital": 100, "reserves": 3000 * g, "borrowings": 300 * np.linspace(1, 0.5, 10),
        "other_liabilities": 900 * g, "total_assets": 4300 * g, "net_block": 1800 * g,
        "investments": 500 * g, "receivables": 700 * g, "inventory": 600 * g, "cash": 500 * g,
        "other_assets": 300 * g, "cfo": 820 * g, "capex": 300 * g, "shares_cr": 10.0,
        "dividend_payout": 0.3, "market_cap": 12000 * g, "price": 1200 * g,
        "eps": 70 * g})


def cmd_demo():
    print("DEMO: synthetic data (no logins). Numbers are illustrative only.\n")
    f = synthetic_fundamentals()
    sc = scorecard(f)
    print(json.dumps({k: (v["score"], v["max"]) for k, v in sc.items() if isinstance(v, dict)}),
          "composite", sc["composite_value_score"])
    for name in ("piotroski", "graham", "buffett"):
        print(f"\n{name}:\n{_fmt_checks(sc[name])}")
    prices, bench = synthetic_prices()
    preds, val = cmd_predict(prices, bench)
    print("\nTop 10 by model:\n", preds.head(10).round(3).to_string(index=False))
    write_report({"Model ranking": preds.head(15), "Validation": val["folds"]}, "demo")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="stockagent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    p = sub.add_parser("deals"); p.add_argument("--days", type=int, default=30)
    sub.add_parser("mf")
    p = sub.add_parser("score"); p.add_argument("symbols", nargs="*")
    sub.add_parser("scan")
    sub.add_parser("predict")
    p = sub.add_parser("daily"); p.add_argument("--days", type=int, default=30)
    sub.add_parser("demo")
    a = ap.parse_args(argv)
    if a.cmd == "login":
        from .kite.__main__ import cli_login; cli_login()
    elif a.cmd == "deals":
        d = deals_mod.all_deals(a.days)
        print(deals_mod.summarise(d).head(40).to_string(index=False))
    elif a.cmd == "mf":
        print(mutualfunds.holdings_changes().head(40).to_string(index=False))
    elif a.cmd == "score":
        cmd_score(a.symbols or fundamentals.available_symbols())
    elif a.cmd == "scan":
        from .kite import sync as ks
        from .kite.client import get_client
        q = ks.quotes(get_client(), universe())
        s = cmd_score([x for x in universe() if x in fundamentals.available_symbols()],
                      dict(zip(q["symbol"], q["ltp"])), verbose=False)
        print(q.merge(s, on="symbol", how="left").sort_values("composite", ascending=False).to_string(index=False))
    elif a.cmd == "predict":
        prices, bench = load_prices(universe())
        preds, _ = cmd_predict(prices, bench)
        print(preds.head(30).to_string(index=False))
    elif a.cmd == "daily":
        cmd_daily(a.days)
    elif a.cmd == "demo":
        cmd_demo()


if __name__ == "__main__":
    sys.exit(main())
