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
    def order_history(self, oid): return [{"status": "COMPLETE", "filled_quantity": None}]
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


def test_manual_intraday_short_needs_permission_and_gets_a_buy_stop(people, fake, monkeypatch):
    admin, a1 = people["admin"], people["a1"]
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    login_kite(a1.id, fake)
    enable(a1.id, allow_intraday=True, allow_short=False, max_order_value=1e6, max_position_pct=100.0,
           max_short_value=50000.0)
    t = trading.Ticket(symbol="TCS", side="SELL", qty=10, price=100.0, product="MIS", stop_loss=101.5, target=97.0)
    pv = trading.preview(admin.id, t, now=MARKET)
    assert pv["short"] and any("Short selling is switched off" in p for p in pv["problems"])
    overnight = trading.preview(admin.id, trading.Ticket(symbol="TCS", side="SELL", qty=10, price=100.0), now=MARKET)
    assert any("short sale" in p for p in overnight["problems"])          # no holdings: no delivery sale
    enable(a1.id, allow_short=True)
    pv = trading.preview(admin.id, t, now=MARKET)
    assert pv["problems"] == [] and pv["confirm_token"]
    res = trading.confirm(admin.id, pv["confirm_token"])
    assert fake.orders[0]["transaction_type"] == "SELL" and fake.orders[0]["product"] == "MIS"
    stop = fake.orders[1]
    assert res["stop"] == {"sl_order": "ORD2"} and stop["transaction_type"] == "BUY" and stop["trigger_price"] == 101.5
    with Session() as s:
        s.get(KiteAccount, a1.id).allow_short = False                      # leave the account as other tests expect
        s.commit()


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
        if "Save your recovery codes" in r.text:                         # shown once after enrolment
            secret_holder[username + ":codes"] = re.findall(r'<code class="mono">([0-9a-f-]+)</code>', r.text)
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
    r = _signin(c, "kini", "admin-password-1", secrets_)
    assert r.status_code == 200 and len(secrets_["kini:codes"]) == 10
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


def test_private_app_optional_allowlist_uses_caddy_client_ip(monkeypatch):
    import ipaddress
    from research_private.kite import server
    app = server.app
    assert TestClient(app, client=("203.0.113.9", 5000)).get("/login").status_code == 200   # open by default
    monkeypatch.setattr(server, "NETS", [ipaddress.ip_network("198.51.100.0/24")])
    assert TestClient(app, client=("203.0.113.9", 5000)).get("/login").status_code == 403
    caddy = TestClient(app, client=("172.18.0.7", 5000))                   # Caddy on the Docker network
    assert caddy.get("/login", headers={"X-Forwarded-For": "198.51.100.20"}).status_code == 200
    assert caddy.get("/login", headers={"X-Forwarded-For": "198.51.100.20, 203.0.113.9"}).status_code == 403
    # a direct client can't claim an allowed address
    assert TestClient(app, client=("203.0.113.9", 5000)).get(
        "/login", headers={"X-Forwarded-For": "198.51.100.20"}).status_code == 403
    # Zerodha's servers always reach the postback (checksum decides) and health check
    outsider = TestClient(app, client=("203.0.113.9", 5000))
    assert outsider.post("/kite/postback", content=b"{}").status_code == 403
    assert outsider.get("/healthz").text == "ok"


def test_session_cookie_survives_zerodha_redirect():
    """SameSite=Strict would drop the cookie on the cross-site redirect back from kite.zerodha.com."""
    from research_private.kite.server import app
    r = TestClient(app).get("/login")
    cookie = r.headers["set-cookie"].lower()
    assert "samesite=lax" in cookie and "httponly" in cookie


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
    assert "<code>http://127.0.0.1:8765/kite/callback</code>" in page.text            # local dev fallback
    from research_private.kite import settings as ks
    old_url, ks.PRIVATE_PUBLIC_URL = ks.PRIVATE_PUBLIC_URL, "https://app.trade.digitrust.asia"
    try:
        text = admin.get("/admin").text
        assert "<code>https://app.trade.digitrust.asia/kite/callback</code>" in text
        assert "<code>https://app.trade.digitrust.asia/kite/postback</code>" in text
    finally:
        ks.PRIVATE_PUBLIC_URL = old_url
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


# ------------------------------------------------------------------ recovery, break-glass, emergency stop
def _admin_client(app):
    """Signed-in admin. Clears the replay marker first: several tests sign the admin in within one 30 s
    TOTP window, which the app (correctly) rejects as a replayed code."""
    from research_private.kite.crypto import decrypt
    with Session() as s:
        u = s.query(PrivateUser).filter_by(username="kini").one()
        u.mfa_last_step = None
        s.commit()
        holder = {x.username: decrypt(x.totp_secret_enc) for x in s.query(PrivateUser) if x.mfa_enabled}
    c = TestClient(app)
    if "kini" in holder:
        c.post("/login", data={"username": "kini", "password": "admin-password-1", "token": _tok(c, "/login")})
        c.post("/mfa", data={"code": pyotp.TOTP(holder["kini"]).now(), "token": _tok(c, "/mfa")})
    else:
        _signin(c, "kini", "admin-password-1", holder)
    assert c.get("/admin", follow_redirects=False).status_code == 200
    return c, holder


