"""Zerodha Kite Connect integration — PERSONAL USE ONLY.

Kite data must never reach the public site (invplat/web). Everything here writes to a
separate private database (PRIVATE_DATABASE_URL) that the web container is not given.

Needs the paid Kite Connect plan (live + historical data). Read-only by default: order
methods are blocked unless KITE_ALLOW_ORDERS=1 *and* you run from your registered static IP.
"""
