"""LLM second opinion per stock (Anthropic / Gemini / OpenAI), logged and scored live.

Each configured model gets the quant numbers plus recent headlines and filings, and returns its own
probability of upside and expected move with a rationale. It gets weight in the blend only after
the live scoreboard shows it beats the quant model (tracker.blend_weights).
"""
from __future__ import annotations
import logging
import numpy as np
import pandas as pd
from .. import llm

log = logging.getLogger("overlay")
SYSTEM = ("You are a cautious equity analyst for Indian listed stocks. You give calibrated probabilities, "
          "not hype. Most 20-day stock moves are close to a coin flip; only move far from 0.5 when the "
          "evidence is strong. Return JSON only.")
PROMPT = """Stock: {symbol} (NSE). Close: {close}.
Quant model ({h}d horizon): P(up) {p:.2f}, median move {exp:+.1f}%, 80% range {lo:+.1f}% to {hi:+.1f}%.
Recent returns: 5d {r5:+.1f}%, 20d {r20:+.1f}%, 60d {r60:+.1f}%. RSI {rsi:.0f}. Distance from 52w high {d52:+.1f}%.
News/filing sentiment (decayed, -1..1): {sent:+.2f}.
Recent headlines and filings (newest first):
{items}

Lessons from our own past trade ideas (learn from these mistakes and successes):
{lessons}

Give your own view for the next {h} trading days:
{{"p_up": 0.0-1.0, "expected_pct": number, "rationale": "<=40 words", "key_risks": ["...", "..."]}}"""


def view(provider: llm.Provider, row: dict, items: list[str], h: int, lessons: list[str] | None = None) -> dict | None:
    try:
        out = provider.complete_json(SYSTEM, PROMPT.format(h=h, items="\n".join(f"- {x}" for x in items[:12]) or "- none",
                                                           lessons="\n".join(f"- {x}" for x in (lessons or [])) or "- none yet",
                                                           **row), max_tokens=500)
        p = float(np.clip(float(out["p_up"]), 0.02, 0.98))
        return {"p_up": p, "expected_pct": float(out.get("expected_pct", 0.0)),
                "rationale": str(out.get("rationale", ""))[:400],
                "key_risks": [str(x)[:120] for x in out.get("key_risks", [])][:4]}
    except Exception as e:
        log.warning("%s view failed for %s: %s", provider.id, row.get("symbol"), e)
        return None


def run(preds: pd.DataFrame, features: pd.DataFrame, headlines: dict[str, list[str]],
        providers: list[llm.Provider], h: int = 20, top_n: int = 15, always: list[str] | None = None,
        lessons: list[str] | None = None) -> dict:
    """Returns {provider_id: DataFrame[symbol, p_up_{h}d, exp_pct_{h}d, close, rationale]}"""
    chosen = list(dict.fromkeys((always or []) + preds.reindex(
        (preds[f"p_up_{h}d"] - 0.5).abs().sort_values(ascending=False).index).symbol.head(top_n).tolist()))
    feats = features.set_index("symbol")
    out = {}
    for prov in providers:
        rows = []
        for sym in chosen:
            pr = preds[preds.symbol == sym]
            if pr.empty or sym not in feats.index:
                continue
            pr, f = pr.iloc[0], feats.loc[sym]
            row = {"symbol": sym, "close": pr.close, "p": pr[f"p_up_{h}d"], "exp": pr[f"exp_pct_{h}d"],
                   "lo": pr[f"low_pct_{h}d"], "hi": pr[f"high_pct_{h}d"], "r5": f.ret_5 * 100,
                   "r20": f.ret_20 * 100, "r60": f.ret_60 * 100, "rsi": f.rsi_14, "d52": f.dist_52wh * 100,
                   "sent": f.get("sent", 0.0)}
            v = view(prov, row, headlines.get(sym, []), h, lessons)
            if v:
                rows.append({"symbol": sym, f"p_up_{h}d": v["p_up"], f"exp_pct_{h}d": v["expected_pct"],
                             "close": pr.close, "rationale": v["rationale"] + (" Risks: " + "; ".join(v["key_risks"])
                                                                              if v["key_risks"] else "")})
        out[prov.id] = pd.DataFrame(rows)
    return out


def blend(quant: pd.DataFrame, views: dict[str, pd.DataFrame], weights: dict[str, float], h: int) -> pd.DataFrame:
    """Weighted P(up) across sources that have earned weight; others are shown but not blended."""
    col = f"p_up_{h}d"
    b = quant[["symbol", col]].rename(columns={col: "quant"})
    for src, df in views.items():
        if not df.empty:
            b = b.merge(df[["symbol", col]].rename(columns={col: f"llm:{src}"}), on="symbol", how="left")
    def mix(r):
        num = den = 0.0
        for src, w in weights.items():
            key = "quant" if src == "quant" else f"llm:{src}" if not src.startswith("llm:") else src
            if key in r and pd.notna(r[key]):
                num, den = num + w * r[key], den + w
        return num / den if den else r["quant"]
    b[f"p_up_{h}d_blend"] = b.apply(mix, axis=1)
    return b