def test_recovery_code_signs_in_once_and_admin_can_reset_family(people, fake):
    from research_private.kite.server import app
    sp = accounts.find_user("spouse")
    accounts.reset_mfa(sp.id)                                               # root: start clean
    holder = {}
    c = TestClient(app)
    r = _signin(c, "spouse", "spouse-password", holder)
    codes = holder["spouse:codes"]
    assert "Save your recovery codes" in r.text and len(codes) == 10 and len(set(codes)) == 10
    with Session() as s:
        stored = s.get(PrivateUser, sp.id).recovery_hashes
    assert len(stored) == 10 and codes[0] not in str(stored)               # only hashes kept
    lost = TestClient(app)                                                   # new phone-less device
    lost.post("/login", data={"username": "spouse", "password": "spouse-password", "token": _tok(lost, "/login")})
    r = lost.post("/mfa", data={"code": codes[0], "token": _tok(lost, "/mfa")}, follow_redirects=False)
    assert r.status_code == 303 and lost.get("/", follow_redirects=False).status_code == 200
    again = TestClient(app)
    again.post("/login", data={"username": "spouse", "password": "spouse-password", "token": _tok(again, "/login")})
    assert "didn't work" in html.unescape(again.post("/mfa", data={"code": codes[0], "token": _tok(again, "/mfa")}).text)

    admin, _ = _admin_client(app)
    r = admin.post(f"/admin/users/{sp.id}/reset-mfa", data={"token": _tok(admin, "/admin")})
    assert "Authenticator removed" in r.text
    assert lost.get("/", follow_redirects=False).headers["location"] == "/login"   # their sessions ended
    r = admin.post(f"/admin/users/{sp.id}/temp-password", data={"token": _tok(admin, "/admin")})
    temp = re.search(r"\): (\S+) —", html.unescape(r.text))[1]
    assert accounts.verify_password("spouse", "spouse-password") is None and accounts.verify_password("spouse", temp)
    actions = [e.action for e in accounts.recent_audit(10)]
    assert {"reset_mfa", "temp_password", "recovery_code_used"} <= set(actions)
    # the admin can't use family-recovery on themselves via the web, and family can't recover anyone
    with pytest.raises(accounts.NotAllowed):
        accounts.reset_mfa(people["admin"].id, people["admin"])
    with pytest.raises(accounts.NotAllowed):
        accounts.set_temp_password(people["admin"].id, accounts.find_user("spouse"))
    # put the fixture password back for later tests
    with Session() as s:
        u = s.get(PrivateUser, sp.id)
        u.password_hash, u.must_change_password = accounts._hash("spouse-password"), False
        s.commit()


def test_breakglass_window_powers_and_limits(people, fake, monkeypatch):
    from research_private.kite.server import app
    with pytest.raises(accounts.NotAllowed):
        accounts.create_user("breakglass", "some-password-1", "subadmin", relation="spouse")   # reserved name
    with pytest.raises(accounts.NotAllowed):
        accounts.activate_breakglass(600)                                  # window capped
    assert TestClient(app).post("/login", data={"username": "breakglass", "password": "x" * 20,
                                                "token": "t"}).status_code in (200, 400, 403)
    pw = accounts.activate_breakglass(30)
    bg = TestClient(app)
    bg.post("/login", data={"username": "breakglass", "password": pw, "token": _tok(bg, "/login")})
    page = bg.get("/mfa/setup")
    assert "Set up your authenticator" in page.text                      # fresh authenticator every activation
    secret = re.search(r"Key: <code>([A-Z2-7]+)</code>", page.text)[1]
    r = bg.post("/mfa/setup", data={"code": pyotp.TOTP(secret).now(), "token": _tok(bg, "/mfa/setup")},
                follow_redirects=False)
    assert r.headers["location"] == "/breakglass"                         # no recovery codes for a temporary account
    assert "Break-glass session" in bg.get("/breakglass").text
    for path in ("/", "/trade", "/orders", "/kite/login", "/research", "/ideas", "/admin", "/captures"):
        assert bg.get(path, follow_redirects=False).headers["location"] == "/breakglass", path
    r = bg.post("/admin/accounts", data={"owner_id": people["admin"].id, "label": "x", "api_key": "k", "api_secret": "s",
                                        "family_confirmed": "yes", "token": _tok(bg, "/breakglass")},
                follow_redirects=False)
    assert r.headers["location"] == "/breakglass"                         # can't link Zerodha apps

    # recover the admin (lost phone + forgotten password)
    admin_id = people["admin"].id
    assert "Authenticator removed" in bg.post(f"/admin/users/{admin_id}/reset-mfa",
                                              data={"token": _tok(bg, "/breakglass")}).text
    r = bg.post(f"/admin/users/{admin_id}/temp-password", data={"token": _tok(bg, "/breakglass")})
    assert "Temporary password" in r.text
    # emergency stop
    enable(people["a1"].id)
    enable(people["a2"].id)
    r = bg.post("/admin/emergency-stop", data={"reason": "phone stolen", "token": _tok(bg, "/breakglass")})
    assert "switched off on 2 account" in r.text
    with Session() as s:
        assert not any(a.trading_enabled for a in s.query(KiteAccount))
    log = {(e.actor, e.action) for e in accounts.recent_audit(20)}
    for action in ("reset_mfa", "temp_password", "emergency_stop"):
        assert ("breakglass", action) in log
    assert ("root (server CLI)", "breakglass_on") in log

    # window closes -> session ends immediately, and the password stops working
    with Session() as s:
        u = s.query(PrivateUser).filter_by(username="breakglass").one()
        u.expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
        s.commit()
    assert bg.get("/breakglass", follow_redirects=False).headers["location"] == "/login"
    assert accounts.verify_password("breakglass", pw) is None
    # off, and status from the CLI
    pw2 = accounts.activate_breakglass(10)
    assert accounts.verify_password("breakglass", pw) is None and accounts.verify_password("breakglass", pw2)
    assert accounts.deactivate_breakglass() and accounts.verify_password("breakglass", pw2) is None
    # restore the admin for later tests (root path)
    with Session() as s:
        u = s.get(PrivateUser, admin_id)
        u.password_hash, u.must_change_password = accounts._hash("admin-password-1"), False
        s.commit()


def test_admin_sees_breakglass_banner_and_audit(people, fake):
    from research_private.kite.server import app
    accounts.activate_breakglass(5)
    accounts.deactivate_breakglass()
    c, _ = _admin_client(app)
    page = html.unescape(c.get("/admin").text)
    assert "Break-glass was used in the last 7 days" in page and "Activity log" in page
    assert "breakglass_on" in page and ">breakglass<" not in page.split("Activity log")[0]   # not listed as a person


def test_emergency_stop_blocks_confirm_of_earlier_preview(people, fake, monkeypatch):
    admin, a1 = people["admin"], people["a1"]
    login_kite(a1.id, fake)
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    enable(a1.id, max_order_value=50000)
    t = trading.Ticket(symbol="TCS", side="BUY", qty=1, price=100.0)
    pv = trading.preview(admin.id, t, now=MARKET)
    assert pv["confirm_token"]
    sent = len(fake.orders)
    assert accounts.emergency_stop(None, "test") >= 1
    with pytest.raises(trading.TradeRefused, match="switched off after your preview"):
        trading.confirm(admin.id, pv["confirm_token"])
    assert len(fake.orders) == sent                                        # nothing reached Zerodha


