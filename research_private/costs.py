"""Zerodha equity charges on NSE (from zerodha.com/charges, Dec 2026). Used by the strategy lab, paper
trading and the Autopilot's profit and loss, so every result is AFTER costs.

  delivery (CNC): brokerage 0; STT 0.1% buy and sell; NSE transaction 0.00307%; SEBI ₹10/crore;
                  stamp 0.015% on buy; GST 18% on (brokerage + SEBI + transaction); DP ₹15.34 per scrip per sell
  intraday (MIS): brokerage 0.03% or ₹20 per executed order, whichever is lower; STT 0.025% on sell; NSE
                  transaction 0.00307%; SEBI ₹10/crore; stamp 0.003% on buy; GST 18% as above
  BTST:           delivery charges as above, plus brokerage per executed order (bought today, sold before the
                  shares reach the demat account, so brokers charge it like a trading order)
Brokerage per order is a setting, to match your contract notes (defaults: ₹20 per executed order for intraday
and for BTST, buy and sell): BROKERAGE_MIS_PER_ORDER, BROKERAGE_BTST_PER_ORDER (rupees; "zerodha" = the
published rule: intraday 0.03% or ₹20, whichever is lower; BTST zero). GST 18% applies to brokerage.
Plus slippage (default 0.05% each way) because real fills are rarely at the last traded price.
"""
from __future__ import annotations

import os

TXN = 0.0000307
SEBI = 10 / 1e7
GST = 0.18
DP = 15.34
SLIPPAGE = 0.0005


def _per_order(name: str) -> float | None:
    """Rupees per executed order from the setting; None = the published Zerodha rule."""
    raw = (os.getenv(name) or "20").strip().lower()
    if raw in ("zerodha", "published", ""):
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def brokerage(order_value: float, product: str) -> float:
    """Brokerage on one executed order."""
    if order_value <= 0:
        return 0.0
    if product == "MIS":
        flat = _per_order("BROKERAGE_MIS_PER_ORDER")
        return min(20.0, 0.0003 * order_value) if flat is None else flat
    if product == "BTST":
        flat = _per_order("BROKERAGE_BTST_PER_ORDER")
        return 0.0 if flat is None else flat
    return 0.0


def product_for(style: str | None, product: str) -> str:
    """BTST trades are CNC orders but are charged as BTST."""
    return "BTST" if style == "btst" and product == "CNC" else product


def round_trip(buy_value: float, sell_value: float, product: str = "CNC") -> float:
    """Total charges in rupees for buying buy_value and selling sell_value of one stock.
    product: MIS (intraday), CNC (delivery) or BTST (delivery charges + brokerage per order)."""
    turnover = buy_value + sell_value
    brk = brokerage(buy_value, product) + brokerage(sell_value, product)
    if product == "MIS":
        stt = 0.00025 * sell_value
        stamp = 0.00003 * buy_value
        dp = 0.0
    else:
        stt = 0.001 * turnover
        stamp = 0.00015 * buy_value
        dp = DP if sell_value > 0 else 0.0
    txn, sebi = TXN * turnover, SEBI * turnover
    return brk + stt + stamp + txn + sebi + GST * (brk + txn + sebi) + dp


def cost_pct(product: str, value: float = 10_000.0) -> float:
    """Round-trip charges as a share of a ~₹10,000 position (the decision engine and trailing use this)."""
    return round_trip(value, value, product) / value


def net_return(entry: float, exit_: float, qty: int = 0, product: str = "CNC", value: float = 10_000.0,
               slippage: float = SLIPPAGE, side: str = "BUY") -> float:
    """Return on capital after slippage and charges. With qty=0 a position of `value` rupees is assumed
    (the lab), so fixed costs like the DP charge are realistic for a small account. side="SELL" is an
    intraday short: sold at entry, bought back at exit."""
    if side == "SELL":
        sell_px, buy_px = entry * (1 - slippage), exit_ * (1 + slippage)
        q = qty or max(1, int(value // entry))
        buy, sell = buy_px * q, sell_px * q
        return (sell - buy - round_trip(buy, sell, product)) / (entry * q)
    buy_px, sell_px = entry * (1 + slippage), exit_ * (1 - slippage)
    q = qty or max(1, int(value // buy_px))
    buy, sell = buy_px * q, sell_px * q
    return (sell - buy - round_trip(buy, sell, product)) / (entry * q)
