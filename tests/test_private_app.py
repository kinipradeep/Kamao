"""Private app: family-only sub-admins, mandatory MFA, own-account trading with one-tap confirm,
sentiment, forecasts + live scoreboard, browser capture import. Fake Kite and fake LLMs only."""
import datetime as dt
import html
import json
import os
import re

import pyotp
import pytest
from fastapi.testclient import TestClient

from research_private import accounts, browser_capture, llm, sentiment, trading
from research_private.kite import client as kclient, settings as ksettings
from research_private.kite.store import KiteAccount, OrderAudit, PrivateUser, Session, init_db
from research_private.predict import tracker

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
MARKET = dt.datetime(2026, 12, 2, 11, 0, tzinfo=IST)          # a Wednesday, market open


class FakeKite:
    def __init__(self):
        self.orders, self.gtts, self.token = [], [], None

    def set_access_token(self, t): self.token = t
    def login_url(self): return "https://kite.zerodha.com/connect/login?api_key=x&v=3"
    def generate_session(self, rt, api_secret): return {"access_token": "AT-" + rt, "user_id": "ZX" + rt[-2:]}
    def invalidate_access_token(self, t): pass
    def quote(self, keys):
        return {k: {"last_price": 100.0, "lower_circuit_limit": 80.0, "upper_circuit_limit": 120.0,
                    "ohlc": {"close": 99.0}} for k in keys}
    def ltp(self, keys): return {k: {"last_price": 100.0} for k in keys}
    def margins(self): return {"equity": {"net": 200000.0}}
    def order_margins(self, params): return [{"total": params[0]["quantity"] * (params[0]["price"] or 100.0)}]
    def holdings(self): return []
    def positions(self): return {"net": [], "day": []}
    def place_order(self, **k):
        self.orders.append(k)
        return f"ORD{len(self.orders)}"
    def place_gtt(self, **k):
        self.gtts.append(k)
        return 555


@pytest.fixture
def fake(monkeypatch):
    f = FakeKite()
    monkeypatch.setattr(kclient, "raw_client", lambda api_key=None: f)
    monkeypatch.setattr(kclient._Throttle, "wait", lambda self, name: None)
    return f


@pytest.fixture(scope="module")
def people():
    init_db()
    admin = accounts.create_user("kini", "admin-password-1", "admin", display_name="Kini")
    with pytest.raises(accounts.NotAllowed):
        accounts.create_user("friend", "friend-password", "subadmin", relation="friend")   # not family
    with pytest.raises(accounts.NotAllowed):
        accounts.create_user("second", "another-admin-pw", "admin")                       # one admin only
    spouse = accounts.create_user("spouse", "spouse-password", "subadmin", relation="spouse")
    with pytest.raises(accounts.NotAllowed):
        accounts.link_kite_account(spouse.id, "Spouse", "k2", "s2", family_confirmed=False, acting_admin_id=admin.id)
    with pytest.raises(accounts.NotAllowed):
        accounts.link_kite_account(spouse.id, "Spouse", "k2", "s2", True, acting_admin_id=spouse.id)  # not admin
    a1 = accounts.link_kite_account(admin.id, "Kini", "k1", "s1", True, admin.id)
    a2 = accounts.link_kite_account(spouse.id, "Spouse", "k2", "s2", True, admin.id)
    with Session() as s:
        stored = s.get(KiteAccount, a2.id).api_secret_enc
    # API secret encrypted at rest (a 2-char secret can appear inside random ciphertext, so compare by decrypting)
    from research_private.kite.crypto import decrypt
    assert stored != "s2" and stored.startswith("gAAAAA") and decrypt(stored) == "s2"
    return {"admin": admin, "spouse": spouse, "a1": a1, "a2": a2}


def enable(acct_id, **kw):
    with Session() as s:
        a = s.get(KiteAccount, acct_id)
        a.trading_enabled = True
        for k, v in kw.items():
            setattr(a, k, v)
        s.commit()


def login_kite(acct_id, fake):
    from research_private.kite import auth
    auth.complete_login(f"rt{acct_id:02d}", acct_id, client=fake)