def test_root_cli_commands(people, capsys):
    from research_private.kite import __main__ as kmain
    with pytest.raises(SystemExit) as e:
        kmain.main(["breakglass", "on", "--minutes", "15"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and "password:" in out and "Break-glass ON for 15 minutes" in out
    with pytest.raises(SystemExit):
        kmain.main(["breakglass", "status"])
    assert "ON until" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        kmain.main(["breakglass", "off"])
    with pytest.raises(SystemExit):
        kmain.main(["reset-password", "spouse"])
    assert "Temporary password for spouse" in capsys.readouterr().out.split("OFF")[-1]
    with pytest.raises(SystemExit) as e:
        kmain.main(["reset-mfa", "nobody"])
    assert e.value.code == 2
    with pytest.raises(SystemExit):
        kmain.main(["audit", "--limit", "5"])
    assert "root (server CLI)" in capsys.readouterr().out
    with Session() as s:                                                    # restore fixture password
        u = s.query(PrivateUser).filter_by(username="spouse").one()
        u.password_hash, u.must_change_password = accounts._hash("spouse-password"), False
        s.commit()


# ------------------------------------------------------------------ Kite postback
def test_postback_needs_valid_checksum_and_is_recorded_once():
    import hashlib
    from research_private.kite import postback
    from research_private.kite.server import app
    from research_private.kite.store import KiteSession, OrderUpdate
    init_db()
    with Session() as s:                                  # admin's default app has logged in as ZX99
        s.add(KiteSession(account_id=None, user_id="ZX99", login_time=dt.datetime.now(dt.timezone.utc),
                          expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1), token_encrypted="x"))
        s.commit()
    body = {"user_id": "ZX99", "order_id": "2412030001", "order_timestamp": "2026-12-03 10:15:00",
            "status": "COMPLETE", "tradingsymbol": "INFY", "transaction_type": "BUY", "quantity": 5,
            "filled_quantity": 5, "average_price": 1510.5}
    c = TestClient(app, client=("203.0.113.50", 443))
    bad = dict(body, checksum=hashlib.sha256(b"forged").hexdigest())
    assert c.post("/kite/postback", json=bad).status_code == 403
    assert c.post("/kite/postback", json=dict(body, user_id="NOBODY", checksum="x")).status_code == 403
    assert c.post("/kite/postback", content=b"not json").status_code == 400
    assert c.post("/kite/postback", content=b"x" * (postback.MAX_BYTES + 1)).status_code == 413
    good = dict(body, checksum=postback.checksum(body["order_id"], body["order_timestamp"], ksettings.KITE_API_SECRET))
    assert c.post("/kite/postback", json=good).json() == {"ok": True}
    assert c.post("/kite/postback", json=good).status_code == 200            # Zerodha retry: no duplicate
    with Session() as s:
        rows = s.query(OrderUpdate).filter_by(order_id="2412030001").all()
    assert len(rows) == 1 and rows[0].account_id is None and rows[0].status == "COMPLETE"
    assert rows[0].average_price == 1510.5 and "checksum" not in rows[0].payload
    # a family member's app: verified with that account's own secret, never the admin's
    from research_private.kite.crypto import encrypt
    with Session() as s:
        owner = s.query(PrivateUser).filter(PrivateUser.role != "admin").first()
        if owner is None:
            pytest.skip("no sub-admin created earlier in this module")
        acct = s.query(KiteAccount).filter_by(owner_id=owner.id).first()
        if acct is None:
            acct = KiteAccount(owner_id=owner.id, label="fam", api_key="fk", api_secret_enc=encrypt("fam-secret"))
            s.add(acct)
        acct.kite_user_id, acct.api_secret_enc = "FM01", encrypt("fam-secret")
        s.commit()
        acct_id = acct.id
    fam = dict(body, user_id="FM01", order_id="2412030002")
    assert c.post("/kite/postback", json=dict(fam, checksum=postback.checksum(fam["order_id"], fam["order_timestamp"],
                                                                                ksettings.KITE_API_SECRET))).status_code == 403
    ok = dict(fam, checksum=postback.checksum(fam["order_id"], fam["order_timestamp"], "fam-secret"))
    assert c.post("/kite/postback", json=ok).status_code == 200
    with Session() as s:
        assert s.query(OrderUpdate).filter_by(order_id="2412030002").one().account_id == acct_id


# ------------------------------------------------------------------ recommendations page
def test_recommendations_page_run_and_paste(people, fake, monkeypatch):
    from research_private.kite import server
    from research_private.kite.store import Recommendation
    server._tries.clear()                    # earlier tests' sign-ins share the test client's address
    admin, _ = _admin_client(server.app)
    day = dt.date(2026, 12, 2)
    with Session() as s:
        s.query(Recommendation).filter_by(run_on=day).delete()
        s.add(Recommendation(run_on=day, horizon="short", rank=1, symbol="BREAKER", score=78.0, close=210.0, entry=210.0,
                             stop=200.0, target=230.0, rr=2.0, hold_days=10, qty=50, p_up=0.61, exp_pct=1.8,
                             setups=["breakout_volume"], reasons=["20-day breakout on volume: closed above its 20-day high"],
                             flags=["event risk: results on 05 Dec"],
                             facts={"sma50": 200, "sma150": 195, "sma200": 190, "rsi14": 64, "atr_pct": 2.1, "vol_ratio": 3.2,
                                    "lo52": 150, "hi52": 212, "rs_6m": 0.12, "fund_score": None, "value_cr": 40},
                             llm={"anthropic:test": {"verdict": "take", "conviction": 4, "p_up": 0.6, "thesis": "Clean base breakout.",
                                                     "risks": ["results next week"], "plan_ok": True, "plan_note": ""}},
                             idea_id=None))
        s.commit()
    s2 = Session()
    s2.query(Recommendation).filter(Recommendation.run_on > day).delete()
    s2.commit()
    s2.close()
    page = admin.get("/recommendations").text
    assert "BREAKER" in html.unescape(page) and "Trade this plan" in page and "Clean base breakout." in page
    assert "price=210.0&stop=200.0&target=230.0" in page and "event risk" in page
    assert '<a href="/recommendations" class="on">Recommendations</a>' in page        # menu marks the current page
    assert '<summary class="on">Research</summary>' in page
    # admin-only actions: run now (background) and paste a Chartink list
    started = []
    monkeypatch.setattr(server, "_run_scan", lambda mode="swing": started.append(mode))
    r = admin.post("/recommendations/run", data={"token": _tok(admin, "/recommendations")}, follow_redirects=False)
    assert r.headers["location"] == "/recommendations?tab=short"
    server._SCAN["running"] = False
    r = admin.post("/recommendations/list", data={"name": "Chartink BO", "symbols": "TATAMOTORS, POLYCAB",
                                                  "token": _tok(admin, "/recommendations")})
    assert "Added 2 symbols" in r.text
    assert admin.post("/recommendations/run", data={}).status_code == 400            # CSRF


# ------------------------------------------------------------------ Chartink alert webhook
def test_chartink_webhook(people, monkeypatch):
    from research_private import chartink, recommend
    from research_private.kite import server
    server._tries.clear()
    secret = "c" * 48
    c = TestClient(server.app, client=("203.0.113.77", 443))          # Chartink's servers, not on any allowlist
    payload = {"stocks": "SEPOWER,ASTEC,500180,<script>", "trigger_prices": "3.75,541.8,1,2", "triggered_at": "2:34 pm",
               "scan_name": "Short term breakouts!", "scan_url": "short-term-breakouts", "alert_name": "Alert for STB"}
    monkeypatch.setattr(ksettings, "CHARTINK_WEBHOOK_SECRET", "")
    assert c.post(f"/hooks/chartink/{secret}", json=payload).status_code == 404       # not configured
    monkeypatch.setattr(ksettings, "CHARTINK_WEBHOOK_SECRET", secret)
    assert c.post("/hooks/chartink/wrong-secret", json=payload).status_code == 404
    import ipaddress
    monkeypatch.setattr(server, "NETS", [ipaddress.ip_network("198.51.100.0/24")])   # allowlist on: hook still open
    r = c.post(f"/hooks/chartink/{secret}", json=payload)
    assert r.status_code == 200 and r.json() == {"ok": True, "stocks": 2, "rescan": None}   # digits / junk dropped; swing: no live rescan
    form = "stocks=KPITTECH&trigger_prices=1500.5&triggered_at=3%3A05+pm&scan_name=Short+term+breakouts%21"
    r = c.post(f"/hooks/chartink/{secret}", content=form.encode(),
               headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.json()["stocks"] == 1
    assert c.post(f"/hooks/chartink/{secret}", content=b"x" * 70_000).status_code == 413
    lists = recommend.lists_map()
    assert lists["CK Short term breakouts"] >= {"SEPOWER", "ASTEC", "KPITTECH"}
    hits = chartink.today_hits()
    assert hits[0]["symbol"] == "KPITTECH" and hits[0]["price"] == 1500.5 and hits[-1]["at"] == "2:34 pm"
    monkeypatch.setattr(server, "NETS", [])
    admin, _ = _admin_client(server.app)
    monkeypatch.setattr(ksettings, "PRIVATE_PUBLIC_URL", "https://app.trade.digitrust.asia")
    page = admin.get("/recommendations").text
    assert f"https://app.trade.digitrust.asia/hooks/chartink/{secret}" in page and "Chartink alerts today" in page


def test_root_set_admin_username_and_password(people, capsys, monkeypatch):
    import io
    from research_private.kite import __main__ as kmain
    with Session() as s:
        before = s.query(PrivateUser).filter_by(role="admin").one()
        epoch, mfa = before.session_epoch or 0, before.mfa_enabled
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    with pytest.raises(SystemExit) as e:
        kmain.main(["set-admin", "kini"])
    assert e.value.code == 1 and "12-72" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("spouse-password\n"))
    with pytest.raises(SystemExit):
        kmain.main(["set-admin", "spouse"])                               # someone else's username
    assert "belongs to someone else" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("kini's own new pw 42\n"))
    kmain.main(["set-admin", "Kini"])
    assert "updated" in capsys.readouterr().out
    with Session() as s:
        after = s.query(PrivateUser).filter_by(role="admin").one()
        assert after.username == "kini" and after.session_epoch == epoch + 1 and after.mfa_enabled == mfa
        assert not after.must_change_password
    assert accounts.verify_password("kini", "kini's own new pw 42")
    with Session() as s:                                                  # restore the fixture password
        u = s.query(PrivateUser).filter_by(username="kini").one()
        u.password_hash = accounts._hash("admin-password-1")
        s.commit()


