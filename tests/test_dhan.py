"""Dhan: Kite-shaped adapter over a fake DhanHQ v2, API-key consent login, broker-aware trading and the
Autopilot's second (Dhan) pot. Nothing here talks to Dhan."""
import datetime as dt
import json

import pytest

from research_private import autopilot as ap, dhan, trading
from research_private.kite import settings as ksettings
from research_private.kite.crypto import decrypt, encrypt
from research_private.kite.store import (AutoPosition, AutoState, DhanAccount, DhanSession, LabResult, OrderAudit,
                                         PrivateUser, Recommendation, Session, init_db)

IST = ap.IST
DAY = dt.date(2026, 12, 7)
COMPACT = ("SEM_EXM_EXCH_ID,SEM_SEGMENT,SEM_SMST_SECURITY_ID,SEM_INSTRUMENT_NAME,SEM_EXPIRY_CODE,SEM_TRADING_SYMBOL,"
           "SEM_LOT_UNITS,SEM_CUSTOM_SYMBOL,SEM_SERIES\n"
           "NSE,E,1594,EQUITY,0,INFY,1,Infosys,EQ\nNSE,E,11536,EQUITY,0,TCS,1,TCS,EQ\nBSE,E,500209,EQUITY,0,INFY,1,Infosys,A\n"
           "NSE,D,35001,FUTSTK,0,INFY-Dec2026-FUT,400,INFY FUT,\nNSE,E,9999,EQUITY,0,DHTEST,1,Dhan test,EQ\n")


def at(h, m):
    return dt.datetime.combine(DAY, dt.time(h, m), IST)


class Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data
        self.content = json.dumps(data).encode()
        self.text = self.content.decode()

    def json(self):
        return self._data


class FakeDhanHTTP:
    """Stands in for requests.Session against api.dhan.co/v2 (and auth.dhan.co for the login)."""

    def __init__(self):
        self.headers, self.calls, self.n = {}, [], 0
        self.order_status, self.forever = {}, {}

    def request(self, method, url, json=None, timeout=None):
        path = url.replace(dhan.API, "")
        self.calls.append((method, path, json))
        if method == "POST" and path == "/orders":
            self.n += 1
            oid = f"D{self.n}"
            self.order_status[oid] = {"orderStatus": "PENDING"}
            return Resp(200, {"orderId": oid, "orderStatus": "PENDING"})
        if method == "GET" and path.startswith("/orders/"):
            return Resp(200, [{"orderId": path.rsplit("/", 1)[1], **self.order_status.get(path.rsplit("/", 1)[1], {})}])
        if method == "DELETE" and path.startswith("/orders/"):
            return Resp(200, {"orderStatus": "CANCELLED"})
        if method == "POST" and path == "/forever/orders":
            self.n += 1
            fid = f"F{self.n}"
            self.forever[fid] = "PENDING"
            return Resp(200, {"orderId": fid, "orderStatus": "PENDING"})
        if method == "GET" and path == "/forever/orders":
            return Resp(200, [{"orderId": k, "orderStatus": v} for k, v in self.forever.items()])
        if method == "DELETE" and path.startswith("/forever/orders/"):
            self.forever.pop(path.rsplit("/", 1)[1], None)
            return Resp(200, {"orderStatus": "CANCELLED"})
        if path == "/fundlimit":
            return Resp(200, {"availabelBalance": 75000.0, "utilizedAmount": 0})
        if path == "/margincalculator":
            return Resp(200, {"totalMargin": 1234.5})
        if path == "/holdings":
            return Resp(200, [{"tradingSymbol": "INFY", "exchange": "NSE", "isin": "INE009A01021", "totalQty": 5,
                               "avgCostPrice": 1500.0, "lastTradedPrice": 1600.0}])
        if path == "/expired":
            return Resp(401, {"errorCode": "DH-901", "errorMessage": "Invalid token"})
        return Resp(400, {"errorCode": "DH-905", "errorMessage": f"unexpected {method} {path}"})


class Quotes:
    """Zerodha data client stand-in (Dhan orders use Kite's quotes)."""

    def __init__(self, px):
        self.px = px

    def quote(self, keys):
        return {k: {"last_price": self.px.get(k.split(":")[1], 100.0), "lower_circuit_limit": 1, "upper_circuit_limit": 1e6}
                for k in keys}

    def ltp(self, keys):
        return {k: {"last_price": self.px[k.split(":")[1]]} for k in keys if k.split(":")[1] in self.px}


@pytest.fixture(autouse=True)
def scrip(monkeypatch):
    dhan._SCRIP.clear()
    dhan._SCRIP.update(dhan.parse_scrip_master(COMPACT))
    monkeypatch.setattr(dhan, "ORDER_GAP_S", 0)
    yield
    dhan._SCRIP.clear()