# ------------------------------------------------------------------ trading
def test_trading_switches_limits_and_one_tap_confirm(people, fake, monkeypatch):
    admin, a1 = people["admin"], people["a1"]
    login_kite(a1.id, fake)
    t = trading.Ticket(symbol="TCS", side="BUY", qty=10, price=100.0, stop_loss=95.0, target=115.0)
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", False)
    with pytest.raises(trading.TradeRefused, match="switched off"):
        trading.preview(admin.id, t, now=MARKET)
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    with pytest.raises(trading.TradeRefused, match="isn't enabled"):
        trading.preview(admin.id, t, now=MARKET)
    enable(a1.id, max_order_value=50000)

    bad = trading.preview(admin.id, trading.Ticket(symbol="TCS", side="BUY", qty=1000, price=130.0, stop_loss=135.0,
                                                  product="MIS"), now=MARKET)
    text = " | ".join(bad["problems"])
    assert "confirm_token" not in bad
    for frag in ("above this account's limit", "circuit band", "wrong side", "Intraday (MIS) is switched off"):
        assert frag in text, frag

    pv = trading.preview(admin.id, t, now=MARKET)
    assert pv["problems"] == [] and pv["confirm_token"]
    assert fake.orders == []                                               # preview never sends an order
    with pytest.raises(trading.TradeRefused):
        trading.confirm(people["spouse"].id, pv["confirm_token"])           # someone else can't confirm it
    pv = trading.preview(admin.id, t, now=MARKET)
    res = trading.confirm(admin.id, pv["confirm_token"])
    assert res["order_id"] == "ORD1" and res["stop"] == {"gtt": 555}
    assert fake.orders[0]["tradingsymbol"] == "TCS" and fake.orders[0]["price"] == 100.0
    assert fake.gtts[0]["trigger_values"] == [95.0, 115.0] and fake.gtts[0]["trigger_type"] == "two-leg"
    with pytest.raises(trading.TradeRefused):
        trading.confirm(admin.id, pv["confirm_token"])                     # single use
    with Session() as s:
        actions = [a.action for a in s.query(OrderAudit).filter_by(user_id=admin.id)]
    assert actions.count("place") == 1 and "gtt" in actions and "preview" in actions


def test_position_sizing():
    assert trading.size_position(200000, 1.0, 100, 95, 1e9) == 400             # ₹2,000 risk / ₹5 per share
    assert trading.size_position(200000, 1.0, 100, 95, 10000) == 100          # capped by max order value
    assert trading.size_position(200000, 1.0, 100, 100, 1e9) == 0


def test_market_orders_refused_after_hours(people, fake, monkeypatch):
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    login_kite(people["a1"].id, fake)
    enable(people["a1"].id)
    night = dt.datetime(2026, 12, 2, 21, 0, tzinfo=IST)
    pv = trading.preview(people["admin"].id, trading.Ticket(symbol="TCS", side="BUY", qty=1, order_type="MARKET"),
                         now=night)
    assert any("market hours" in p for p in pv["problems"])


# ------------------------------------------------------------------ private web app
def _tok(c, path):
    return re.search(r'name="token" value="([^"]+)"', c.get(path).text)[1]


def _signin(c, username, password, secret_holder):
    c.post("/login", data={"username": username, "password": password, "token": _tok(c, "/login")})
    page = c.get("/mfa/setup")
    if "Set up your authenticator" in page.text:
        secret = re.search(r"Key: <code>([A-Z2-7]+)</code>", page.text)[1]
        secret_holder[username] = secret
        r = c.post("/mfa/setup", data={"code": pyotp.TOTP(secret).now(), "token": _tok(c, "/mfa/setup")},
                   follow_redirects=False)
    else:
        step = int(dt.datetime.now(dt.timezone.utc).timestamp()) // 30 + 1      # next step: not a replay
        code = pyotp.TOTP(secret_holder[username]).generate_otp(step)
        r = c.post("/mfa", data={"code": code, "token": _tok(c, "/mfa")}, follow_redirects=False)
    return r


