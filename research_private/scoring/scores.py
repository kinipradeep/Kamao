"""Value-investing scorecards on the common fundamentals schema (see data/fundamentals.py).

Each scorer returns {"score": x, "max": n, "checks": {name: (passed, detail)}}.
Thresholds are adapted to Indian markets where Graham's 1970s US numbers don't fit
(e.g. bond yield). All thresholds are in THRESHOLDS so you can tune them.
"""
from __future__ import annotations
import math
import numpy as np
import pandas as pd

THRESHOLDS = {
    "aaa_yield": 7.5,            # India 10y G-sec ~ 6.5-7.5% -> used in Graham number formula
    "graham_min_sales_cr": 1000,  # "adequate size" in INR crore
    "graham_current_ratio": 2.0,
    "graham_max_pe": 15.0,
    "graham_max_pb": 1.5,
    "graham_max_pe_x_pb": 22.5,
    "buffett_min_roe": 15.0,
    "buffett_max_de": 0.5,
    "buffett_min_opm": 15.0,
}


def _g(df, col, i=-1, default=np.nan):
    if col not in df or len(df) < abs(i) + (0 if i < 0 else 1):
        return default
    v = df[col].iloc[i]
    return default if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def _equity(df, i=-1):
    return _g(df, "equity_capital", i, 0) + _g(df, "reserves", i, 0)


def _current_assets(df, i=-1):
    return sum(_g(df, c, i, 0) for c in ("receivables", "inventory", "cash", "other_assets"))


def _current_liab(df, i=-1):
    # Screener lumps current liabilities into 'other_liabilities' — a reasonable proxy.
    return _g(df, "other_liabilities", i, np.nan)


def _price_mcap(df, price=None, market_cap=None):
    shares = _g(df, "shares_cr")
    price = price if price is not None else _g(df, "price")
    if market_cap is None:
        market_cap = _g(df, "market_cap")
        if math.isnan(market_cap) and not math.isnan(price):
            market_cap = price * shares
    if math.isnan(price) and not math.isnan(market_cap) and shares:
        price = market_cap / shares
    return price, market_cap


# ------------------------------------------------------------------ Piotroski F-score
def piotroski(df: pd.DataFrame) -> dict:
    if len(df) < 2:
        return {"score": None, "max": 9, "checks": {}, "note": "need >= 2 years"}
    ta0, ta1 = _g(df, "total_assets", -1), _g(df, "total_assets", -2)
    ni0, ni1 = _g(df, "net_profit", -1), _g(df, "net_profit", -2)
    cfo0 = _g(df, "cfo", -1)
    roa0, roa1 = ni0 / ta0, ni1 / ta1
    lev0, lev1 = _g(df, "borrowings", -1, 0) / ta0, _g(df, "borrowings", -2, 0) / ta1
    cr0 = _current_assets(df, -1) / _current_liab(df, -1)
    cr1 = _current_assets(df, -2) / _current_liab(df, -2)
    sh0, sh1 = _g(df, "shares_cr", -1), _g(df, "shares_cr", -2)
    s0, s1 = _g(df, "sales", -1), _g(df, "sales", -2)
    gm0 = _g(df, "operating_profit", -1) / s0
    gm1 = _g(df, "operating_profit", -2) / s1
    at0, at1 = s0 / ta0, s1 / ta1
    c = {
        "ROA > 0": (roa0 > 0, f"{roa0:.1%}"),
        "CFO > 0": (cfo0 > 0, f"{cfo0:,.0f} cr"),
        "ROA improving": (roa0 > roa1, f"{roa1:.1%} -> {roa0:.1%}"),
        "CFO > net profit (accruals)": (cfo0 > ni0, f"CFO {cfo0:,.0f} vs NP {ni0:,.0f}"),
        "Leverage falling": (lev0 <= lev1, f"{lev1:.2f} -> {lev0:.2f}"),
        "Current ratio rising": (cr0 > cr1, f"{cr1:.2f} -> {cr0:.2f}"),
        "No dilution": (sh0 <= sh1 * 1.001, f"{sh1:.2f} -> {sh0:.2f} cr shares"),
        "Margin improving": (gm0 > gm1, f"{gm1:.1%} -> {gm0:.1%}"),
        "Asset turnover improving": (at0 > at1, f"{at1:.2f} -> {at0:.2f}"),
    }
    c = {k: (bool(v[0]) if not pd.isna(v[0]) else False, v[1]) for k, v in c.items()}
    return {"score": sum(v[0] for v in c.values()), "max": 9, "checks": c}