def client(fake=None, px=None, allow=True):
    fake = fake or FakeDhanHTTP()
    return dhan.DhanKite(dhan.DhanHTTP("1100001234", "tok", session=fake), Quotes(px or {}), allow_orders=allow), fake


def test_scrip_master_maps_cash_equities_only():
    m = dhan.parse_scrip_master(COMPACT)
    assert m[("NSE", "INFY")] == "1594" and m[("BSE", "INFY")] == "500209" and ("NSE", "INFY-DEC2026-FUT") not in m
    detailed = "EXCH_ID,SEGMENT,SECURITY_ID,ISIN,INSTRUMENT,UNDERLYING_SYMBOL,SYMBOL_NAME\nNSE,E,1594,INE009A01021,EQUITY,INFY,INFY\n"
    assert dhan.parse_scrip_master(detailed) == {("NSE", "INFY"): "1594"}
    with pytest.raises(dhan.DhanError):
        dhan.security_id("NOSUCH")


def test_kite_shaped_orders_stops_and_funds():
    k, fake = client(px={"INFY": 1600.0})
    oid = k.place_order(variety="regular", exchange="NSE", tradingsymbol="INFY", transaction_type="BUY", quantity=3,
                        product="MIS", order_type="SL", price=1590, trigger_price=1592, validity="DAY", tag="kamao-auto")
    method, path, body = fake.calls[-1]
    assert (method, path, oid) == ("POST", "/orders", "D1")
    assert body["dhanClientId"] == "1100001234" and body["securityId"] == "1594" and body["exchangeSegment"] == "NSE_EQ"
    assert body["productType"] == "INTRADAY" and body["orderType"] == "STOP_LOSS" and body["triggerPrice"] == 1592
    assert body["correlationId"] == "kamao-auto" and fake.headers["access-token"] == "tok"
    assert k.order_history("D1")[-1]["status"] == "OPEN"
    fake.order_status["D1"] = {"orderStatus": "TRADED", "averageTradedPrice": 1591.5, "filledQty": 3}
    h = k.order_history("D1")[-1]
    assert h["status"] == "COMPLETE" and h["average_price"] == 1591.5
    fake.order_status["D1"] = {"orderStatus": "REJECTED", "omsErrorDescription": "insufficient funds"}
    assert k.order_history("D1")[-1]["status_message"] == "insufficient funds"
    # Kite two-leg GTT [stop, target] -> Dhan OCO: target is the main leg, the stop the second leg
    gid = k.place_gtt(trigger_type="two-leg", tradingsymbol="INFY", exchange="NSE", trigger_values=[1500, 1700],
                      last_price=1600, orders=[{"transaction_type": "SELL", "quantity": 3, "price": 1492.5, "product": "CNC"},
                                               {"transaction_type": "SELL", "quantity": 3, "price": 1700, "product": "CNC"}])
    body = fake.calls[-1][2]
    assert body["orderFlag"] == "OCO" and body["triggerPrice"] == 1700 and body["triggerPrice1"] == 1500
    assert body["price1"] == 1492.5 and body["quantity1"] == 3
    assert k.get_gtt(gid)["status"] == "active"
    fake.forever[gid] = "TRADED"
    assert k.get_gtt(gid)["status"] == "triggered"
    k.delete_gtt(gid)
    assert gid not in fake.forever and k.get_gtt(gid)["status"] == "triggered"     # gone from the list
    assert k.margins()["equity"]["net"] == 75000.0 and k.order_margins([{"exchange": "NSE", "tradingsymbol": "INFY",
        "transaction_type": "BUY", "quantity": 1, "product": "CNC", "price": 1600}])[0]["total"] == 1234.5
    assert k.holdings()[0] == {"tradingsymbol": "INFY", "exchange": "NSE", "isin": "INE009A01021", "quantity": 5,
                               "average_price": 1500.0, "last_price": 1600.0}
    assert k.quote(["NSE:INFY"])["NSE:INFY"]["last_price"] == 1600.0                 # prices from Zerodha
    ro, _ = client(allow=False)
    with pytest.raises(dhan.OrdersDisabled):
        ro.place_order(tradingsymbol="INFY", quantity=1, price=1)
    with pytest.raises(dhan.NotLoggedIn):
        k.http.call("GET", "/expired")


@pytest.fixture
def owner():
    init_db()
    with Session() as s:
        u = s.query(PrivateUser).filter_by(username="dhan_owner").one_or_none() or \
            PrivateUser(username="dhan_owner", password_hash="x", role="subadmin", relation="spouse")
        s.add(u)
        s.flush()
        a = DhanAccount(owner_id=u.id, label="My Dhan", client_id="1100001234", api_key="appid",
                        api_secret_enc=encrypt("appsecret"), trading_enabled=True, allow_intraday=True,
                        max_order_value=1e6, max_orders_per_day=50, max_position_pct=100.0)
        s.add(a)
        s.commit()
        ids = (u.id, a.id)
    yield ids
    with Session() as s:
        s.query(DhanSession).filter_by(account_id=ids[1]).delete()
        s.query(OrderAudit).filter_by(broker="dhan").delete()
        s.query(DhanAccount).filter_by(id=ids[1]).delete()
        s.query(PrivateUser).filter_by(id=ids[0]).delete()
        s.commit()