def test_private_app_mfa_roles_and_kite_login(people, fake):
    from research_private.kite.server import app
    secrets_ = {}
    c = TestClient(app)
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    r = c.post("/login", data={"username": "kini", "password": "wrong-password", "token": _tok(c, "/login")})
    assert "Wrong username or password" in r.text
    assert _signin(c, "kini", "admin-password-1", secrets_).status_code == 303
    assert "Family" in c.get("/").text and c.get("/admin").status_code == 200

    # password alone (new browser) can't re-enrol or get in
    c2 = TestClient(app)
    c2.post("/login", data={"username": "kini", "password": "admin-password-1", "token": _tok(c2, "/login")})
    assert c2.get("/mfa/setup", follow_redirects=False).headers["location"] == "/mfa"
    assert c2.get("/", follow_redirects=False).headers["location"] == "/login"

    s = TestClient(app)
    _signin(s, "spouse", "spouse-password", secrets_)
    assert s.get("/admin").status_code == 403 and s.get("/research").status_code == 403
    assert s.get("/captures").status_code == 403

    # Zerodha login is bound to the person who started it (state carries user + account)
    start = s.get("/kite/login", follow_redirects=False)
    from urllib.parse import parse_qs, unquote, urlparse
    state = parse_qs(unquote(parse_qs(urlparse(start.headers["location"]).query)["redirect_params"][0]))["state"][0]
    stolen = c.get(f"/kite/callback?request_token=rt99&status=success&state={state}")
    assert "wasn't started here" in html.unescape(stolen.text)            # admin can't finish spouse's login
    start = s.get("/kite/login", follow_redirects=False)
    state = parse_qs(unquote(parse_qs(urlparse(start.headers["location"]).query)["redirect_params"][0]))["state"][0]
    ok = s.get(f"/kite/callback?request_token=rt02&status=success&state={state}")
    assert "Zerodha connected" in ok.text


def test_private_app_rejects_outside_networks():
    from research_private.kite.server import app
    c = TestClient(app, client=("203.0.113.9", 5000))
    assert c.get("/login").status_code == 403
    assert TestClient(app, client=("100.101.1.2", 5000)).get("/login").status_code == 200   # Tailscale range


# ------------------------------------------------------------------ sentiment
class FakeLLM(llm.Provider):
    def complete_json(self, system, user, max_tokens=2000):
        ids = re.findall(r'id: "([a-z]+-\d+)"', user)
        return {"items": [{"id": i, "scores": [{"symbol": "INFY", "sentiment": 0.8, "relevance": 1.0,
                                                "event": "order_win"},
                                               {"symbol": "MADEUPCO", "sentiment": 1, "relevance": 1}]} for i in ids]}


def test_sentiment_scores_validates_tickers_and_decays():
    from invplat.db import Company, News, Session as PubSession, init_db as pub_init
    pub_init()
    now = dt.datetime.now(dt.timezone.utc)
    with PubSession() as s:
        if not s.get(Company, "INE009A01021"):
            s.add(Company(isin="INE009A01021", name="Infosys Limited", nse_symbol="INFY"))
        s.add(News(title="Infosys bags large deal", url=f"https://n.example/{now.timestamp()}", source="t",
                   published_at=now - dt.timedelta(days=3), symbols=["INFY"]))
        s.commit()
    prov = FakeLLM("fake", "m1")
    items = [i for i in sentiment.pending_items(prov.id, now - dt.timedelta(days=5))
             if "bags large deal" in i["text"]]                                 # only this test's headline
    assert sentiment.score(items, prov) == 1
    again = [i for i in sentiment.pending_items(prov.id, now - dt.timedelta(days=5)) if "bags large deal" in i["text"]]
    assert again == []                                                          # already scored: idempotent
    from research_private.kite.store import SentimentScore
    with Session() as s:
        syms = {r.symbol for r in s.query(SentimentScore)}
    assert "INFY" in syms and "MADEUPCO" not in syms                        # invented tickers dropped
    d = sentiment.daily(provider_id=prov.id)
    infy = d[d.symbol == "INFY"].sort_values("date")
    assert infy.sent.iloc[0] > 0.6                                          # strong positive on the day
    assert 0 < infy.sent.iloc[-1] < infy.sent.iloc[0]                       # fades as the news ages


def test_lexicon_fallback():
    lx = llm.get("lexicon")
    assert lx.score("Company beats estimates, profit surge") > 0 > lx.score("CFO resigns amid probe")


