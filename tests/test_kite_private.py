"""Kite integration tests against a fake Kite client — never touches the real API."""
import ast
import datetime as dt
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

TMP = Path(tempfile.mkdtemp())
os.environ.update(PRIVATE_DATA_DIR=str(TMP), PRIVATE_DATABASE_URL=f"sqlite:///{TMP / 'p.db'}",
                  KITE_API_KEY="k", KITE_API_SECRET="s", KITE_TOKEN_KEY=Fernet.generate_key().decode(),
                  PRIVATE_USER="kini", PRIVATE_PASSWORD="pw-123456", KAMAO_TESTING="1")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from research_private.kite import auth, client as kclient, sync  # noqa: E402
from research_private.kite.store import Candle, KiteSession, Session  # noqa: E402
from research_private.kite.ticker import check_alerts  # noqa: E402

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parents[1]


class FakeKite:
    def __init__(self):
        self.token, self.hist_calls, self.orders = None, [], []

    def login_url(self):
        return "https://kite.zerodha.com/connect/login?api_key=k&v=3"

    def generate_session(self, request_token, api_secret):
        assert request_token == "rt-ok" and api_secret == "s"
        return {"access_token": "SECRET-ACCESS-TOKEN", "user_id": "AB1234"}

    def set_access_token(self, t):
        self.token = t

    def invalidate_access_token(self, t):
        pass

    def instruments(self, exchange):
        base = [{"instrument_token": 1, "exchange": exchange, "tradingsymbol": "TCS", "name": "TCS", "segment": exchange,
                 "instrument_type": "EQ", "lot_size": 1, "tick_size": 0.05, "expiry": ""},
                {"instrument_token": 2, "exchange": exchange, "tradingsymbol": "TCS26DECFUT", "segment": "NFO-FUT",
                 "instrument_type": "FUT", "lot_size": 175, "tick_size": 0.1, "expiry": dt.date(2026, 12, 31)}]
        if exchange == "NSE":
            base.append({"instrument_token": 256265, "exchange": "NSE", "tradingsymbol": "NIFTY 50", "segment": "INDICES",
                         "instrument_type": "EQ", "lot_size": 0, "tick_size": 0, "expiry": ""})
            return base
        return [dict(b, instrument_token=b["instrument_token"] + 1000) for b in base[:1]]

    def historical_data(self, token, frm, to, interval):
        self.hist_calls.append((frm, to))
        assert (to - frm).days < sync.MAX_DAYS[interval]
        days = pd_bdays(frm, to)
        return [{"date": dt.datetime(d.year, d.month, d.day, tzinfo=IST), "open": 100 + i, "high": 101 + i,
                 "low": 99 + i, "close": 100.5 + i, "volume": 1000} for i, d in enumerate(days)]

    def quote(self, keys):
        return {k: {"last_price": 110.0, "ohlc": {"close": 100.0}, "volume": 5} for k in keys}

    def holdings(self):
        return [{"tradingsymbol": "TCS", "exchange": "NSE", "isin": "INE467B01029", "quantity": 10, "t1_quantity": 0,
                 "average_price": 3000.0, "last_price": 3300.0, "day_change_percentage": 1.2}]

    def positions(self):
        return {"net": [], "day": []}

    def margins(self):
        return {"equity": {"net": 50000.0}}

    def place_order(self, **k):
        self.orders.append(k)
        return "order-id"


def pd_bdays(frm, to):
    import pandas as pd
    return [d.date() for d in pd.bdate_range(frm, to)]


@pytest.fixture
def fake(monkeypatch):
    f = FakeKite()
    monkeypatch.setattr(kclient, "raw_client", lambda: f)
    monkeypatch.setattr(kclient._Throttle, "wait", lambda self, name: None)
    return f


def test_token_expiry_is_next_6am_ist():
    assert auth.expiry_for(dt.datetime(2026, 12, 1, 9, 30, tzinfo=IST)) == dt.datetime(2026, 12, 2, 6, 0, tzinfo=IST)
    assert auth.expiry_for(dt.datetime(2026, 12, 1, 4, 0, tzinfo=IST)) == dt.datetime(2026, 12, 1, 6, 0, tzinfo=IST)