def test_day_trade_and_btst_tabs_prefill_the_ticket(people, fake, monkeypatch):
    from research_private.kite import server
    from research_private.kite.store import Recommendation
    server._tries.clear()
    admin, _ = _admin_client(server.app)
    day = dt.date(2026, 12, 10)
    with Session() as s:
        s.query(Recommendation).filter_by(run_on=day).delete()
        for h, sym, hold in (("intraday", "GAPPER", 0), ("btst", "STRONG", 1)):
            s.add(Recommendation(run_on=day, horizon=h, rank=1, symbol=sym, score=70.0, close=100.0, entry=100.0, stop=98.5,
                                 target=103.0, rr=2.0, hold_days=hold, qty=10, p_up=None, exp_pct=None, setups=["x"],
                                 reasons=["Gap up and holding: opened +2.0% higher"], flags=[],
                                 facts={"open": 102, "high": 104, "low": 101.5, "vwap": 103.0, "chg_pct": 3.9, "gap_pct": 2.0,
                                        "rel_vol": 9.0, "prev_high": 101, "high20": 103, "atr_pct": 1.8},
                                 llm={}, idea_id=None))
        s.commit()
    page = admin.get("/recommendations?tab=intraday").text
    assert "GAPPER" in page and "product=MIS" in page and "today, exit by 15:15" in page and "09:25" in page
    page = admin.get("/recommendations?tab=btst").text
    assert "STRONG" in page and "product=CNC" in page and "sell tomorrow" in page
    ticket = admin.get("/trade?symbol=GAPPER&price=100&stop=98.5&target=103&product=MIS").text
    assert '<option value="MIS" selected>' in ticket
    started = []
    monkeypatch.setattr(server, "_run_scan", lambda mode="swing": started.append(mode))
    r = admin.post("/recommendations/run", data={"mode": "btst", "token": _tok(admin, "/recommendations?tab=btst")},
                   follow_redirects=False)
    assert r.headers["location"] == "/recommendations?tab=btst"
    for st in server._SCANS.values():
        st["running"] = False