# ------------------------------------------------------------------ Benjamin Graham
def graham(df: pd.DataFrame, price=None, market_cap=None) -> dict:
    T = THRESHOLDS
    price, mcap = _price_mcap(df, price, market_cap)
    eps = df["eps"].dropna() if "eps" in df else pd.Series(dtype=float)
    eps_now = eps.iloc[-3:].mean() if len(eps) >= 3 else (eps.iloc[-1] if len(eps) else np.nan)
    bvps = _equity(df) / _g(df, "shares_cr")
    pe, pb = price / eps_now if eps_now and eps_now > 0 else np.nan, price / bvps
    cr = _current_assets(df) / _current_liab(df)
    ncav = _current_assets(df) - _current_liab(df) - _g(df, "borrowings", -1, 0)
    payout = df["dividend_payout"].dropna() if "dividend_payout" in df else pd.Series(dtype=float)
    yrs = min(len(eps), 10)
    growth = (eps.iloc[-3:].mean() / eps.iloc[:3].mean() - 1) if yrs >= 6 and eps.iloc[:3].mean() > 0 else np.nan
    c = {
        "Adequate size": (_g(df, "sales") >= T["graham_min_sales_cr"], f"sales {_g(df,'sales'):,.0f} cr"),
        "Current ratio >= 2": (cr >= T["graham_current_ratio"], f"{cr:.2f}"),
        "Debt < net current assets": (_g(df, "borrowings", -1, 0) < _current_assets(df) - _current_liab(df),
                                      f"debt {_g(df,'borrowings',-1,0):,.0f} cr"),
        "Earnings stability (no loss in record)": (bool((eps > 0).all()) and len(eps) > 0, f"{yrs} yrs"),
        "Dividend record": (bool((payout > 0).all()) and len(payout) >= min(5, len(df)), f"{(payout > 0).sum()} yrs paid"),
        "EPS growth >= 33% over record": (growth >= 0.33 if not pd.isna(growth) else False,
                                          f"{growth:.0%}" if not pd.isna(growth) else "n/a"),
        "P/E (3y avg EPS) <= 15": (pe <= T["graham_max_pe"] if not pd.isna(pe) else False, f"{pe:.1f}"),
        "P/B <= 1.5 or PE*PB <= 22.5": ((pb <= T["graham_max_pb"]) or (pe * pb <= T["graham_max_pe_x_pb"])
                                         if not pd.isna(pe) else False, f"P/B {pb:.2f}"),
    }
    c = {k: (bool(v[0]) if not pd.isna(v[0]) else False, v[1]) for k, v in c.items()}
    gnum = math.sqrt(22.5 * eps_now * bvps) if eps_now > 0 and bvps > 0 else np.nan
    # Graham revised intrinsic value: V = EPS * (8.5 + 2g) * 4.4 / Y   (g in %, capped 15)
    g_pct = min(max(((1 + growth) ** (1 / max(yrs - 3, 1)) - 1) * 100, 0), 15) if not pd.isna(growth) else 5
    iv = eps_now * (8.5 + 2 * g_pct) * 4.4 / T["aaa_yield"] if eps_now > 0 else np.nan
    return {"score": sum(v[0] for v in c.values()), "max": len(c), "checks": c,
            "graham_number": gnum, "intrinsic_value": iv,
            "margin_of_safety": (iv / price - 1) if iv and price else np.nan,
            "net_net": ncav > mcap if not pd.isna(mcap) else None, "price": price}


