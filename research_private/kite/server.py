"""Private app — the admin and close-family sub-admins only.

Served on the internet at https://PRIVATE_DOMAIN (e.g. https://app.trade.digitrust.asia) by Caddy on port 443;
the container itself is never published. Everyone signs in with a password AND an authenticator code, and
PRIVATE_ALLOWED_NETS can optionally restrict which client networks may reach it.
Each person trades only their own Zerodha account. Kite data shown here is each person's own.
Kite redirect URL: https://PRIVATE_DOMAIN/kite/callback   Postback URL: https://PRIVATE_DOMAIN/kite/postback
(the admin page shows both).
"""
from __future__ import annotations
import datetime as dt
import ipaddress
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote
import pandas as pd
from urllib.parse import quote_plus
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from .. import accounts, browser_capture, trading
from . import auth, postback, settings, sync
from .store import DhanAccount, KiteAccount, OrderAudit, OrderUpdate, PrivateUser, Session, init_db

_TESTING = os.getenv("KAMAO_TESTING") == "1"
SECRET = settings.PRIVATE_SECRET_KEY or (secrets.token_urlsafe(32) if _TESTING else "")


@asynccontextmanager
async def lifespan(_app):
    if not SECRET or len(SECRET) < 32:
        raise RuntimeError("Set PRIVATE_SECRET_KEY (32+ random characters) in .env.private")
    init_db()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
# SameSite=Lax: the browser must send the session cookie when Zerodha redirects back to /kite/callback
# (a cross-site top-level GET). Every state-changing request is a POST with a CSRF token.
app.add_middleware(SessionMiddleware, secret_key=SECRET or "unset-refuses-to-start", same_site="lax",
                   https_only=settings.PRIVATE_COOKIE_SECURE, max_age=12 * 3600, session_cookie="kamao_private")
tpl = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "templates")
tpl.env.globals["relations"] = accounts.FAMILY_RELATIONS
NETS = [ipaddress.ip_network(n) for n in settings.PRIVATE_ALLOWED_NETS]          # empty = anywhere
PROXIES = [ipaddress.ip_network(n) for n in settings.PRIVATE_TRUSTED_PROXIES]
OPEN_PATHS = {"/kite/postback", "/healthz"}      # postback: Zerodha's servers (checksum-verified); healthz: no data
OPEN_PREFIXES = ("/hooks/chartink/",)            # Chartink's servers; the secret in the path is the credential
_LOGIN_STATES: dict[str, tuple[float, int, int | None]] = {}    # state -> (time, user_id, account_id)
STATE_TTL_S = 600
_tries: dict[str, list[float]] = defaultdict(list)


def client_ip(request: Request) -> str:
    """The real client address: Caddy's X-Forwarded-For when the request came through it, else the peer."""
    peer = request.client.host if request.client else ""
    try:
        if any(ipaddress.ip_address(peer) in n for n in PROXIES):
            last = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
            if last:
                ipaddress.ip_address(last)
                return last
    except ValueError:
        pass
    return peer


def _allowed(ip: str) -> bool:
    if not NETS:
        return True
    try:
        return any(ipaddress.ip_address(ip) in n for n in NETS)
    except ValueError:
        return ip == "testclient" and _TESTING


@app.middleware("http")
async def allowed_sources_only(request: Request, call_next):
    path = request.url.path
    if path not in OPEN_PATHS and not path.startswith(OPEN_PREFIXES) and not _allowed(client_ip(request)):
        return HTMLResponse("Forbidden", status_code=403)
    resp = await call_next(request)
    resp.headers.update({"X-Frame-Options": "DENY", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                         "Referrer-Policy": "no-referrer",
                         "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' "
                                                    "'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"})
    return resp


def throttle(key: str, limit=6, window=600):
    now = time.time()
    _tries[key] = [t for t in _tries[key] if now - t < window]
    if len(_tries[key]) >= limit:
        raise HTTPException(429, "Too many attempts; wait a few minutes")
    _tries[key].append(now)


# ------------------------------------------------------------------ session helpers
def csrf(request: Request) -> str:
    request.session.setdefault("csrf", secrets.token_urlsafe(24))
    return request.session["csrf"]


def check_csrf(request: Request, token: str):
    if not token or not secrets.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(400, "Form expired; reload the page")


def render(request: Request, name: str, user=None, **ctx):
    return tpl.TemplateResponse(request, name, {"me": user, "csrf": csrf(request), **ctx})


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
def _to_login(request: Request, exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


class PasswordChangeRequired(Exception):
    pass


@app.exception_handler(PasswordChangeRequired)
def _to_password(request: Request, exc: PasswordChangeRequired):
    return RedirectResponse("/password", status_code=303)


def signed_in(request: Request) -> PrivateUser:
    """Password + TOTP done (no other checks): only for /password and /logout."""
    uid = request.session.get("uid")
    if not uid or not request.session.get("mfa"):
        raise LoginRequired()
    with Session() as s:
        u = s.get(PrivateUser, uid)
    if not u or not accounts.usable(u) or request.session.get("ep") != (u.session_epoch or 0):
        request.session.clear()
        raise LoginRequired()            # also ends a break-glass session the moment its window closes
    return u


class BreakGlassOnly(Exception):
    pass


@app.exception_handler(BreakGlassOnly)
def _to_breakglass(request: Request, exc: BreakGlassOnly):
    return RedirectResponse("/breakglass", status_code=303)


def me(u: PrivateUser = Depends(signed_in)) -> PrivateUser:
    """Everyday pages. The break-glass account never gets these (no trading, Zerodha or research)."""
    if u.role == "breakglass":
        raise BreakGlassOnly()
    if u.must_change_password:
        raise PasswordChangeRequired()
    return u


def recovery_operator(u: PrivateUser = Depends(signed_in)) -> PrivateUser:
    """Account recovery + emergency stop: the admin, or break-glass during its window."""
    if u.must_change_password:
        raise PasswordChangeRequired()
    if u.role not in ("admin", "breakglass"):
        raise HTTPException(403, "Admin only")
    return u


def admin_only(u: PrivateUser = Depends(me)) -> PrivateUser:
    if u.role != "admin":
        raise HTTPException(403, "Admin only")
    return u


def can_see_research(u: PrivateUser) -> bool:
    return u.role == "admin" or settings.SHARE_RESEARCH_WITH_FAMILY


def my_account_id(u: PrivateUser) -> int | None:
    a = accounts.account_of(u.id)
    if a:
        return a.id
    if u.role == "admin" and settings.KITE_API_KEY:
        return None                                   # admin's default app from .env.private
    raise HTTPException(400, "No Zerodha account linked to you yet — ask the admin")


# ------------------------------------------------------------------ sign-in (password + TOTP)
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "p_login.html", error=None)


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), token: str = Form("")):
    check_csrf(request, token)
    throttle(f"login-ip:{client_ip(request)}", limit=20, window=900)     # internet-facing: per source too
    throttle(f"login:{username.lower()}")
    u = accounts.verify_password(username, password)
    if not u:
        return render(request, "p_login.html", error="Wrong username or password")
    request.session.clear()
    request.session.update(pending=u.id, pending_at=time.time())
    return RedirectResponse("/mfa" if u.mfa_enabled else "/mfa/setup", status_code=303)


def _pending(request: Request) -> int | None:
    uid = request.session.get("pending")
    return uid if uid and time.time() - request.session.get("pending_at", 0) < 300 else None


def _finish(request: Request, uid: int):
    with Session() as s:
        ep = s.get(PrivateUser, uid).session_epoch or 0
    request.session.clear()
    request.session.update(uid=uid, mfa=True, ep=ep)


@app.get("/mfa", response_class=HTMLResponse)
def mfa_form(request: Request):
    return render(request, "p_mfa.html", error=None) if _pending(request) else RedirectResponse("/login", 303)