class AuthHTTP:
    def __init__(self, consume):
        self.consume, self.calls = consume, []

    def post(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("POST", url, params, headers))
        return Resp(200, {"consentAppId": "c-123", "consentAppStatus": "GENERATED", "status": "success"})

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url, params, headers))
        return Resp(200, self.consume)


def test_api_key_login_stores_an_encrypted_24h_token(owner):
    uid, aid = owner
    http = AuthHTTP({"dhanClientId": "1100001234", "accessToken": "JWT-abc", "expiryTime": "2026-12-08T09:00:00"})
    url = dhan.login_url(aid, session=http)
    assert url == f"{dhan.AUTH}/login/consentApp-login?consentAppId=c-123"
    assert http.calls[0][2] == {"client_id": "1100001234"} and http.calls[0][3] == {"app_id": "appid", "app_secret": "appsecret"}
    now = dt.datetime(2026, 12, 7, 3, 30, tzinfo=dt.timezone.utc)
    info = dhan.complete_login(aid, "tok-1", session=http, now=now)
    assert info["client_id"] == "1100001234" and http.calls[1][2] == {"tokenId": "tok-1"}
    with Session() as s:
        row = s.query(DhanSession).filter_by(account_id=aid).one()
        assert row.token_encrypted != "JWT-abc" and decrypt(row.token_encrypted) == "JWT-abc"
    assert dhan.status(aid, now=now + dt.timedelta(hours=1))["logged_in"]
    assert not dhan.status(aid, now=now + dt.timedelta(hours=25))["logged_in"]
    with pytest.raises(PermissionError):
        dhan.complete_login(aid, "tok-2", session=AuthHTTP({"dhanClientId": "999", "accessToken": "x"}), now=now)
    with pytest.raises(dhan.DhanError):
        dhan.complete_login(aid, "tok-3", session=AuthHTTP({"errorMessage": "Invalid tokenId"}), now=now)


def test_manual_dhan_order_previews_on_zerodha_quotes_and_is_audited_as_dhan(owner, monkeypatch):
    uid, aid = owner
    monkeypatch.setattr(dhan, "ALLOW_ORDERS", True)
    k, fake = client(px={"INFY": 1600.0})
    t = trading.Ticket(symbol="INFY", side="BUY", qty=2, order_type="LIMIT", price=1601.0, product="CNC",
                       stop_loss=1550.0, target=1700.0)
    pv = trading.preview(uid, t, kite=k, now=at(10, 0), broker="dhan")
    assert pv["broker"] == "dhan" and not pv["problems"] and pv["margin"] == 1234.5 and pv["equity"] == 75000.0
    res = trading.confirm(uid, pv["confirm_token"], kite=k)
    # not filled yet: no stop at Dhan (it could sell shares you don't hold); it waits for the fill
    assert res["order_id"] == "D1" and res["broker"] == "dhan" and res["stop"] == {"pending": True}
    assert not fake.forever
    from research_private.kite.store import PendingStop
    with Session() as s:                                   # the test clock is fixed; the row's own clock isn't
        s.query(PendingStop).filter_by(order_id="D1").update({"created_at": at(10, 0)})
        s.commit()
    assert trading.attach_pending_stops(now=at(10, 1), clients={("dhan", aid): k}) == []
    fake.order_status["D1"] = {"orderStatus": "TRADED", "filledQty": 2, "averageTradedPrice": 1600.5}
    done = trading.attach_pending_stops(now=at(10, 2), clients={("dhan", aid): k})
    assert len(done) == 1 and done[0]["gtt"].startswith("F") and len(fake.forever) == 1
    assert trading.attach_pending_stops(now=at(10, 3), clients={("dhan", aid): k}) == []     # only once
    with Session() as s:
        acts = [(a.action, a.broker) for a in s.query(OrderAudit).filter_by(account_id=aid, broker="dhan")]
    assert ("place", "dhan") in acts and ("gtt", "dhan") in acts
    assert trading._orders_today(aid, "dhan") == 1 and trading._orders_today(aid, "zerodha") == 0
    monkeypatch.setattr(dhan, "ALLOW_ORDERS", False)
    with pytest.raises(trading.TradeRefused, match="DHAN_ALLOW_ORDERS"):
        trading.preview(uid, t, kite=k, now=at(10, 0), broker="dhan")