# ------------------------------------------------------------------ Buffett-style quality
def buffett(df: pd.DataFrame, price=None, market_cap=None) -> dict:
    T = THRESHOLDS
    price, mcap = _price_mcap(df, price, market_cap)
    n = min(len(df), 10)
    d = df.iloc[-n:]
    eq = d["equity_capital"].fillna(0) + d["reserves"].fillna(0)
    roe = (d["net_profit"] / eq.shift(1).fillna(eq)) * 100
    cap_emp = eq + d["borrowings"].fillna(0)
    ebit = d["pbt"] + d.get("interest", 0)
    roce = ebit / cap_emp * 100
    opm = d["operating_profit"] / d["sales"] * 100
    de = _g(df, "borrowings", -1, 0) / _equity(df)
    fcf = (d["cfo"] - d.get("capex", 0)).dropna() if "cfo" in d else pd.Series(dtype=float)
    owner_earn = fcf.iloc[-3:].mean() if len(fcf) else np.nan
    retained = d["net_profit"].sum() * (1 - (d["dividend_payout"].fillna(0).mean() if "dividend_payout" in d else 0))
    mcap_gain = (mcap - _g(df, "market_cap", -n)) if "market_cap" in df else np.nan
    sales_cagr = (d["sales"].iloc[-1] / d["sales"].iloc[0]) ** (1 / max(n - 1, 1)) - 1
    c = {
        "ROE >= 15% consistently": ((roe.dropna() >= T["buffett_min_roe"]).mean() >= 0.8, f"median {roe.median():.1f}%"),
        "ROCE >= 15%": (roce.median() >= 15, f"median {roce.median():.1f}%"),
        "Low debt (D/E <= 0.5)": (de <= T["buffett_max_de"], f"{de:.2f}"),
        "Wide, stable margins": (opm.median() >= T["buffett_min_opm"] and opm.std() < 6,
                                 f"OPM {opm.median():.1f}% (sd {opm.std():.1f})"),
        "Positive free cash flow most years": ((fcf > 0).mean() >= 0.7 if len(fcf) else False,
                                               f"{(fcf > 0).sum()}/{len(fcf)} yrs"),
        "Earnings never negative": (bool((d["net_profit"] > 0).all()), ""),
        "Growing sales": (sales_cagr > 0.08, f"CAGR {sales_cagr:.1%}"),
        "$1 retained -> >$1 market value": (mcap_gain > retained if not pd.isna(mcap_gain) else False,
                                            f"MV gain {mcap_gain:,.0f} vs retained {retained:,.0f} cr"
                                            if not pd.isna(mcap_gain) else "n/a"),
        "Owner-earnings yield >= 4%": ((owner_earn / mcap) >= 0.04 if mcap and not pd.isna(owner_earn) else False,
                                       f"{owner_earn / mcap:.1%}" if mcap and not pd.isna(owner_earn) else "n/a"),
    }
    c = {k: (bool(v[0]) if not pd.isna(v[0]) else False, v[1]) for k, v in c.items()}
    # Simple 10-y owner-earnings DCF (growth fading to 5%, 12% discount, 15x exit)
    dcf = np.nan
    if not pd.isna(owner_earn) and owner_earn > 0 and _g(df, "shares_cr"):
        g0, r, val, cf = min(max(sales_cagr, 0.03), 0.18), 0.12, 0, owner_earn
        for y in range(1, 11):
            cf *= 1 + (g0 + (0.05 - g0) * (y - 1) / 9)
            val += cf / (1 + r) ** y
        val += cf * 15 / (1 + r) ** 10
        dcf = val / _g(df, "shares_cr")
    return {"score": sum(v[0] for v in c.values()), "max": len(c), "checks": c,
            "dcf_value_per_share": dcf, "price": price,
            "margin_of_safety": (dcf / price - 1) if not pd.isna(dcf) and price else np.nan}


def scorecard(df: pd.DataFrame, price=None, market_cap=None) -> dict:
    p, g, b = piotroski(df), graham(df, price, market_cap), buffett(df, price, market_cap)
    parts = [(p["score"] or 0) / p["max"], g["score"] / g["max"], b["score"] / b["max"]]
    return {"piotroski": p, "graham": g, "buffett": b,
            "composite_value_score": round(100 * (0.3 * parts[0] + 0.3 * parts[1] + 0.4 * parts[2]), 1)}