def test_login_stores_encrypted_token_and_expires(fake):
    t0 = dt.datetime(2026, 12, 1, 9, 0, tzinfo=IST)
    auth.complete_login("rt-ok", client=fake, now=t0)
    with Session() as s:
        stored = s.query(KiteSession).one().token_encrypted
    assert "SECRET-ACCESS-TOKEN" not in stored                      # encrypted at rest
    assert auth.current_token(now=t0 + dt.timedelta(hours=3)) == "SECRET-ACCESS-TOKEN"
    assert auth.current_token(now=dt.datetime(2026, 12, 2, 6, 1, tzinfo=IST)) is None


def test_orders_blocked_in_read_only_mode(fake):
    k = kclient.SafeKite(fake, allow_orders=False)
    with pytest.raises(kclient.OrdersDisabled):
        k.place_order(variety="regular", tradingsymbol="TCS")
    assert fake.orders == []
    assert k.holdings()[0]["tradingsymbol"] == "TCS"                # reads still work


def test_instruments_history_incremental_and_portfolio(fake):
    k = kclient.SafeKite(fake)
    assert sync.sync_instruments(k) == 3                         # NSE EQ + NIFTY index + BSE EQ; futures skipped
    today = dt.date(2026, 12, 1)
    n1 = sync.sync_history(k, "TCS", "day", start=today - dt.timedelta(days=3000), today=today)
    assert len(fake.hist_calls) == 2 and n1 > 2000                # chunked to Kite's 2000-day limit
    fake.hist_calls.clear()
    n2 = sync.sync_history(k, "TCS", "day", today=today)
    assert n2 == 0 and len(fake.hist_calls) == 1                  # resumes from last stored candle
    df = sync.candles("TCS")
    assert df["date"].is_monotonic_increasing and df["date"].dt.tz is None
    with Session() as s:
        assert s.query(Candle).count() == n1
    q = sync.quotes(k, ["TCS"])
    assert abs(q.loc[0, "chg_pct"] - 10.0) < 1e-9
    sync.snapshot_portfolio(k)
    h = sync.holdings_frame()
    assert h.loc[0, "pnl"] == 3000 and abs(h.loc[0, "pnl_pct"] - 10) < 1e-9 and h.loc[0, "weight_pct"] == 100


def test_alerts_fire_once():
    alerts = [{"symbol": "TCS", "above": 4000}, {"symbol": "INFY", "below": 1400}]
    assert check_alerts({"TCS": 3990, "INFY": 1500}, alerts) == []
    assert len(check_alerts({"TCS": 4001, "INFY": 1399}, alerts)) == 2
    assert check_alerts({"TCS": 4100}, alerts) == []


def test_private_dashboard_needs_auth_and_logs_in(fake):
    from research_private.kite.server import app
    c = TestClient(app)
    assert c.get("/").status_code == 401
    assert c.get("/", auth=("kini", "wrong")).status_code == 401
    # login CSRF: a callback we didn't start is refused
    r = c.get("/kite/callback?request_token=rt-ok&status=success", auth=("kini", "pw-123456"))
    assert "AB1234" not in r.text and "wasn't started here" in r.text
    start = c.get("/kite/login", auth=("kini", "pw-123456"), follow_redirects=False)
    from urllib.parse import parse_qs, unquote, urlparse
    state = parse_qs(unquote(parse_qs(urlparse(start.headers["location"]).query)["redirect_params"][0]))["state"][0]
    r = c.get(f"/kite/callback?request_token=rt-ok&status=success&state={state}", auth=("kini", "pw-123456"))
    assert "AB1234" in r.text
    r = c.get(f"/kite/callback?request_token=rt-ok&status=success&state={state}", auth=("kini", "pw-123456"))
    assert "wasn't started here" in r.text                         # state is one-time
    home = c.get("/", auth=("kini", "pw-123456")).text
    assert "logged in as <b>AB1234</b>" in home and "Holdings" in home
    assert c.post("/sync", data={"csrf": "bad"}, auth=("kini", "pw-123456")).status_code == 400


def test_public_site_never_touches_kite_or_private_code():
    """Compliance: Kite data is personal-use only. invplat/ must not import research_private or kiteconnect."""
    for p in (ROOT / "invplat").rglob("*.py"):
        tree = ast.parse(p.read_text())
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            for n in names:
                assert not n.startswith(("research_private", "kiteconnect")), f"{p}: imports {n}"
    compose = (ROOT / "docker-compose.yml").read_text()
    web = compose.split("  web:")[1].split("\n  worker:")[0]
    assert "PRIVATE_DATABASE_URL" not in web and "KITE_" not in web
