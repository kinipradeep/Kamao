"""Live prices over Kite WebSocket for your watchlist + holdings, with simple price alerts.
Writes the latest tick per instrument to the private DB (for the private dashboard)."""
from __future__ import annotations
import datetime as dt
import json
import logging
from . import settings
from .store import Instrument, LatestTick, Session, init_db

log = logging.getLogger("kite.ticker")
ALERTS_FILE = settings.PRIVATE_DIR / "alerts.json"     # [{"symbol":"TCS","above":4200},{"symbol":"INFY","below":1400}]


def load_alerts() -> list[dict]:
    return json.loads(ALERTS_FILE.read_text()) if ALERTS_FILE.exists() else []


def check_alerts(ticks_by_symbol: dict[str, float], alerts: list[dict]) -> list[str]:
    fired = []
    for a in alerts:
        px = ticks_by_symbol.get(a["symbol"])
        if px is None or a.get("fired"):
            continue
        if ("above" in a and px >= a["above"]) or ("below" in a and px <= a["below"]):
            a["fired"] = dt.datetime.now().isoformat(timespec="seconds")
            fired.append(f"{a['symbol']} at {px} ({'≥' if 'above' in a else '≤'} {a.get('above', a.get('below'))})")
    return fired


def save_ticks(ticks: list[dict], names: dict[int, str]):
    with Session() as s:
        for t in ticks:
            row = s.get(LatestTick, t["instrument_token"]) or LatestTick(instrument_token=t["instrument_token"])
            row.tradingsymbol = names.get(t["instrument_token"])
            row.last_price = t["last_price"]
            row.change_pct = t.get("change")
            row.volume = t.get("volume_traded")
            row.at = dt.datetime.now(dt.timezone.utc)
            s.add(row)
        s.commit()


def stream(symbols: list[str], on_alert=None):
    """Blocking. Subscribes in QUOTE mode (max 3000 instruments per connection)."""
    from kiteconnect import KiteTicker
    from .auth import current_token
    from .sync import token_for
    init_db()
    token = current_token()
    if not token:
        raise RuntimeError("Log in to Kite first")
    toks = {}
    for s in symbols:
        try:
            toks[token_for(s)] = s
        except KeyError as e:
            log.warning(e)
    alerts = load_alerts()
    kws = KiteTicker(settings.KITE_API_KEY, token)

    def on_ticks(ws, ticks):
        save_ticks(ticks, toks)
        for msg in check_alerts({toks[t["instrument_token"]]: t["last_price"] for t in ticks
                                 if t["instrument_token"] in toks}, alerts):
            log.warning("ALERT %s", msg)
            ALERTS_FILE.write_text(json.dumps(alerts, indent=1))
            if on_alert:
                on_alert(msg)

    def on_connect(ws, response):
        ids = list(toks)[:3000]
        ws.subscribe(ids)
        ws.set_mode(ws.MODE_QUOTE, ids)
        log.info("streaming %d instruments", len(ids))

    def on_close(ws, code, reason):
        log.warning("ticker closed %s %s", code, reason)

    kws.on_ticks, kws.on_connect, kws.on_close = on_ticks, on_connect, on_close
    kws.connect()          # reconnects automatically on network drops
