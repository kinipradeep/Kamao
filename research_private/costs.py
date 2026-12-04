"""Zerodha equity charges on NSE (from zerodha.com/charges, Dec 2026). Used by the strategy lab, paper
trading and the Autopilot's profit and loss, so every result is AFTER costs.

  delivery (CNC): brokerage 0; STT 0.1% buy and sell; NSE transaction 0.00307%; SEBI ₹10/crore;
                  stamp 0.015% on buy; GST 18% on (brokerage + SEBI + transaction); DP ₹15.34 per scrip per sell
  intraday (MIS): brokerage 0.03% or ₹20 per executed order, whichever is lower; STT 0.025% on sell; NSE
                  transaction 0.00307%; SEBI ₹10/crore; stamp 0.003% on buy; GST 18% as above
Plus slippage (default 0.05% each way) because real fills are rarely at the last traded price.
"""
from __future__ import annotations

TXN = 0.0000307
SEBI = 10 / 1e7
GST = 0.18
DP = 15.34
SLIPPAGE = 0.0005


def round_trip(buy_value: float, sell_value: float, product: str = "CNC") -> float:
    """Total charges in rupees for buying buy_value and selling sell_value of one stock."""
    turnover = buy_value + sell_value
    if product == "MIS":
        brokerage = min(20.0, 0.0003 * buy_value) + min(20.0, 0.0003 * sell_value)
        stt = 0.00025 * sell_value
        stamp = 0.00003 * buy_value
        dp = 0.0
    else:
        brokerage = 0.0
        stt = 0.001 * turnover
        stamp = 0.00015 * buy_value
        dp = DP if sell_value > 0 else 0.0
    txn, sebi = TXN * turnover, SEBI * turnover
    return brokerage + stt + stamp + txn + sebi + GST * (brokerage + txn + sebi) + dp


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