@app.post("/mfa")
def mfa(request: Request, code: str = Form(""), token: str = Form("")):
    check_csrf(request, token)
    uid = _pending(request)
    if not uid:
        return RedirectResponse("/login", 303)
    throttle(f"mfa-ip:{client_ip(request)}", limit=20, window=900)
    throttle(f"mfa:{uid}")
    if not (accounts.check_totp(uid, code) or accounts.use_recovery_code(uid, code)):
        return render(request, "p_mfa.html", error="That code didn't work")
    _finish(request, uid)
    return RedirectResponse("/", 303)


@app.get("/mfa/setup", response_class=HTMLResponse)
def mfa_setup_form(request: Request):
    uid = _pending(request)
    if not uid:
        return RedirectResponse("/login", 303)
    with Session() as s:
        u = s.get(PrivateUser, uid)
        if u.mfa_enabled:                       # enrolment can't be redone by someone holding the password
            return RedirectResponse("/mfa", 303)
        name = u.username
    import base64
    import io
    import pyotp
    import segno
    secret = accounts.start_totp(uid)
    buf = io.BytesIO()
    segno.make(pyotp.TOTP(secret).provisioning_uri(name=name, issuer_name="Kamao private"), error="m") \
        .save(buf, kind="svg", scale=5, border=2)
    qr = "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
    return render(request, "p_mfa_setup.html", qr=qr, secret=secret)


@app.post("/mfa/setup")
def mfa_setup(request: Request, code: str = Form(""), token: str = Form("")):
    check_csrf(request, token)
    uid = _pending(request)
    if not uid:
        return RedirectResponse("/login", 303)
    throttle(f"mfa:{uid}")
    with Session() as s:
        if s.get(PrivateUser, uid).mfa_enabled:
            return RedirectResponse("/mfa", 303)
    if not accounts.check_totp(uid, code, enrol=True):
        return RedirectResponse("/mfa/setup", 303)
    _finish(request, uid)
    with Session() as s:
        u = s.get(PrivateUser, uid)
    if u.role == "breakglass":
        return RedirectResponse("/breakglass", 303)
    return render(request, "p_recovery.html", u, codes=accounts.new_recovery_codes(uid))


@app.get("/password", response_class=HTMLResponse)
def password_form(request: Request, u: PrivateUser = Depends(signed_in)):
    return render(request, "p_password.html", u, error=None, forced=u.must_change_password)


@app.post("/password")
def password_change(request: Request, current: str = Form(""), new: str = Form(""), confirm: str = Form(""),
                    token: str = Form(""), u: PrivateUser = Depends(signed_in)):
    check_csrf(request, token)
    throttle(f"pw:{u.id}")
    try:
        if new != confirm:
            raise accounts.NotAllowed("The new passwords don't match")
        accounts.change_password(u.id, current, new)
    except accounts.NotAllowed as e:
        return render(request, "p_password.html", u, error=str(e), forced=u.must_change_password)
    _finish(request, u.id)                              # new epoch: other sessions signed out
    return RedirectResponse("/", 303)


@app.post("/logout")
def logout(request: Request, token: str = Form("")):
    check_csrf(request, token)
    request.session.clear()
    return RedirectResponse("/login", 303)


# ------------------------------------------------------------------ home
@app.get("/", response_class=HTMLResponse)
def home(request: Request, u: PrivateUser = Depends(me)):
    acct = accounts.account_of(u.id)
    acct_id = acct.id if acct else (None if u.role == "admin" and settings.KITE_API_KEY else -1)
    st = auth.status(acct_id) if acct_id != -1 else {"logged_in": False, "no_account": True}
    hold = sync.holdings_frame(acct_id) if acct_id != -1 else pd.DataFrame()
    summary = None
    if not hold.empty:
        inv, val = float(hold.invested.sum()), float(hold.value.sum())
        summary = {"invested": inv, "value": val, "pnl": val - inv, "pnl_pct": (val / inv - 1) * 100 if inv else 0}
    from .. import dhan
    dacct = accounts.dhan_account_of(u.id)
    dst = dhan.status(dacct.id) if dacct else None
    dhold, derr = [], None
    if dst and dst["logged_in"]:
        try:
            dhold = dhan.get_client(dacct.id).holdings()
        except Exception as e:                         # Dhan down / session revoked: the page still loads
            derr = str(e)[:200]
    data_warn = []
    if u.role == "admin":
        from .. import coverage
        hist = coverage.history()
        data_warn = hist[-1].get("warnings", []) if hist else []
    return render(request, "p_home.html", u, data_warn=data_warn, st=st, acct=acct, holdings=hold.to_dict("records"), summary=summary,
                  research=can_see_research(u), allow_orders=settings.KITE_ALLOW_ORDERS, dacct=dacct, dst=dst,
                  why_off=trading.blockers(acct, "zerodha") if acct else [],
                  data_app=auth.data_app() if u.role == "admin" and acct and settings.KITE_API_KEY
                  and acct.api_key != settings.KITE_API_KEY else None,
                  my_key_tail=(acct.api_key or "")[-4:] if acct else "",
                  dhold=dhold, derr=derr, dhan_orders=dhan.ALLOW_ORDERS)


# ------------------------------------------------------------------ Dhan login (API-key consent; per person)
_DHAN_PENDING: dict[int, float] = {}                   # user id -> when they started a Dhan login


@app.get("/dhan/login")
def dhan_login(request: Request, u: PrivateUser = Depends(me)):
    from .. import dhan
    a = accounts.dhan_account_of(u.id)
    if not a:
        return render(request, "p_msg.html", u, msg="No Dhan account is linked to you yet.")
    try:
        url = dhan.login_url(a.id)
    except Exception as e:
        return render(request, "p_msg.html", u, msg=f"Couldn't start the Dhan login: {e}")
    _DHAN_PENDING[u.id] = time.time()
    return RedirectResponse(url, 303)


@app.get("/dhan/callback", response_class=HTMLResponse)
def dhan_callback(request: Request, tokenId: str = "", u: PrivateUser = Depends(me)):
    """Dhan sends no state parameter back, so the login must have been started by this same signed-in person
    in the last 10 minutes; the tokenId only works with this account's API key and secret."""
    from .. import dhan
    started = _DHAN_PENDING.pop(u.id, None)
    if not started or time.time() - started > STATE_TTL_S or not tokenId:
        return render(request, "p_msg.html", u, msg="That Dhan login wasn't started here, or it expired. "
                                                     "Start again from the home page.")
    a = accounts.dhan_account_of(u.id)
    try:
        info = dhan.complete_login(a.id, tokenId)
    except (PermissionError, dhan.DhanError) as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return render(request, "p_msg.html", u, msg=f"Dhan connected ({info['client_id']}) until "
                                                f"{info['expires_at'].astimezone(dhan.IST):%d %b %H:%M} IST.")


@app.post("/dhan/logout")
def dhan_logout(request: Request, token: str = Form(""), u: PrivateUser = Depends(me)):
    check_csrf(request, token)
    from .. import dhan
    a = accounts.dhan_account_of(u.id)
    if a:
        dhan.logout(a.id)
    return RedirectResponse("/", 303)


# ------------------------------------------------------------------ Zerodha login (per person)
@app.get("/kite/login")
def kite_login(app_: str = "", u: PrivateUser = Depends(me)):
    """?app_=data (admin): log in to the kamao.env app that scans, the lab and the Autopilot use for prices."""
    if app_ == "data":
        if u.role != "admin" or not settings.KITE_API_KEY:
            raise HTTPException(403)
        acct_id = None
    else:
        acct_id = my_account_id(u)
    state = secrets.token_urlsafe(24)
    _LOGIN_STATES[state] = (time.time(), u.id, acct_id)
    return RedirectResponse(auth.login_url(acct_id) + "&redirect_params=" + quote(f"state={state}"))


def _consume_state(state: str, user_id: int):
    for k, (at, *_rest) in list(_LOGIN_STATES.items()):
        if time.time() - at > STATE_TTL_S:
            _LOGIN_STATES.pop(k, None)
    entry = _LOGIN_STATES.pop(state, None) if state else None
    if not entry or entry[1] != user_id:
        return None
    return entry