@pytest.fixture
def pots(monkeypatch):
    """Admin with a Zerodha pot (paper) and a Dhan pot (live on Dhan)."""
    init_db()
    with Session() as s:
        s.query(AutoPosition).delete()
        s.query(AutoState).delete()
        s.query(LabResult).delete()
        admin = s.query(PrivateUser).filter_by(role="admin").first()
        made_admin = admin is None
        if made_admin:
            admin = PrivateUser(username="dhan_admin", password_hash="x", role="admin", relation="self")
            s.add(admin)
            s.flush()
        a = DhanAccount(owner_id=admin.id, label="Admin Dhan", client_id="1100009999", api_key="k",
                        api_secret_enc=encrypt("s"), trading_enabled=True, allow_intraday=True, max_order_value=1e6,
                        max_orders_per_day=50, max_position_pct=100.0)
        s.add(a)
        s.add(Recommendation(run_on=DAY, horizon="intraday", rank=1, symbol="DHTEST", score=70.0, close=100.0,
                             entry=100.0, stop=98.5, target=103.0, rr=2.0, hold_days=0, qty=1, setups=["gap_and_go"],
                             reasons=[], flags=[], facts={}, llm={"x": {"verdict": "take"}}, p_up=0.65))
        s.add(LabResult(strategy="intraday_orb", style="intraday", passed=True, metrics={"judge": "luck-1"}))
        s.commit()
        ids = (admin.id, a.id, made_admin)
    monkeypatch.setattr(dhan, "ALLOW_ORDERS", True)
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", False)        # Zerodha live off: only paper there
    yield ids
    with Session() as s:
        s.query(AutoPosition).delete()
        s.query(AutoState).delete()
        s.query(LabResult).delete()
        s.query(OrderAudit).filter_by(broker="dhan").delete()
        s.query(Recommendation).filter_by(symbol="DHTEST").delete()
        s.query(DhanAccount).filter_by(id=ids[1]).delete()
        if ids[2]:
            s.query(PrivateUser).filter_by(id=ids[0]).delete()
        s.commit()


def test_autopilot_runs_a_separate_dhan_pot(pots):
    _admin, dacct, _ = pots
    dst = ap.dhan_pot()
    assert dst.broker == "dhan" and dst.account_id == dacct and not dst.live_on and not dst.paper_on
    ap.update("dhan", live_on=True, pot=40_000)
    assert ap.state().broker == "zerodha" and ap.state().pot == 50_000             # pots are independent
    k, fake = client(px={"DHTEST": 100.1})
    r = ap.cycle(now=at(9, 30), quotes={"DHTEST": 100.1}, dhan_client=k, kite=Quotes({"DHTEST": 100.1}))
    modes = sorted(e["mode"] for e in r["entries"])
    assert modes == ["dhan", "paper"]                                               # Zerodha live is off
    order = next(c for c in fake.calls if c[1] == "/orders")[2]
    assert order["productType"] == "INTRADAY" and order["securityId"] == "9999" and order["correlationId"] == "kamao-auto"
    d = next(e for e in r["entries"] if e["mode"] == "dhan")
    assert d["qty"] * 100.1 <= 40_000 * 0.10 + 1                                    # 10% of the Dhan pot
    fake.order_status["D1"] = {"orderStatus": "TRADED", "averageTradedPrice": 100.12}
    ap.cycle(now=at(9, 32), quotes={"DHTEST": 100.3}, dhan_client=k, kite=Quotes({}))
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="dhan").one()
    assert p.status == "open" and p.entry == 100.12 and p.stop_ref == "D2"             # SL order on Dhan
    ap.cycle(now=at(15, 16), quotes={"DHTEST": 101.0}, dhan_client=k, kite=Quotes({}))
    with Session() as s:
        p = s.query(AutoPosition).filter_by(mode="dhan").one()
    assert p.status == "closed" and p.exit_reason == "time"
    assert ("DELETE", "/orders/D2", None) in fake.calls                               # stop cancelled, then sold
    sm = ap.summary(DAY)
    assert sm["dstate"].broker == "dhan" and sm["dhan"]["trades"] == 1 and sm["dhan"]["capital"] == 40_000 * 0.10
    with Session() as s:                                                            # Dhan drawdown kills only Dhan live
        s.add(AutoPosition(mode="dhan", style="swing", strategy="x", symbol="DHBIG", product="CNC", qty=1, entry=100,
                           stop=99, opened_on=DAY, exit_by=DAY, status="closed", pnl=-5000.0,
                           closed_at=at(15, 20)))
        s.commit()
    ap.cycle(now=at(15, 21), quotes={}, dhan_client=k, kite=Quotes({}))
    assert ap.state("dhan").live_killed and not ap.state("dhan").live_on and not ap.state().live_killed