# ------------------------------------------------------------------ Autopilot + screener pages
def test_autopilot_and_screener_pages(people, fake, monkeypatch):
    from research_private import autopilot, screens
    from research_private.kite import server
    from research_private.kite.store import AutoPosition, Screen
    server._tries.clear()
    admin, _ = _admin_client(server.app)
    page = admin.get("/autopilot").text
    assert "Autopilot" in page and "Strategy lab" in page and "Live trading on" in page and "Run the lab now" in page
    home = admin.get("/").text
    assert 'href="/autopilot"' in home and 'href="/screeners"' in home
    tok = _tok(admin, "/autopilot")
    # live needs the explicit confirmation box; inputs are bounded
    r = admin.post("/autopilot/settings", data={"token": tok, "pot": "50000", "risk": "9", "live_on": "yes",
                                               "paper_on": "yes", "styles": ["swing", "btst"]})
    assert "Tick the box" in r.text and not autopilot.state().live_on
    admin.post("/autopilot/settings", data={"token": tok, "pot": "50000", "risk": "9", "daily": "3", "drawdown": "10",
                                           "max_positions": "5", "live_on": "yes", "understand": "yes",
                                           "paper_on": "yes", "styles": ["swing", "btst", "bogus"]})
    st = autopilot.state()
    assert st.live_on and st.risk_per_trade_pct == 1.0 and st.styles == ["swing", "btst"] and st.live_fraction == 0.10
    autopilot.update(live_on=False)
    # intraday shorts: their own limits (bounded) and a separate real-money confirmation
    page = admin.get("/autopilot").text
    assert "Intraday shorts" in page and "Max open shorts" in page and "Real-money shorts" in page
    base = {"token": tok, "pot": "50000", "risk": "0.5", "daily": "3", "drawdown": "10", "max_positions": "5",
            "paper_on": "yes", "styles": ["swing"], "shorts_paper": "yes"}
    r = admin.post("/autopilot/settings", data={**base, "shorts_live": "yes"})
    assert "short risk" in r.text and not autopilot.state().shorts_live
    admin.post("/autopilot/settings", data={**base, "shorts_live": "yes", "understand_shorts": "yes", "short_risk": "5",
                                           "max_shorts": "9", "short_exposure": "90", "short_daily": "0.5"})
    st = autopilot.state()
    assert st.shorts_live and st.shorts_paper and st.short_risk_pct == 1.0 and st.max_shorts == 3
    assert st.short_exposure_pct == 50.0 and st.short_daily_loss_pct == 0.5
    autopilot.update(shorts_live=False)
    # a paper position closes from the page
    with Session() as s:
        p = AutoPosition(mode="paper", style="swing", strategy="swing_breakout", symbol="PAPERCO", product="CNC", qty=10,
                         entry=100.0, stop=95.0, target=110.0, opened_on=dt.date(2026, 12, 2),
                         exit_by=dt.date(2026, 12, 16), status="open")
        s.add(p)
        s.commit()
        pid = p.id
    assert "PAPERCO" in admin.get("/autopilot").text
    r = admin.post(f"/autopilot/close/{pid}", data={"token": _tok(admin, "/autopilot")})
    with Session() as s:
        p = s.get(AutoPosition, pid)
        assert p.status == "closed" and p.exit_reason == "manual" and p.pnl is not None
    assert admin.post("/autopilot/lab", data={}).status_code == 400                     # CSRF
    # screeners: preset, custom builder, bad input
    tok = _tok(admin, "/screeners")
    name = next(iter(screens.PRESETS))
    admin.post("/screeners", data={"token": tok, "preset": name})
    r = admin.post("/screeners", data={"token": tok, "name": "My tight base", "left0": "close", "op0": ">=",
                                       "right0": "", "rightnum0": "", "mult0": "1"})
    assert "error" in r.text.lower() or "number" in r.text.lower()
    admin.post("/screeners", data={"token": tok, "name": "My tight base", "left0": "close", "op0": ">", "right0": "sma50",
                                   "mult0": "1", "left1": "vol_ratio", "op1": ">=", "rightnum1": "2", "mult1": "1"})
    with Session() as s:
        names = {x.name for x in s.query(Screen).all()}
    assert {name, "My tight base"} <= names
    page = admin.get("/screeners").text
    assert "My tight base" in page and "Backtest" in page
    sid = next(sc.id for sc in screens.all_screens() if sc.name == "My tight base")
    admin.post(f"/screeners/{sid}/toggle", data={"token": _tok(admin, "/screeners")})
    assert not next(sc for sc in screens.all_screens() if sc.id == sid).active
    admin.post(f"/screeners/{sid}/delete", data={"token": _tok(admin, "/screeners")})
    assert sid not in {sc.id for sc in screens.all_screens()}
    with Session() as s:                                   # active screens would join later tests' scans
        s.query(Screen).delete()
        s.query(AutoPosition).delete()
        s.commit()
    autopilot.update(live_on=False, styles=list(autopilot.STYLE_CAP))