@app.get("/kite/callback", response_class=HTMLResponse)
def kite_callback(request: Request, request_token: str = "", status: str = "", state: str = "",
                  u: PrivateUser = Depends(me)):
    entry = _consume_state(state, u.id)
    if not entry:
        return render(request, "p_msg.html", u, msg="That Zerodha login wasn't started here, or it expired. "
                                                     "Start again from the home page.")
    if status != "success" or not request_token:
        return render(request, "p_msg.html", u, msg="Zerodha login was cancelled or failed.")
    try:
        info = auth.complete_login(request_token, entry[2])
    except PermissionError as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return render(request, "p_msg.html", u, msg=f"Zerodha connected as {info['user_id']} until "
                                                f"{info['expires_at']:%d %b %H:%M} IST.")


@app.post("/kite/logout")
def kite_logout(request: Request, token: str = Form(""), app_: str = Form(""), u: PrivateUser = Depends(me)):
    check_csrf(request, token)
    if app_ == "data" and u.role == "admin":
        auth.logout(None)
        return RedirectResponse("/", 303)
    auth.logout(my_account_id(u))
    return RedirectResponse("/", 303)


@app.post("/kite/postback")
async def kite_postback(request: Request):
    """Order updates from Zerodha. No session (Zerodha's servers call it); accepted only with a valid checksum."""
    throttle(f"postback:{client_ip(request)}", limit=600, window=600)
    body = await request.body()
    if len(body) > postback.MAX_BYTES:
        return JSONResponse({"ok": False}, status_code=413)
    try:
        data = json.loads(body)
    except ValueError:
        return JSONResponse({"ok": False}, status_code=400)
    if not await run_in_threadpool(postback.record, data):
        return JSONResponse({"ok": False}, status_code=403)
    return JSONResponse({"ok": True})


@app.post("/hooks/chartink/{key}")
async def chartink_hook(request: Request, key: str):
    """Chartink alert webhook. Wrong or unset secret -> 404 (nothing to discover)."""
    throttle(f"chartink:{client_ip(request)}", limit=300, window=600)
    want = settings.CHARTINK_WEBHOOK_SECRET
    if not want or not secrets.compare_digest(key.encode(), want.encode()):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    body = await request.body()
    if len(body) > 64 * 1024:
        return JSONResponse({"ok": False}, status_code=413)
    try:
        data = json.loads(body)
    except ValueError:
        from urllib.parse import parse_qs
        data = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
    from .. import chartink
    n = await run_in_threadpool(chartink.record, data)
    rescan = _chartink_rescan(chartink.mode_for(data.get("scan_name") or data.get("alert_name") or "")) if n else None
    return JSONResponse({"ok": True, "stocks": n, "rescan": rescan})


LIVE_WINDOWS = {"intraday": (dt.time(9, 15), dt.time(14, 30)), "btst": (dt.time(14, 30), dt.time(15, 20))}
RESCAN_GAP = 300                                             # seconds between alert-triggered live scans
OPENING_END, OPENING_GAP = dt.time(9, 30), 45                # the opening minutes: rescan within 45 s, never drop


def _chartink_rescan(mode: str, now: dt.datetime | None = None) -> str | None:
    """A day-trade or BTST alert inside its window starts that live scan (background) so the alert's stocks are
    analysed while the setup is fresh: at most every 5 minutes, or every 45 seconds in the opening minutes
    (09:15-09:30), when an alert that arrives during a scan queues one more scan instead of being skipped.
    Returns the mode started (or 'queued:<mode>'), if any."""
    mode = "intraday" if mode == "ishort" else mode            # day-trade shorts come out of the intraday scan
    if mode not in LIVE_WINDOWS:
        return None
    t = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30)))
    start, end = LIVE_WINDOWS[mode]
    if t.weekday() >= 5 or not (start <= t.time() <= end):
        return None
    opening = mode == "intraday" and t.time() < OPENING_END
    gap = OPENING_GAP if opening else RESCAN_GAP
    with _SCAN_LOCK:
        st = _SCANS[mode]
        wait = gap - (time.time() - st["started"]) if st["started"] else 0
        if st["running"] or wait > 0:
            if not opening:
                return None
            if st.get("queued"):
                return f"queued:{mode}"
            st["queued"] = True
            if not st["running"]:                            # finished recently: run again once the gap is up
                timer = __import__("threading").Timer(max(wait, 1), _queued_scan, args=(mode,))
                timer.daemon = True
                timer.start()
            return f"queued:{mode}"
        st.update(running=True, started=time.time(), error=None)
        __import__("threading").Thread(target=_run_scan, args=(mode,), daemon=True).start()
    return mode


def _queued_scan(mode: str) -> None:
    with _SCAN_LOCK:
        st = _SCANS[mode]
        if st["running"] or not st.get("queued"):
            return
        st.update(running=True, started=time.time(), error=None, queued=False)
    _run_scan(mode)


_STATIC = Path(__file__).resolve().parents[1] / "static"
_QUOTE_CACHE: dict = {"at": 0.0, "prices": {}, "error": None, "stamp": ""}
QUOTE_TTL_S = 15
_SYM = __import__("re").compile(r"[A-Z0-9&\-]{1,32}")


@app.get("/static/live.js")
def live_js(u: PrivateUser = Depends(me)):
    from fastapi.responses import FileResponse
    return FileResponse(_STATIC / "live.js", media_type="application/javascript")