def test_provider_config_errors(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    with pytest.raises(ValueError, match="GEMINI_MODEL"):
        llm.get("gemini")
    with pytest.raises(ValueError):
        llm.get("unknown")
    assert llm.parse_json('```json\n{"a": 1}\n```') == {"a": 1}


# ------------------------------------------------------------------ live scoreboard
def test_tracker_logs_scores_and_gates_llm_weight():
    import pandas as pd
    dates = pd.bdate_range("2026-09-01", periods=60)
    up = pd.DataFrame({"date": dates, "close": [100 + i for i in range(60)]})
    preds = pd.DataFrame({"symbol": ["UPCO"], "close": [100.0], "p_up_5d": [0.7], "exp_pct_5d": [2.0],
                          "low_pct_5d": [-3.0], "high_pct_5d": [6.0]})
    for i in range(0, 40):
        d = dates[i].date()
        preds.loc[0, "close"] = float(up.close.iloc[i])
        tracker.log(preds, "quant", d, (5,))
        tracker.log(preds.assign(p_up_5d=0.45), "llm:fake", d, (5,))
    assert tracker.evaluate({"UPCO": up}) == 80
    sb = tracker.scoreboard()
    q = sb[(sb.source == "quant") & (sb.horizon == 5)].iloc[0]
    assert q.n == 40 and q.hit_rate == 1.0
    assert tracker.blend_weights(5) == {"quant": 1.0}                         # < MIN_MATURED: quant only


# ------------------------------------------------------------------ browser capture
def test_browser_capture_import_sanitises():
    folder = browser_capture.FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "2026-12-01.json").write_text(json.dumps({
        "date": "2026-12-01", "market": {"nifty_close": 24310.5, "notes": "flat"},
        "companies": [{"symbol": "TCS", "source": "screener", "pe": "28.1", "roce": 61.2, "evil": "<script>"},
                      {"symbol": "../../etc/passwd", "pe": 1}],
        "screens": [{"name": "Quality", "symbols": ["TCS", "INFY"]}], "tomorrow": ["Results: INFY"]}))
    assert browser_capture.run() >= 4
    day = browser_capture.latest_day()
    tcs = [d for src, sym, d in day["rows"] if sym == "TCS"][0]
    assert tcs["pe"] == 28.1 and "evil" not in tcs
    assert not any(sym and "/" in sym for _, sym, _ in day["rows"])
    assert {"TCS", "INFY"} <= browser_capture.screen_symbols(days=3650)


def test_subadmin_temporary_password_must_be_replaced(people, fake):
    """Admin adds a family member with a temporary password: after their authenticator is set up they
    must choose their own before reaching anything (trading, Zerodha login)."""
    from research_private.kite.server import app
    from research_private.kite.crypto import decrypt
    from research_private.kite.store import PrivateUser, Session
    with Session() as s:                                   # earlier tests may already have enrolled the admin
        secrets_ = {u.username: decrypt(u.totp_secret_enc) for u in s.query(PrivateUser) if u.mfa_enabled}
    admin = TestClient(app)
    _signin(admin, "kini", "admin-password-1", secrets_)
    page = admin.get("/admin")
    assert "<code>http://testserver/kite/callback</code>, which Kite will refuse" in page.text   # http, not localhost
    r = admin.post("/admin/users", data={"username": "parent", "password": "temporary-pw-123",
                                         "relation": "dependent_parent", "display_name": "Amma",
                                         "token": _tok(admin, "/admin")}, follow_redirects=False)
    assert r.status_code == 303
    p = TestClient(app)
    _signin(p, "parent", "temporary-pw-123", secrets_)
    for path in ("/", "/trade", "/kite/login"):
        assert p.get(path, follow_redirects=False).headers["location"] == "/password"
    bad = p.post("/password", data={"current": "temporary-pw-123", "new": "her own password 1",
                                    "confirm": "different password", "token": _tok(p, "/password")})
    assert "don't match" in html.unescape(bad.text)
    r = p.post("/password", data={"current": "temporary-pw-123", "new": "her own password 1",
                                  "confirm": "her own password 1", "token": _tok(p, "/password")}, follow_redirects=False)
    assert r.headers["location"] == "/"
    assert p.get("/", follow_redirects=False).status_code == 200
    with Session() as s:
        u = s.query(PrivateUser).filter_by(username="parent").one()
        assert not u.must_change_password and u.relation == "dependent_parent"
    assert accounts.verify_password("parent", "temporary-pw-123") is None   # temporary password is dead


def test_private_installer_admin_from_stdin_must_change(monkeypatch):
    """Installer passes the generated password on stdin and the admin must replace it."""
    import io
    import research_private.accounts as acc
    from research_private.kite import __main__ as kmain
    seen = {}
    monkeypatch.setattr(acc, "create_user", lambda *a, **k: seen.update(args=a, kw=k))
    monkeypatch.setattr("sys.stdin", io.StringIO("generated-private-pw\n"))
    monkeypatch.delenv("KAMAO_ADMIN_PASSWORD", raising=False)
    kmain.main(["create-admin", "owner", "--password-stdin"])
    assert seen["args"][:3] == ("owner", "generated-private-pw", "admin") and seen["kw"]["must_change"] is True