def test_dhan_link_login_guard_and_pages(people, fake, monkeypatch):
    from research_private import dhan
    from research_private.kite import server
    from research_private.kite.store import DhanAccount
    server._tries.clear()
    admin, _ = _admin_client(server.app)
    page = admin.get("/admin").text
    assert "Link a Dhan account" in page and "/dhan/callback" in page
    tok = _tok(admin, "/admin")
    me_id = next(x.id for x in accounts.users() if x.role == "admin")
    r = admin.post("/admin/dhan", data={"token": tok, "owner_id": me_id, "label": "My Dhan", "client_id": "abc",
                                        "api_key": "k", "api_secret": "s"})
    assert "client ID is a number" in r.text
    admin.post("/admin/dhan", data={"token": tok, "owner_id": me_id, "label": "My Dhan", "client_id": "1100001234",
                                    "api_key": "k", "api_secret": "s"})
    with Session() as s:
        a = s.query(DhanAccount).filter_by(owner_id=me_id).one()
        assert a.api_secret_enc != "s" and not a.trading_enabled
        aid = a.id
    home = admin.get("/").text
    assert "Log in to Dhan" in home
    # the callback only completes a login this same person started here
    assert "wasn't started here" in html.unescape(admin.get("/dhan/callback?tokenId=t1").text)
    monkeypatch.setattr(dhan, "login_url", lambda account_id, session=None: "https://auth.dhan.co/login/consentApp-login?consentAppId=c1")
    r = admin.get("/dhan/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://auth.dhan.co/")
    got = {}
    monkeypatch.setattr(dhan, "complete_login", lambda account_id, token_id: got.update(a=account_id, t=token_id) or
                        {"client_id": "1100001234", "expires_at": dt.datetime(2026, 12, 8, 9, 0, tzinfo=dt.timezone.utc)})
    assert "Dhan connected (1100001234)" in admin.get("/dhan/callback?tokenId=t1").text and got == {"a": aid, "t": "t1"}
    assert "wasn't started here" in html.unescape(admin.get("/dhan/callback?tokenId=t1").text)    # single use
    trade = admin.get("/trade?broker=dhan&symbol=INFY").text
    assert 'name="broker" value="dhan"' in trade and "Zerodha's quotes" in html.unescape(trade)
    # limits form per broker; emergency stop covers Dhan too
    admin.post(f"/admin/accounts/{aid}", data={"token": _tok(admin, "/admin"), "broker": "dhan", "trading_enabled": "yes",
                                               "max_order_value": "50000", "max_orders_per_day": "10",
                                               "max_position_pct": "10", "risk_per_trade_pct": "1"})
    with Session() as s:
        assert s.get(DhanAccount, aid).trading_enabled
    accounts.emergency_stop(None, "test")
    with Session() as s:
        assert not s.get(DhanAccount, aid).trading_enabled
        s.query(DhanAccount).filter_by(id=aid).delete()
        s.commit()
def test_menu_groups_pages_by_role(people, fake):
    """Compact menus: Trade / Research / Autopilot plus an account menu; family members see only what they may use."""
    from research_private.kite import server
    server._tries.clear()
    admin, _ = _admin_client(server.app)
    home = admin.get("/").text
    for label in ("Trade", "Research", "Autopilot"):
        assert f">{label}</summary>" in home
    for href in ("/trade", "/orders", "/recommendations", "/ideas", "/review", "/research", "/screeners", "/captures",
                 "/autopilot", "/learning", "/admin", "/password"):
        assert f'href="{href}"' in home
    assert home.count("<details") == 4 and 'action="/logout"' in home


def test_ticket_says_why_it_is_preview_only_and_stops_wait_for_the_fill(people, fake, monkeypatch):
    from research_private.kite import server
    from research_private.kite.store import PendingStop
    server._tries.clear()
    admin, _ = _admin_client(server.app)
    a1 = people["a1"]
    login_kite(a1.id, fake)
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", False)
    with Session() as s:
        s.get(KiteAccount, a1.id).trading_enabled = False
        s.commit()
    page = admin.get("/trade?symbol=TCS").text
    assert "Preview only right now" in page and "KITE_ALLOW_ORDERS=1" in page and "Trading enabled" in page
    assert "Trading is off because" in admin.get("/").text
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    enable(a1.id, allow_intraday=True, max_order_value=1e6, max_position_pct=100.0)
    page = admin.get("/trade?symbol=TCS").text
    assert "Preview only right now" not in page and "Confirm" in page
    # intraday only in market hours (the stop can't be placed on an after-market order)
    night = dt.datetime(2026, 12, 2, 21, 0, tzinfo=IST)
    t = trading.Ticket(symbol="TCS", side="BUY", qty=1, price=100.0, product="MIS", stop_loss=99.0)
    assert any("market hours" in p for p in trading.preview(people["admin"].id, t, now=night)["problems"])
    # an unfilled entry: the stop waits, then goes in once filled; a rejected entry gets none
    states = {"ORD1": "OPEN"}
    monkeypatch.setattr(fake, "order_history", lambda oid: [{"status": states.get(oid, "OPEN"), "filled_quantity": 1}],
                        raising=False)
    n0 = len(fake.orders)
    pv = trading.preview(people["admin"].id, t, now=MARKET)
    res = trading.confirm(people["admin"].id, pv["confirm_token"])
    assert res["stop"] == {"pending": True} and len(fake.orders) == n0 + 1          # entry only, no SL yet
    oid = res["order_id"]
    with Session() as s:
        s.query(PendingStop).filter_by(order_id=oid).update({"created_at": MARKET})
        s.commit()
    clients = {("zerodha", a1.id): fake}
    trading.attach_pending_stops(now=MARKET + dt.timedelta(minutes=1), clients=clients)
    assert len(fake.orders) == n0 + 1
    states[oid] = "COMPLETE"
    trading.attach_pending_stops(now=MARKET + dt.timedelta(minutes=2), clients=clients)
    assert fake.orders[-1]["order_type"] == "SL" and fake.orders[-1]["transaction_type"] == "SELL"
    with Session() as s:
        assert s.query(PendingStop).filter_by(order_id=oid).one().status == "placed"
    pv = trading.preview(people["admin"].id, t, now=MARKET)
    res = trading.confirm(people["admin"].id, pv["confirm_token"])
    states[res["order_id"]] = "REJECTED"
    with Session() as s:
        s.query(PendingStop).filter_by(order_id=res["order_id"]).update({"created_at": MARKET})
        s.commit()
    n1 = len(fake.orders)
    trading.attach_pending_stops(now=MARKET + dt.timedelta(minutes=3), clients=clients)
    with Session() as s:
        assert s.query(PendingStop).filter_by(order_id=res["order_id"]).one().status == "dropped"
    assert len(fake.orders) == n1


def test_market_data_app_has_its_own_login_when_the_account_uses_another_app(people, fake, monkeypatch):
    """Orders through the account's own (maybe free) app, prices through the paid app in kamao.env."""
    from research_private.kite import auth, server
    from research_private.kite.store import KiteSession
    server._tries.clear()
    with Session() as s:
        s.query(KiteSession).filter(KiteSession.account_id.is_(None)).delete()
        s.commit()
    admin, _ = _admin_client(server.app)
    home = admin.get("/").text
    assert "Market data login" in home and "…k" in home and "Log in for market data" in home      # env key "k"
    assert "API key …k1" in home                                                          # the account's own app
    r = admin.get("/kite/login?app_=data", follow_redirects=False)
    assert r.status_code in (302, 307) and "kite.zerodha.com/connect/login" in r.headers["location"]
    state = re.search(r"state%3D([^&]+)", r.headers["location"])[1]
    assert server._LOGIN_STATES[state][2] is None                                          # stored as the env app
    auth.complete_login("rtdata", None, client=fake)
    assert auth.data_app()["logged_in"] and auth.data_account() is None                    # scans now use the env app
    assert "Market data connected" in admin.get("/").text
    spouse_c = TestClient(server.app)
    assert spouse_c.get("/kite/login?app_=data", follow_redirects=False).status_code in (302, 303, 401, 403)
    with Session() as s:
        s.query(KiteSession).filter(KiteSession.account_id.is_(None)).delete()
        s.commit()