@app.get("/api/quotes")
def api_quotes(s: str = "", u: PrivateUser = Depends(me)):
    """Last prices for up to 60 NSE symbols, from the market-data login (cached 15 s for everyone)."""
    syms = [x for x in dict.fromkeys(p.strip().upper() for p in s.split(",")) if _SYM.fullmatch(x)][:60]
    now = time.time()
    c = _QUOTE_CACHE
    missing = [x for x in syms if x not in c["prices"]]
    if syms and (now - c["at"] > QUOTE_TTL_S or missing):
        try:
            from .client import get_client
            want = sorted(set(syms) | (set(c["prices"]) if now - c["at"] <= QUOTE_TTL_S else set()))[:200]
            got = get_client().ltp([f"NSE:{x}" for x in want])
            c.update(prices={k.split(":", 1)[1]: float(v["last_price"]) for k, v in got.items()}, at=now, error=None,
                     stamp=dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%H:%M:%S"))
        except Exception as e:                         # not logged in / free plan: say so on the page
            c.update(error=f"{type(e).__name__}: {str(e)[:120]}", at=now)
    return JSONResponse({"prices": {x: c["prices"][x] for x in syms if x in c["prices"]}, "at": c["stamp"],
                         "error": c["error"]})


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"


@app.post("/sync")
def do_sync(request: Request, token: str = Form(""), u: PrivateUser = Depends(me)):
    """Refresh this person's own holdings/positions; the admin's sync also updates market data."""
    check_csrf(request, token)
    from .client import NotLoggedIn, get_client
    acct_id = my_account_id(u)
    try:
        sync.snapshot_portfolio(get_client(acct_id), acct_id)
        if u.role == "admin":
            from .__main__ import daily
            daily(acct_id)
    except NotLoggedIn:
        pass
    return RedirectResponse("/", 303)


# ------------------------------------------------------------------ trading (own account only)
def _ticket(symbol, side, qty, order_type, price, product, stop_loss, target, source, trail=False) -> trading.Ticket:
    num = lambda v: float(v) if v not in (None, "") else None
    return trading.Ticket(symbol=symbol.upper().strip(), side=side.upper(), qty=int(qty or 0),
                          order_type=order_type.upper(), price=num(price), product=product.upper(),
                          stop_loss=num(stop_loss), target=num(target), source=(source or "manual")[:64],
                          trail=bool(trail))


@app.get("/trade", response_class=HTMLResponse)
def trade_form(request: Request, symbol: str = "", side: str = "BUY", stop: str = "", target: str = "",
               price: str = "", source: str = "manual", product: str = "CNC", broker: str = "zerodha",
               u: PrivateUser = Depends(me)):
    from .. import dhan
    dacct = accounts.dhan_account_of(u.id)
    broker = "dhan" if broker == "dhan" and dacct else "zerodha"
    acct = dacct if broker == "dhan" else accounts.account_of(u.id)
    suggestion = None
    if symbol and stop and price and acct:
        try:
            equity = float(trading.client(broker, acct.id).margins().get("equity", {}).get("net", 0) or 0)
            cap = acct.max_order_value
            if side.upper() == "SELL" and product.upper() == "MIS":       # a short: its own, usually smaller, limit
                cap = min(cap, acct.max_short_value)
            suggestion = trading.size_position(equity, acct.risk_per_trade_pct, float(price), float(stop), cap)
        except Exception:
            suggestion = None
    try:
        logged = (dhan.status(acct.id)["logged_in"] if broker == "dhan" else auth.status(acct.id)["logged_in"]) if acct else None
    except Exception:
        logged = None
    why_off = trading.blockers(acct, broker, logged)
    return render(request, "p_trade.html", u, acct=acct, symbol=symbol, side=side, stop=stop, target=target, why_off=why_off,
                  price=price, source=source, suggestion=suggestion,
                  allow_orders=trading.orders_allowed(broker), broker=broker, has_dhan=bool(dacct),
                  has_zerodha=bool(accounts.account_of(u.id)), product=product if product in ("CNC", "MIS") else "CNC")


@app.post("/trade/preview", response_class=HTMLResponse)
def trade_preview(request: Request, token: str = Form(""), symbol: str = Form(...), side: str = Form("BUY"),
                  qty: str = Form("0"), order_type: str = Form("LIMIT"), price: str = Form(""),
                  product: str = Form("CNC"), stop_loss: str = Form(""), target: str = Form(""),
                  source: str = Form("manual"), broker: str = Form("zerodha"), trail: str = Form(""),
                  u: PrivateUser = Depends(me)):
    check_csrf(request, token)
    try:
        t = _ticket(symbol, side, qty, order_type, price, product, stop_loss, target, source, trail == "yes")
        pv = trading.preview(u.id, t, broker="dhan" if broker == "dhan" else "zerodha")
    except (trading.TradeRefused, ValueError) as e:
        return render(request, "p_msg.html", u, msg=f"Order not previewed: {e}")
    except Exception as e:                            # a broker error must never become a blank 500 page
        logging.exception("trade preview failed")
        return render(request, "p_msg.html", u, msg=f"Order not previewed: {type(e).__name__}: {str(e)[:200]}")
    return render(request, "p_preview.html", u, pv=pv)


@app.post("/trade/confirm", response_class=HTMLResponse)
def trade_confirm(request: Request, token: str = Form(""), confirm_token: str = Form(""),
                  u: PrivateUser = Depends(me)):
    check_csrf(request, token)
    try:
        res = trading.confirm(u.id, confirm_token)
    except trading.TradeRefused as e:
        return render(request, "p_msg.html", u, msg=str(e))
    except Exception as e:
        logging.exception("trade confirm failed")
        return render(request, "p_msg.html", u, msg=f"Order not sent: {type(e).__name__}: {str(e)[:200]}. "
                                                    "Check Orders and your Zerodha app before trying again.")
    stop = res.get("stop") or {}
    msg = f"Order sent to {trading.BROKERS[res.get('broker', 'zerodha')]}: {res['order_id']}."
    if stop.get("error"):
        msg += " " + stop["error"]
    elif stop.get("pending"):
        msg += (" The stop-loss will be placed as soon as the order fills (checked every minute in market hours;"
                " see Orders).")
    elif stop:
        kind = "Forever order" if res.get("broker") == "dhan" else "GTT"
        msg += " Stop-loss placed (" + (f"{kind} {stop['gtt']}" if stop.get("gtt") else f"SL order {stop.get('sl_order')}") + ")."
    return render(request, "p_msg.html", u, msg=msg)


@app.get("/orders", response_class=HTMLResponse)
def orders(request: Request, u: PrivateUser = Depends(me)):
    with Session() as s:
        audit = s.scalars(select(OrderAudit).where(OrderAudit.user_id == u.id)
                          .order_by(OrderAudit.at.desc()).limit(100)).all()
        acct = accounts.account_of(u.id)
        if acct:
            q = select(OrderUpdate).where(OrderUpdate.account_id == acct.id)
        elif u.role == "admin":
            q = select(OrderUpdate).where(OrderUpdate.account_id.is_(None))
        else:
            q = None
        updates = s.scalars(q.order_by(OrderUpdate.received_at.desc()).limit(100)).all() if q is not None else []
        from .store import TrailWatch
        trails = s.scalars(select(TrailWatch).where(TrailWatch.user_id == u.id)
                           .order_by(TrailWatch.id.desc()).limit(20)).all()
    return render(request, "p_orders.html", u, audit=audit, updates=updates, trails=trails)


# ------------------------------------------------------------------ research
@app.get("/research", response_class=HTMLResponse)
def research(request: Request, u: PrivateUser = Depends(me)):
    if not can_see_research(u):
        raise HTTPException(403, "Research is visible to the admin only")
    from .. import sentiment
    from ..daily import load_latest
    from ..predict.tracker import scoreboard
    try:
        sent = sentiment.latest().sort_values("sent")
    except Exception:
        sent = pd.DataFrame()
    return render(request, "p_research.html", u, data=load_latest(),
                  scoreboard=scoreboard().round(4).to_dict("records"),
                  sent_low=sent.head(10).to_dict("records") if not sent.empty else [],
                  sent_high=sent.tail(10).iloc[::-1].to_dict("records") if not sent.empty else [])


SCAN_MODES = {"swing": "Pre-market / evening (short + long term)", "intraday": "Day trade", "btst": "Buy today, sell tomorrow"}
_SCANS: dict = {m: {"running": False, "started": None, "finished": None, "summary": None, "error": None} for m in SCAN_MODES}
_SCAN = _SCANS["swing"]                                       # kept for older callers/tests
_SCAN_LOCK = __import__("threading").Lock()


def _run_scan(mode: str = "swing"):
    from .. import intraday, recommend
    st = _SCANS[mode]
    try:
        st["summary"] = recommend.run(use_llm=True, sync=True) if mode == "swing" else intraday.run(mode)
        st["error"] = None
    except Exception as e:                                   # shown on the page; details in the logs
        logging.getLogger("recommend").exception("scan failed (%s)", mode)
        st["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        st["running"], st["finished"] = False, time.time()
        if st.get("queued"):                                 # an opening alert arrived while this scan ran
            __import__("threading").Thread(target=_queued_scan, args=(mode,), daemon=True).start()


@app.get("/recommendations", response_class=HTMLResponse)
def recommendations(request: Request, tab: str = "short", hide_avoid: int = 0, u: PrivateUser = Depends(me)):
    """Short-term and long-term lists from the market scanner + AI review."""
    if not can_see_research(u):
        raise HTTPException(403, "Recommendations use the admin's research; ask the admin to enable sharing")
    from .. import recommend
    tab = tab if tab in recommend.HORIZONS else "short"
    day, lists = recommend.latest()
    days = recommend.latest_days()
    rows = lists[tab]
    if hide_avoid:
        rows = [r for r in rows if not any(v.get("verdict") == "avoid" for v in (r.llm or {}).values())]
    from .. import chartink
    hook = ""
    if u.role == "admin" and settings.CHARTINK_WEBHOOK_SECRET:
        base = settings.PRIVATE_PUBLIC_URL or f"http://127.0.0.1:{settings.PRIVATE_PORT}"
        hook = f"{base}/hooks/chartink/{settings.CHARTINK_WEBHOOK_SECRET}"
    from .. import track
    try:
        record, status = track.record(), track.open_status(rows)
    except Exception:
        record, status = {"lists": {}, "setups": [], "recent": []}, {}
    mode = {"intraday": "intraday", "ishort": "intraday", "btst": "btst"}.get(tab, "swing")
    return render(request, "p_reco.html", u, day=days.get(tab), rows=rows, tab=tab, hide_avoid=hide_avoid,
                  counts={k: len(v) for k, v in lists.items()}, scan=_SCANS[mode], mode=mode,
                  mode_label=SCAN_MODES[mode], screens=recommend.lists_map(), record=record, status=status,
                  list_label=track.LABEL,
                  research=True, chartink_hook=hook, chartink_hits=chartink.today_hits()[:50])


@app.post("/recommendations/run")
def recommendations_run(request: Request, token: str = Form(""), mode: str = Form("swing"),
                        u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    mode = mode if mode in SCAN_MODES else "swing"
    with _SCAN_LOCK:
        st = _SCANS[mode]
        if not st["running"]:
            st.update(running=True, started=time.time(), error=None)
            __import__("threading").Thread(target=_run_scan, args=(mode,), daemon=True).start()
    tab = {"intraday": "intraday", "btst": "btst"}.get(mode, "short")
    return RedirectResponse(f"/recommendations?tab={tab}", 303)


@app.post("/recommendations/list", response_class=HTMLResponse)
def recommendations_list(request: Request, token: str = Form(""), name: str = Form(""), symbols: str = Form(""),
                         u: PrivateUser = Depends(admin_only)):
    """Paste a Chartink / Screener result (symbols or a CSV export): added to the next scan."""
    check_csrf(request, token)
    from .. import recommend
    n = recommend.add_list(name, symbols)
    return render(request, "p_msg.html", u, msg=(f"Added {n} symbols to the list '{name or 'pasted list'}'. "
                                                 "They're included in the next scan for 7 days." if n else
                                                 "No NSE symbols found in what you pasted."))


# ------------------------------------------------------------------ Autopilot + lab + screeners (admin only)
_LAB = {"running": False, "error": None, "finished": None}


def _run_lab():
    from .. import lab
    try:
        from .client import get_client
        try:
            kite = get_client()
        except Exception:
            kite = None
        lab.run(kite=kite)
        from ..decide import refit_all
        refit_all()
        _LAB["error"] = None
    except Exception as e:
        logging.getLogger("lab").exception("lab failed")
        _LAB["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        _LAB["running"], _LAB["finished"] = False, time.time()


@app.get("/risk", response_class=HTMLResponse)
def risk_page(request: Request, u: PrivateUser = Depends(admin_only)):
    from .. import riskdesk
    return render(request, "p_risk.html", u, r=riskdesk.summary())


_IR_JOB = {"running": False, "note": None}


@app.get("/coverage", response_class=HTMLResponse)
def coverage_page(request: Request, only: int = 0, msg: str = "", u: PrivateUser = Depends(admin_only)):
    from .. import coverage, ir_reader, sheet
    rows = coverage.table(coverage.focus(ir_reader.COMPANIES))
    tot, feed = coverage.totals(rows), coverage.feeds()
    if only:
        rows = [r for r in rows if not r["complete"] or r["late"] or r["conflict"]]
    return render(request, "p_coverage.html", u, rows=rows, tot=tot, feeds=feed, only=only, msg=msg[:300], job=_IR_JOB,
                  limit=ir_reader.COMPANIES, docs=ir_reader.DOCS_PER_DAY,
                  warn=coverage.warnings(tot, feed, coverage.history(), dt.datetime.now(coverage.IST).date()), uploaded=sheet.uploaded())


@app.get("/coverage/export")
def coverage_export(u: PrivateUser = Depends(admin_only)):
    """Every followed stock that lacks fundamentals, as a workbook to fill in."""
    from .. import sheet
    return Response(sheet.export(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=kamao-fundamentals-{dt.datetime.now(sheet.IST):%Y-%m-%d}.xlsx",
                             "Cache-Control": "no-store"})


@app.post("/coverage/upload", response_class=HTMLResponse)
async def coverage_upload(request: Request, u: PrivateUser = Depends(admin_only)):
    """The filled-in workbook, or a Screener CSV export. Shows what was accepted and why the rest was refused."""
    form = await request.form(max_files=1, max_fields=5)
    check_csrf(request, str(form.get("token") or ""))
    from .. import sheet
    from ..browser_capture import import_screener_csv
    f, out, err = form.get("file"), None, None
    try:
        data = await f.read(5_000_001) if hasattr(f, "read") else b""
        if not data or len(data) > 5_000_000:
            raise ValueError("choose a file up to 5 MB")
        if str(f.filename or "").lower().endswith(".csv"):
            got = import_screener_csv(data.decode("utf-8-sig", errors="replace"))
            out = {"saved": got["rows"], "ready": got["rows"], "empty": 0,
                   "problems": [("Screener file", ["columns not found: " + ", ".join(got["missing"])])] if got["missing"] else []}
        else:
            out = await run_in_threadpool(sheet.load, data)
    except ValueError as e:
        err = str(e)
    except Exception:
        logging.getLogger("sheet").exception("fundamentals upload failed")
        err = "couldn't read that file"
    return render(request, "p_upload.html", u, out=out, err=err)


@app.post("/coverage/remove")
def coverage_remove(request: Request, symbol: str = Form(...), token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import sheet
    sym = symbol.strip().upper()[:32]
    return RedirectResponse("/coverage?msg=" + quote_plus(f"Removed your figures for {sym}" if sheet.remove(sym) else "Nothing to remove"), 303)


@app.post("/coverage/read")
def coverage_read(request: Request, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import coverage, ir_reader

    def job():
        try:
            out = ir_reader.run(limit=ir_reader.COMPANIES)
            done = out["read"]
            _IR_JOB["note"] = out.get("note") or (f"Read {len(done)} companies: {sum(x['status'] == 'ok' for x in done)} worked, "
                                                  f"{sum(x['docs'] for x in done)} documents")
            coverage.snapshot()
        except Exception as e:
            logging.getLogger("ir_reader").exception("company-site run failed")
            _IR_JOB["note"] = f"Stopped: {type(e).__name__}: {e}"[:300]
        finally:
            _IR_JOB["running"] = False
    if not _IR_JOB["running"]:
        _IR_JOB.update(running=True, note=None)
        __import__("threading").Thread(target=job, daemon=True).start()
    return RedirectResponse("/coverage?msg=" + quote_plus("Reading company sites in the background: refresh in a few minutes"), 303)


@app.post("/coverage/site")
def coverage_site(request: Request, symbol: str = Form(...), url: str = Form(...), token: str = Form(""),
                  u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import ir_reader
    try:
        ir_reader.set_website(symbol.strip().upper()[:32], url)
        msg = f"Saved. {symbol.strip().upper()[:32]} is read in the next run"
    except ValueError as e:
        msg = str(e)
    return RedirectResponse("/coverage?msg=" + quote_plus(msg), 303)


_INDEX_JOB = {"running": False, "error": None, "building": False, "built": None}


@app.get("/index", response_class=HTMLResponse)
def index_page(request: Request, u: PrivateUser = Depends(admin_only)):
    from .. import kindex
    return render(request, "p_index.html", u, ix=kindex.summary(), job=_INDEX_JOB, research=True,
                  msg=request.query_params.get("msg"))


@app.get("/api/index/live")
def index_live(u: PrivateUser = Depends(admin_only)):
    from .. import kindex
    return JSONResponse(kindex.live())


@app.post("/index/stop")
def index_stop(request: Request, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    """Stop working today's plan: open blocks are cancelled at the next pass, nothing new is placed."""
    check_csrf(request, token)
    from .store import IndexExec
    with Session() as s:
        n = 0
        for ex in s.query(IndexExec).filter(IndexExec.status.in_(("planned", "working"))):
            ex.status, ex.note, n = "stopped", "stopped by you", n + 1
            for b_ in ex.blocks:
                if b_.get("status") == "open" and b_.get("order_id"):
                    try:
                        from .. import trading
                        trading.client("dhan", ex.account_id, allow_orders=True).cancel_order(variety="regular",
                                                                                            order_id=b_["order_id"])
                    except Exception:
                        pass
        s.commit()
    return RedirectResponse(f"/index?msg=Stopped+{n}+plans", 303)


@app.post("/index/settings")
def index_settings(request: Request, token: str = Form(""), capital: str = Form(""), size: str = Form(""),
                   mix: str = Form(""), w_momentum: str = Form(""), w_quality: str = Form(""), w_volume: str = Form(""),
                   w_sector: str = Form(""), max_weight: str = Form(""), sector_cap: str = Form(""),
                   min_value_cr: str = Form(""), large_cr: str = Form(""), mid_cr: str = Form(""), small_cr: str = Form(""),
                   market_filter: str = Form(""), w_value: str = Form(""), live_buys: str = Form(""),
                   risk_bad_day: str = Form(""),
                   u: PrivateUser = Depends(admin_only)):
    """Bounded so a typo can't build something silly; the factor weights are rescaled to add up to 100%."""
    check_csrf(request, token)
    from .. import kindex
    c = kindex.state()["settings"]
    ws = {k: _num(v, 0, 100, c[k] * 100) / 100 for k, v in (("w_momentum", w_momentum), ("w_quality", w_quality),
                                                             ("w_volume", w_volume), ("w_sector", w_sector), ("w_value", w_value))}
    tot = sum(ws.values()) or 1.0
    new = {k: round(v / tot, 4) for k, v in ws.items()}
    n = int(_num(size, 10, 60, kindex.state()["size"]))
    try:
        parts = [max(0, int(x)) for x in mix.replace(",", "/").split("/")]
        if len(parts) == 4 and sum(parts) > 0:
            new["mix"] = dict(zip(kindex.BUCKETS, parts))
    except ValueError:
        pass
    new.update(max_weight=_num(max_weight, 2, 15, c["max_weight"] * 100) / 100,
               sector_cap=_num(sector_cap, 10, 50, c["sector_cap"] * 100) / 100,
               min_value_cr=_num(min_value_cr, 0.5, 100, c["min_value_cr"]),
               large_cr=_num(large_cr, 10000, 1000000, c["large_cr"]), mid_cr=_num(mid_cr, 2000, 500000, c["mid_cr"]),
               small_cr=_num(small_cr, 200, 100000, c["small_cr"]), market_filter=market_filter == "yes",
               live_buys=live_buys == "yes", risk_bad_day=_num(risk_bad_day, 1, 5, c["risk_bad_day"] * 100) / 100, rules=kindex.RULES)
    kindex.update(capital=_num(capital, 10000, 1e8, kindex.state()["capital"]), size=n, settings=new)
    return RedirectResponse("/index?msg=Saved.+Applies+from+the+next+rebuild", 303)


@app.post("/index/fundamentals")
async def index_fundamentals(request: Request, u: PrivateUser = Depends(admin_only)):
    """The owner's own Screener screen export (CSV) for the fundamentals gate; private research only."""
    form = await request.form(max_files=1, max_fields=5)
    check_csrf(request, str(form.get("token") or ""))
    from ..browser_capture import import_screener_csv
    f = form.get("file")
    try:
        data = await f.read(5_000_001) if hasattr(f, "read") else b""
        if not data or len(data) > 5_000_000:
            raise ValueError("choose a CSV file up to 5 MB")
        out = import_screener_csv(data.decode("utf-8-sig", errors="replace"))
        msg = f"Fundamentals read for {out['rows']} companies. Press Rebuild now to use them"
        if out["missing"]:
            msg += ". Columns not found: " + ", ".join(out["missing"])
    except Exception as e:
        msg = f"Couldn't read that file: {e}"
    return RedirectResponse("/index?msg=" + quote_plus(msg[:300]), 303)


@app.post("/index/build")
def index_build(request: Request, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    """Runs in the background (scoring ~500 stocks takes a while); the page shows the result when it's done."""
    check_csrf(request, token)
    if _INDEX_JOB["building"]:
        return RedirectResponse("/index?msg=A+rebuild+is+already+running", 303)

    def work():
        from .. import kindex
        _INDEX_JOB.update(building=True, built=None)
        try:
            r = kindex.propose("manual")
            _INDEX_JOB["built"] = (f"Rebuilt: {len(r.members)} stocks, {len(r.changes['added'])} in, "
                                   f"{len(r.changes['removed'])} out. Paper follows at the next close")
        except Exception as e:
            _INDEX_JOB["built"] = f"Couldn't rebuild: {type(e).__name__}: {e}"[:300]
        finally:
            _INDEX_JOB["building"] = False

    __import__("threading").Thread(target=work, daemon=True).start()
    return RedirectResponse("/index?msg=Rebuilding:+refresh+in+a+minute", 303)


@app.post("/index/backtest")
def index_backtest(request: Request, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    if _INDEX_JOB["running"]:
        return RedirectResponse("/index?msg=Already+running", 303)

    def work():
        from .. import kindex
        _INDEX_JOB.update(running=True, error=None)
        try:
            kindex.run_backtest()
        except Exception as e:
            _INDEX_JOB["error"] = f"Backtest failed: {type(e).__name__}: {e}"[:300]
        finally:
            _INDEX_JOB["running"] = False

    __import__("threading").Thread(target=work, daemon=True).start()
    return RedirectResponse("/index?msg=Backtest+started:+refresh+in+a+minute", 303)


@app.post("/index/basket", response_class=HTMLResponse)
def index_basket(request: Request, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import kindex
    try:
        pv = kindex.preview_basket(u.id)
    except kindex.BasketRefused as e:
        return RedirectResponse("/index?msg=" + quote_plus(str(e)[:300]), 303)
    return render(request, "p_index_basket.html", u, pv=pv, research=True)


@app.post("/index/basket/confirm")
def index_basket_confirm(request: Request, token: str = Form(""), basket: str = Form(""),
                         u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import kindex
    try:
        out = kindex.confirm_basket(u.id, basket)
        msg = (f"Planned: {out['planned']} stocks in {out['blocks']} blocks on {out['day'].strftime('%d %b')}. "
               "Each block goes to Dhan at its time; progress below")
    except kindex.BasketRefused as e:
        msg = str(e)
    return RedirectResponse("/index?msg=" + quote_plus(msg[:300]), 303)


@app.get("/autopilot", response_class=HTMLResponse)
def autopilot_page(request: Request, u: PrivateUser = Depends(admin_only)):
    from .. import autopilot, decide, dhan
    today = dt.datetime.now(autopilot.IST).date()
    return render(request, "p_autopilot.html", u, a=autopilot.summary(), lab_state=_LAB, research=True,
                  decisions=decide.recent(today), calib=decide.calibration(), dmodels=decide.models(),
                  dhan_orders=dhan.ALLOW_ORDERS,
                  allow_orders=settings.KITE_ALLOW_ORDERS, styles=list(autopilot.LONG_STYLES), msg=request.query_params.get("msg"))


def _num(v, lo, hi, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return min(max(x, lo), hi)


@app.post("/autopilot/settings")
def autopilot_settings(request: Request, token: str = Form(""), pot: str = Form(""), risk: str = Form(""),
                       max_positions: str = Form(""), daily: str = Form(""), drawdown: str = Form(""),
                       paper_on: str = Form(""), live_on: str = Form(""), understand: str = Form(""),
                       styles: list[str] = Form(default=[]), broker: str = Form("zerodha"),
                       shorts_paper: str = Form(""), shorts_live: str = Form(""), understand_shorts: str = Form(""),
                       short_risk: str = Form(""), max_shorts: str = Form(""), short_exposure: str = Form(""),
                       short_daily: str = Form(""), u: PrivateUser = Depends(admin_only)):
    """Limits are bounded here so a typo can't create a dangerous setting. One form per pot (Zerodha / Dhan)."""
    check_csrf(request, token)
    from .. import autopilot
    broker = "dhan" if broker == "dhan" else "zerodha"
    if broker == "dhan" and not autopilot.dhan_pot():
        return RedirectResponse("/autopilot?msg=Link+a+Dhan+account+first+(Family+%26+limits)", 303)
    st = autopilot.state(broker)
    want_live = live_on == "yes"
    if want_live and not st.live_on and understand != "yes":
        return RedirectResponse("/autopilot?msg=Tick+the+box+to+confirm+real+money+before+switching+live+on", 303)
    want_short_live = shorts_live == "yes"
    if want_short_live and not st.shorts_live and understand_shorts != "yes":
        return RedirectResponse("/autopilot?msg=Tick+the+box+about+short+risk+before+switching+real-money+shorts+on", 303)
    autopilot.update(broker, pot=_num(pot, 10_000, 10_00_000, st.pot),
                     risk_per_trade_pct=_num(risk, 0.1, 1.0, st.risk_per_trade_pct),
                     max_positions=int(_num(max_positions, 1, 10, st.max_positions)),
                     daily_loss_pct=_num(daily, 0.5, 5.0, st.daily_loss_pct),
                     max_drawdown_pct=_num(drawdown, 2.0, 20.0, st.max_drawdown_pct),
                     paper_on=paper_on == "yes" and broker == "zerodha", live_on=want_live and not st.live_killed,
                     styles=[x for x in styles if x in autopilot.LONG_STYLES],
                     shorts_paper=shorts_paper == "yes" and broker == "zerodha", shorts_live=want_short_live,
                     short_risk_pct=_num(short_risk, 0.05, 1.0, st.short_risk_pct),
                     max_shorts=int(_num(max_shorts, 0, 3, st.max_shorts)),
                     short_exposure_pct=_num(short_exposure, 5.0, 50.0, st.short_exposure_pct),
                     short_daily_loss_pct=_num(short_daily, 0.25, 3.0, st.short_daily_loss_pct))
    return RedirectResponse("/autopilot?msg=Saved", 303)


@app.post("/autopilot/rearm")
def autopilot_rearm(request: Request, token: str = Form(""), understand: str = Form(""),
                    broker: str = Form("zerodha"), u: PrivateUser = Depends(admin_only)):
    """After a drawdown stop: re-enable live mode (back to the smallest live slice)."""
    check_csrf(request, token)
    if understand != "yes":
        return RedirectResponse("/autopilot?msg=Tick+the+box+to+confirm", 303)
    from .. import autopilot
    autopilot.update("dhan" if broker == "dhan" else "zerodha", live_killed=False, live_on=False, halted_until=None,
                     halted_reason=None, live_fraction=autopilot.LADDER[0])
    return RedirectResponse("/autopilot?msg=Re-armed.+Switch+live+on+when+ready+(starts+at+10%25+of+the+pot)", 303)


@app.post("/autopilot/close/{pid}")
def autopilot_close(request: Request, pid: int, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import autopilot
    from ..trading import TradeRefused, auto_exit
    from .store import AutoPosition
    with Session() as s:
        p = s.get(AutoPosition, pid)
        if not p or p.status not in ("open", "pending"):
            raise HTTPException(404)
        broker = autopilot.LIVE.get(p.mode, "zerodha")
        st = autopilot.state(broker)
        from .client import get_client
        try:
            data = get_client(st.account_id, allow_orders=True) if p.mode == "live" else get_client()
            px = data.ltp([f"NSE:{p.symbol}"])[f"NSE:{p.symbol}"]["last_price"]
        except Exception:
            data, px = None, p.entry
        kite = data
        if p.mode == "dhan":
            try:
                from .. import dhan
                kite = dhan.get_client(st.account_id, allow_orders=True, data=data)
            except Exception:
                kite = None
        if p.mode in autopilot.LIVE:
            if p.status == "pending":
                try:
                    kite.cancel_order(variety="regular", order_id=p.order_id)
                except Exception:
                    pass
                p.status, p.note = "cancelled", "cancelled by you"
            else:
                try:
                    auto_exit(st.account_id, autopilot._owner(st), kite, p.symbol, p.qty, p.product, p.stop_ref,
                              broker=broker, side=p.side or "BUY")
                except (TradeRefused, AttributeError) as e:
                    return render(request, "p_msg.html", u, msg=f"Couldn't close {p.symbol}: {e}")
                autopilot._close(p, px, "manual", dt.datetime.now(dt.timezone.utc), s)
        else:
            autopilot._close(p, px, "manual", dt.datetime.now(dt.timezone.utc), s)
        s.commit()
    return RedirectResponse("/autopilot?msg=Closed", 303)


@app.post("/autopilot/lab")
def autopilot_lab(request: Request, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    with _SCAN_LOCK:
        if not _LAB["running"]:
            _LAB.update(running=True, error=None)
            __import__("threading").Thread(target=_run_lab, daemon=True).start()
    return RedirectResponse("/autopilot?msg=Lab+running+in+the+background+(a+few+minutes)", 303)


@app.get("/screeners", response_class=HTMLResponse)
def screeners_page(request: Request, u: PrivateUser = Depends(admin_only)):
    from .. import screens
    return render(request, "p_screeners.html", u, screens=screens.all_screens(), fields=screens.FIELDS, ops=screens.OPS,
                  presets=screens.PRESETS, describe=screens.describe, research=True, result=None, error=None)


def _screen_frames():
    from .. import lab, scanner
    frames, _ = lab.load(scanner.saved_universe()[:500])
    return frames


@app.post("/screeners", response_class=HTMLResponse)
async def screeners_save(request: Request, u: PrivateUser = Depends(admin_only)):
    from .. import screens
    form = await request.form()
    check_csrf(request, form.get("token", ""))
    preset = form.get("preset", "")
    if preset in screens.PRESETS:
        name, conds = preset, screens.PRESETS[preset]
    else:
        name, conds = form.get("name", ""), []
        for i in range(6):
            left = form.get(f"left{i}", "")
            if not left:
                continue
            right = form.get(f"right{i}", "") or form.get(f"rightnum{i}", "")
            conds.append({"left": left, "op": form.get(f"op{i}", ">"), "right": right, "mult": form.get(f"mult{i}", "1") or 1})
    try:
        await run_in_threadpool(screens.save, name, conds)
    except screens.ScreenError as e:
        return render(request, "p_screeners.html", u, screens=screens.all_screens(), fields=screens.FIELDS,
                      ops=screens.OPS, presets=screens.PRESETS, describe=screens.describe, research=True,
                      result=None, error=str(e))
    return RedirectResponse("/screeners", 303)


@app.post("/screeners/{sid}/{action}", response_class=HTMLResponse)
def screeners_action(request: Request, sid: int, action: str, token: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    from .. import screens
    from .store import Screen
    with Session() as s:
        sc = s.get(Screen, sid)
        if not sc:
            raise HTTPException(404)
        if action == "toggle":
            sc.active = not sc.active
            s.commit()
            return RedirectResponse("/screeners", 303)
        if action == "delete":
            s.delete(sc)
            s.commit()
            return RedirectResponse("/screeners", 303)
        conds, name = sc.conditions, sc.name
    if action not in ("run", "backtest"):
        raise HTTPException(404)
    frames = _screen_frames()
    if action == "run":
        result = {"name": name, "matches": screens.matches(conds, frames), "scanned": len(frames)}
    else:
        ok, m = screens.backtest(conds, frames)
        result = {"name": name, "backtest": m, "passed": ok, "scanned": len(frames)}
    return render(request, "p_screeners.html", u, screens=screens.all_screens(), fields=screens.FIELDS, ops=screens.OPS,
                  presets=screens.PRESETS, describe=screens.describe, research=True, result=result, error=None)


@app.get("/review", response_class=HTMLResponse)
def holdings_review(request: Request, u: PrivateUser = Depends(me)):
    """Score + HOLD/REVIEW/SELL for the signed-in person's own holdings."""
    if not can_see_research(u):
        raise HTTPException(403, "Holdings review uses the admin's research; ask the admin to enable sharing")
    from .. import review
    acct = accounts.account_of(u.id)
    rows = review.run(acct.id if acct else None)
    return render(request, "p_review.html", u, rows=rows.to_dict("records") if not rows.empty else [])


@app.get("/ideas", response_class=HTMLResponse)
def ideas(request: Request, u: PrivateUser = Depends(me)):
    if not can_see_research(u):
        raise HTTPException(403, "Trade ideas are visible to the admin only")
    from .. import bot
    from .store import TradeIdea
    with Session() as s:
        open_ = s.scalars(select(TradeIdea).where(TradeIdea.status == "proposed")
                          .order_by(TradeIdea.made_on.desc(), TradeIdea.p_up.desc()).limit(30)).all()
        live = s.scalars(select(TradeIdea).where(TradeIdea.status == "taken")).all()
        done = s.scalars(select(TradeIdea).where(TradeIdea.r_multiple.is_not(None))
                         .order_by(TradeIdea.closed_on.desc()).limit(30)).all()
    return render(request, "p_ideas.html", u, open_=open_, live=live, done=done, stats=bot.stats())


@app.post("/ideas/{idea_id}/skip")
def skip_idea(request: Request, idea_id: int, token: str = Form(""), u: PrivateUser = Depends(me)):
    check_csrf(request, token)
    if not can_see_research(u):
        raise HTTPException(403)
    from .. import bot
    bot.skip(idea_id)
    return RedirectResponse("/ideas", 303)


@app.get("/learning", response_class=HTMLResponse)
def learning(request: Request, u: PrivateUser = Depends(admin_only)):
    from .. import bot
    from .store import ArmState, Lesson
    with Session() as s:
        arms = s.scalars(select(ArmState).order_by(ArmState.weight.desc())).all()
        lessons = s.scalars(select(Lesson).order_by(Lesson.created_at.desc()).limit(40)).all()
    try:
        from .. import learn_ml
        ml = learn_ml.status()
    except Exception as e:
        ml = {"error": str(e)}
    try:
        from .. import market
        mk, health = market.status(), market.health()
    except Exception as e:
        mk, health = {}, [{"feed": "Health check", "ok": False, "what": str(e)[:120]}]
    from ..market import GROUPS as ctx_groups
    return render(request, "p_learning.html", u, arms=arms, lessons=lessons, stats=bot.stats(), ml=ml, market=mk, health=health,
                  groups=list(ctx_groups))


@app.get("/captures", response_class=HTMLResponse)
def captures(request: Request, u: PrivateUser = Depends(admin_only)):
    browser_capture.run()
    return render(request, "p_captures.html", u, cap=browser_capture.latest_day())


# ------------------------------------------------------------------ admin: family sub-admins + accounts
@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, u: PrivateUser = Depends(admin_only)):
    with Session() as s:
        accts = {a.owner_id: a for a in s.scalars(select(KiteAccount))}
        daccts = {a.owner_id: a for a in s.scalars(select(DhanAccount))}
    return render(request, "p_admin.html", u, users=[x for x in accounts.users() if x.role != "breakglass"],
                  accts=accts, daccts=daccts, audit=accounts.recent_audit(30), bg_used=accounts.breakglass_events_since(7),
                  base_url=settings.PRIVATE_PUBLIC_URL or f"http://127.0.0.1:{settings.PRIVATE_PORT}")


@app.post("/admin/users")
def add_subadmin(request: Request, token: str = Form(""), username: str = Form(...), password: str = Form(...),
                 relation: str = Form(...), display_name: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    try:
        accounts.create_user(username, password, "subadmin", relation, display_name or None, must_change=True,
                             actor=u)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return RedirectResponse("/admin", 303)


@app.post("/admin/accounts")
def link_account(request: Request, token: str = Form(""), owner_id: int = Form(...), label: str = Form(...),
                 api_key: str = Form(...), api_secret: str = Form(...), family_confirmed: str = Form(""),
                 u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    try:
        accounts.link_kite_account(owner_id, label, api_key, api_secret, family_confirmed == "yes", u.id)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return RedirectResponse("/admin", 303)


@app.post("/admin/dhan")
def link_dhan(request: Request, token: str = Form(""), owner_id: int = Form(...), label: str = Form(...),
              client_id: str = Form(...), api_key: str = Form(...), api_secret: str = Form(...),
              family_confirmed: str = Form(""), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    try:
        accounts.link_dhan_account(owner_id, label, client_id, api_key, api_secret, family_confirmed == "yes", u.id)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return RedirectResponse("/admin", 303)


@app.post("/admin/accounts/{acct_id}")
def update_limits(request: Request, acct_id: int, token: str = Form(""), trading_enabled: str = Form(""),
                  max_order_value: float = Form(...), max_orders_per_day: int = Form(...),
                  max_position_pct: float = Form(...), risk_per_trade_pct: float = Form(...),
                  allow_intraday: str = Form(""), broker: str = Form("zerodha"), allow_short: str = Form(""),
                  max_short_value: float = Form(25000.0), u: PrivateUser = Depends(admin_only)):
    check_csrf(request, token)
    with Session() as s:
        a = s.get(DhanAccount if broker == "dhan" else KiteAccount, acct_id)
        if not a:
            raise HTTPException(404)
        a.trading_enabled = trading_enabled == "yes"
        a.max_order_value = max(0.0, min(max_order_value, 1e8))
        a.max_orders_per_day = max(0, min(max_orders_per_day, 200))
        a.max_position_pct = max(0.0, min(max_position_pct, 100.0))
        a.risk_per_trade_pct = max(0.0, min(risk_per_trade_pct, 5.0))
        a.allow_intraday = allow_intraday == "yes"
        a.allow_short = allow_short == "yes" and a.allow_intraday      # shorts are intraday only
        a.max_short_value = max(0.0, min(max_short_value, 1e8))
        accounts.audit(s, u, "limits", a.owner_id,
                       f"{a.label}: trading={'on' if a.trading_enabled else 'off'} max_order={a.max_order_value:.0f} "
                       f"orders/day={a.max_orders_per_day} position%={a.max_position_pct} risk%={a.risk_per_trade_pct} "
                       f"intraday={'on' if a.allow_intraday else 'off'} short={'on' if a.allow_short else 'off'} "
                       f"max_short={a.max_short_value:.0f}")
        s.commit()
    return RedirectResponse("/admin", 303)


def _back(u: PrivateUser) -> str:
    return "/breakglass" if u.role == "breakglass" else "/admin"


@app.post("/admin/users/{uid}/deactivate")
def deactivate(request: Request, uid: int, token: str = Form(""), u: PrivateUser = Depends(recovery_operator)):
    check_csrf(request, token)
    try:
        accounts.set_active(uid, False, u)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return RedirectResponse(_back(u), 303)


@app.post("/admin/users/{uid}/reactivate")
def reactivate(request: Request, uid: int, token: str = Form(""), u: PrivateUser = Depends(recovery_operator)):
    check_csrf(request, token)
    try:
        accounts.set_active(uid, True, u)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return RedirectResponse(_back(u), 303)


@app.post("/admin/users/{uid}/reset-mfa")
def reset_user_mfa(request: Request, uid: int, token: str = Form(""), u: PrivateUser = Depends(recovery_operator)):
    check_csrf(request, token)
    try:
        accounts.reset_mfa(uid, u)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return render(request, "p_msg.html", u, msg="Authenticator removed. They set up a new one at their next sign-in.")


@app.post("/admin/users/{uid}/temp-password")
def temp_user_password(request: Request, uid: int, token: str = Form(""), u: PrivateUser = Depends(recovery_operator)):
    check_csrf(request, token)
    try:
        pw = accounts.set_temp_password(uid, u)
    except accounts.NotAllowed as e:
        return render(request, "p_msg.html", u, msg=str(e))
    return render(request, "p_msg.html", u, msg=f"Temporary password (shown once; tell them in person or by phone): "
                                                f"{pw} — they must replace it after signing in.")


@app.post("/admin/emergency-stop")
def emergency_stop(request: Request, token: str = Form(""), reason: str = Form(""),
                   u: PrivateUser = Depends(recovery_operator)):
    check_csrf(request, token)
    n = accounts.emergency_stop(u, reason[:200])
    return render(request, "p_msg.html", u, msg=f"Trading switched off on {n} account(s). Pending previews can no "
                                                f"longer be confirmed. Protective stop/target orders already placed "
                                                f"stay in place. The admin can switch trading back on per account.")


@app.get("/breakglass", response_class=HTMLResponse)
def breakglass_page(request: Request, u: PrivateUser = Depends(recovery_operator)):
    if u.role != "breakglass":
        return RedirectResponse("/admin", 303)
    return render(request, "p_breakglass.html", u, users=[x for x in accounts.users() if x.role != "breakglass"],
                  audit=accounts.recent_audit(30), expires=accounts._aware(u.expires_at))