def test_preview_with_a_free_plan_account_app_uses_the_data_app_for_prices(people, fake, monkeypatch):
    """The account's own Kite app may be the free Personal plan (orders yes, prices no): preview must not crash."""
    from research_private.kite import server
    monkeypatch.setattr(ksettings, "KITE_ALLOW_ORDERS", True)
    a1 = people["a1"]
    login_kite(a1.id, fake)
    enable(a1.id, allow_intraday=True, max_order_value=1e6, max_position_pct=100.0)

    class NoData(type(fake)):
        def quote(self, keys):
            raise PermissionError("Insufficient permission for that call.")

    free = NoData()
    monkeypatch.setattr(trading, "client", lambda broker, acct_id, allow_orders=False: free)
    monkeypatch.setattr(trading, "get_client", lambda *a, **k: fake)            # the paid data app
    t = trading.Ticket(symbol="TCS", side="BUY", qty=1, price=100.0, stop_loss=95.0)
    pv = trading.preview(people["admin"].id, t, now=MARKET)
    assert pv["ltp"] and "confirm_token" in pv
    monkeypatch.setattr(trading, "get_client", lambda *a, **k: free)           # no data app logged in either
    with pytest.raises(trading.TradeRefused, match="Log in for market data"):
        trading.preview(people["admin"].id, t, now=MARKET)
    server._tries.clear()
    admin, _ = _admin_client(server.app)
    r = admin.post("/trade/preview", data={"token": _tok(admin, "/trade"), "symbol": "TCS", "side": "BUY", "qty": "1",
                                           "order_type": "LIMIT", "price": "100", "product": "CNC", "stop_loss": "95"})
    assert r.status_code == 200 and "Order not previewed" in r.text
    monkeypatch.setattr(trading, "preview", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = admin.post("/trade/preview", data={"token": _tok(admin, "/trade"), "symbol": "TCS", "qty": "1"})
    assert r.status_code == 200 and "RuntimeError" in r.text                     # never a bare 500


def test_live_prices_endpoint_and_page_hooks(people, fake, monkeypatch):
    from research_private.kite import server
    server._tries.clear()
    server._QUOTE_CACHE.update(at=0.0, prices={}, error=None, stamp="")
    calls = []

    class Data:
        def ltp(self, keys):
            calls.append(list(keys))
            return {k: {"last_price": 101.5} for k in keys}

    monkeypatch.setattr("research_private.kite.client.get_client", lambda *a, **k: Data())
    admin, _ = _admin_client(server.app)
    r = admin.get("/api/quotes?s=TCS,infy,BAD SYMBOL!,TCS").json()
    assert r["prices"] == {"TCS": 101.5, "INFY": 101.5} and r["error"] is None and r["at"]
    admin.get("/api/quotes?s=TCS")
    assert len(calls) == 1                                                      # cached for 15 s
    js = admin.get("/static/live.js")
    assert js.status_code == 200 and "data-live" in js.text and "javascript" in js.headers["content-type"]
    assert '<script src="/static/live.js"' in admin.get("/autopilot").text
    assert TestClient(server.app).get("/api/quotes?s=TCS", follow_redirects=False).status_code in (302, 303, 401)
    server._QUOTE_CACHE.update(at=0.0, prices={})

    def down(*a, **k):
        raise RuntimeError("no session")
    monkeypatch.setattr("research_private.kite.client.get_client", down)
    r = admin.get("/api/quotes?s=WIPRO").json()
    assert r["prices"] == {} and "no session" in r["error"]                     # the page says why, no 500


# ------------------------------------------------------------------ Kamao Index page
def test_index_page_settings_and_rebuild(people, fake, monkeypatch):
    from research_private import kindex
    from research_private.kite import server
    from research_private.kite.store import IndexRebalance, IndexState, Session
    server._tries.clear()
    with Session() as s:
        s.query(IndexRebalance).delete()
        s.query(IndexState).delete()
        s.commit()
    admin, _ = _admin_client(server.app)
    page = admin.get("/index").text
    assert "Kamao Index" in page and "Rebuild now" in page and "Not run yet" in page
    assert 'href="/index"' in admin.get("/").text
    tok = _tok(admin, "/index")
    admin.post("/index/settings", data={"token": tok, "capital": "300000", "size": "999", "mix": "10/10/6/4",
                                       "w_momentum": "50", "w_quality": "50", "w_volume": "0", "w_sector": "0", "w_value": "0",
                                       "max_weight": "40", "market_filter": "yes"})
    st = kindex.state()
    c = st["settings"]
    assert st["capital"] == 300000 and st["size"] == 60 and c["mix"] == {"large": 10, "mid": 10, "small": 6, "micro": 4}
    assert c["w_momentum"] == 0.5 and c["w_volume"] == 0 and c["max_weight"] == 0.15 and c["market_filter"]
    assert not c["live_buys"] and "Dhan index buys are off" in admin.get("/index").text      # only a tick turns them on
    csv = b"NSE Code,Return on equity\nPAGETEST,20\n"
    r = admin.post("/index/fundamentals", data={"token": tok}, files={"file": ("s.csv", csv)}, follow_redirects=True)
    assert "read for 1 companies" in r.text and "Pledged percentage" in r.text               # says what's missing
    assert admin.post("/index/fundamentals", data={"token": "bad"}, files={"file": ("s.csv", csv)}).status_code == 400
    from research_private.kite.store import BrowserCapture
    with Session() as s:
        s.query(BrowserCapture).filter(BrowserCapture.symbol == "PAGETEST").delete()
        s.commit()
    monkeypatch.setattr(kindex, "propose", lambda kind="monthly", **kw: (_ for _ in ()).throw(RuntimeError("No daily candles yet")))
    r = admin.post("/index/build", data={"token": tok}, follow_redirects=True)
    assert "Rebuilding" in r.text                              # runs in the background
    import time as _t
    for _ in range(50):
        if not server._INDEX_JOB["building"]:
            break
        _t.sleep(0.05)
    assert "No daily candles yet" in admin.get("/index").text
    with Session() as s:
        s.add(IndexRebalance(made_at=kindex.dt.datetime.now(kindex.dt.timezone.utc), asof=kindex.dt.date(2026, 12, 11),
                             kind="manual", invested=0.7, changes={"added": {"AAA": "rank 1"}, "removed": {}},
                             sectors=[{"sector": "IT", "stocks": 9, "strength": 70.0, "status": "overweight"}],
                             members=[{"symbol": "AAA", "weight": 1.0, "score": 80, "momentum": 90, "quality": 50,
                                       "volume": 60, "sector_score": 70, "rank": 1, "sector": "IT", "bucket": "large",
                                       "mcap_cr": 150000, "close": 100, "industry": "IT Services", "fundamentals": False,
                                       "reason": "rank 1"}]))
        s.commit()
    page = admin.get("/index").text
    assert "not checked" in page                              # a list built before the fundamentals rules
    assert "AAA" in page and "market filter on" in page and "Preview Dhan basket" in page and "overweight" in page
    r = admin.post("/index/basket", data={"token": tok}, follow_redirects=True)
    assert "Dhan" in r.text                                   # no Dhan account linked: refused with a reason
    with Session() as s:
        s.query(IndexRebalance).delete()
        s.query(IndexState).delete()
        s.commit()


def test_data_coverage_page(people, fake, monkeypatch):
    from research_private import coverage, ir_reader
    from research_private.kite import server
    from research_private.kite.store import CompanySite, Session
    server._tries.clear()
    monkeypatch.setattr(coverage, "focus", lambda n: ["COVA", "COVB"])
    monkeypatch.setattr(ir_reader, "run", lambda **kw: {"read": [{"symbol": "COVA", "status": "ok", "docs": 2}]})
    monkeypatch.setattr(coverage, "snapshot", lambda *a: {})
    admin, _ = _admin_client(server.app)
    page = admin.get("/coverage").text
    assert "Data coverage" in page and "COVA" in page and "0 of 2 (0%)" in page and "no data" in page
    tok = _tok(admin, "/coverage")
    r = admin.post("/coverage/site", data={"token": tok, "symbol": "cova", "url": "www.cova.example/investors"}, follow_redirects=True)
    assert "Saved. COVA" in r.text and "cova.example/investors" in r.text
    assert "normal web address" in admin.post("/coverage/site", data={"token": tok, "symbol": "COVA", "url": "http://10.0.0.1/"}, follow_redirects=True).text
    assert admin.post("/coverage/read", data={"token": "bad"}).status_code == 400
    admin.post("/coverage/read", data={"token": tok})
    import time as _t
    for _ in range(50):
        if not server._IR_JOB["running"]:
            break
        _t.sleep(0.05)
    assert "Read 1 companies: 1 worked, 2 documents" in admin.get("/coverage?only=1").text
    monkeypatch.setattr(coverage, "history", lambda: [{"day": "2026-12-29", "pct": 10, "warnings": ["a feed <b>stopped</b>"]}])
    home = admin.get("/").text
    assert "a feed &lt;b&gt;stopped" in home and "/coverage" in home
    with Session() as s:
        s.query(CompanySite).delete()
        s.commit()


def test_risk_desk_page(people, fake, monkeypatch):
    import numpy as np
    import pandas as pd
    from research_private import kindex
    from research_private.kite import server
    from research_private.kite.store import IndexRebalance, Session
    server._tries.clear()
    days = pd.bdate_range(end="2026-12-11", periods=400)
    g = np.random.default_rng(1)
    C = 100 * np.exp(pd.DataFrame({"RSKA": g.normal(0, .04, 400), "RSKB": g.normal(0, .04, 400)}, index=days).cumsum())
    monkeypatch.setattr(kindex, "load_prices", lambda s: (C, C * 0 + 1e6))
    monkeypatch.setattr(kindex, "bench_series", lambda *a: C.RSKA)
    admin, _ = _admin_client(server.app)
    with Session() as s:
        s.add(IndexRebalance(made_at=dt.datetime.now(dt.timezone.utc), asof=dt.date(2026, 12, 11), kind="manual", invested=0.8, sectors=[],
                             changes={}, members=[{"symbol": "RSKA", "weight": 0.4}, {"symbol": "RSKB", "weight": 0.4}]))
        s.commit()
    page = admin.get("/risk").text
    assert "Kamao Index (target)" in page and "Bad day" in page and "RSKA" in page and "over the 3.0% limit" in page
    assert 'href="/risk"' in admin.get("/").text
    with Session() as s:
        s.query(IndexRebalance).delete()
        s.commit()


def test_fundamentals_workbook_pages(people, fake, monkeypatch):
    from research_private import coverage, sheet
    from research_private.kite import server
    server._tries.clear()
    monkeypatch.setattr(coverage, "focus", lambda n: ["COVA"])
    admin, _ = _admin_client(server.app)
    x = admin.get("/coverage/export")
    assert x.status_code == 200 and x.content[:2] == b"PK" and "kamao-fundamentals-" in x.headers["content-disposition"]
    tok = _tok(admin, "/coverage")
    up = lambda name, data, t=tok: admin.post("/coverage/upload", data={"token": t}, files={"file": (name, data)})
    assert up("a.xlsx", x.content, "bad").status_code == 400
    assert "1 row(s) were still empty" in up("a.xlsx", x.content).text
    assert "Nothing was saved" in up("a.xlsx", b"junk").text and "Nothing was saved" in up("a.csv", b"junk").text
    monkeypatch.setattr(sheet, "load", lambda d: {"saved": 1, "ready": 0, "empty": 0, "problems": [("COVA", ["bad <b>unit</b>"])]})
    assert "bad &lt;b&gt;unit" in up("a.xlsx", x.content).text
    assert "Nothing to remove" in admin.post("/coverage/remove", data={"token": tok, "symbol": "cova"}, follow_redirects=True).text
