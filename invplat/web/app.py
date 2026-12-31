"""Members' site: FastAPI + server-rendered templates. Invitation-only: every page except sign-in,
invitation acceptance and the privacy notice needs a signed-in account. There is no self sign-up.
Run: uvicorn invplat.web.app:app --host 0.0.0.0 --port 8000"""
from __future__ import annotations
import datetime as dt
import logging
import re
import secrets
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote
from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, or_, select
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from .. import invites
from .. import security as sec
from .. import settings
from ..db import (AdminAudit, AgentRun, BoardRole, Company, Consent, Deal, Event, Filing, Financial, News,
                  Person, Session, Summary, User, Watch, counts, init_db)

HERE = Path(__file__).parent
NOTICE_VERSION = settings.NOTICE_VERSION


@asynccontextmanager
async def lifespan(_app):
    settings.check_production_config()
    init_db()
    yield


app = FastAPI(title=settings.SITE_NAME, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

# Pages anyone may open: signing in (incl. second factor and forced password change), accepting an
# invitation, and the privacy notice people agree to when accepting one. Everything else needs an account.
OPEN_PATHS = {"/login", "/login/mfa", "/mfa/setup", "/password", "/privacy", "/healthz", "/robots.txt",
              "/logout", "/signup"}
OPEN_PREFIXES = ("/static/", "/invite/")


def _signed_in(session) -> bool:
    uid = session.get("uid")
    if not uid:
        return False
    with Session() as s:
        u = s.get(User, uid)
        return bool(u and not u.disabled and session.get("ep") == (u.session_epoch or 0))


async def members_only(request: Request, call_next):
    path = request.url.path
    if path in OPEN_PATHS or path.startswith(OPEN_PREFIXES):
        return await call_next(request)
    if not await run_in_threadpool(_signed_in, request.session):
        request.session.pop("uid", None)
        if request.method == "GET":
            nxt = sec.safe_next(path + (f"?{request.url.query}" if request.url.query else ""))
            return RedirectResponse("/login" + (f"?next={quote(nxt)}" if nxt != "/" else ""), status_code=303)
        return PlainTextResponse("Please log in", status_code=401)
    return await call_next(request)


# Added before SessionMiddleware so it runs inside it (it needs the session).
app.add_middleware(BaseHTTPMiddleware, dispatch=members_only)
app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, same_site="lax",
                   https_only=settings.COOKIE_SECURE, max_age=14 * 86400, session_cookie="kamao_session")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
tpl = Jinja2Templates(directory=HERE / "templates")
tpl.env.globals.update(site=settings.SITE_NAME, disclaimer=settings.DISCLAIMER,
                       contact=settings.CONTACT_EMAIL, show_prices=settings.SHOW_PRICES)
EVENT_LABEL = {"board_meeting": "Board meeting", "results": "Results", "investor_meet": "Investor / analyst meet",
               "agm": "AGM / e-voting", "record_date": "Record date"}
tpl.env.globals["event_label"] = EVENT_LABEL
tpl.env.filters["ist"] = lambda d: (d.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30)))
                                    .strftime("%d %b %Y, %H:%M") if d else "")
tpl.env.filters["cr"] = lambda v: "" if v is None else f"{v:,.0f}" if abs(v) >= 100 else f"{v:,.2f}"
tpl.env.filters["safe_url"] = sec.safe_url


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Defence in depth (Caddy sets these too)."""
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    h.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self'; "
                                            "script-src 'self'; frame-ancestors 'none'; form-action 'self'")
    h["X-Robots-Tag"] = "noindex, nofollow"          # members-only: keep it out of search engines
    if request.url.path.startswith(("/login", "/mfa", "/account", "/admin", "/invite", "/password")):
        h["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------ helpers
def db():
    with Session() as s:
        yield s


def current_user(request: Request, s=Depends(db)) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    u = s.get(User, uid)
    if not u or u.disabled or request.session.get("ep") != (u.session_epoch or 0):   # revoked or switched off
        request.session.clear()
        return None
    return u


def csrf(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


def check_csrf(request: Request, token: str):
    if not sec.same(token, request.session.get("csrf")):
        raise HTTPException(400, "Form expired, please reload the page")


def render(request: Request, name: str, user=None, **ctx):
    return tpl.TemplateResponse(request, name, {"user": user, "csrf": csrf(request), **ctx})


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"     # real IP via uvicorn --proxy-headers


def throttle(key: str, limit=8, window=600):
    if sec.throttle_hit(key, limit, window):
        raise HTTPException(429, "Too many attempts, try again in a few minutes")


def start_session(request: Request, u: User, mfa: bool):
    request.session.clear()                       # new session id material (no fixation)
    request.session["uid"] = u.id
    request.session["ep"] = u.session_epoch or 0
    if mfa:
        request.session["mfa_at"] = dt.datetime.now(dt.timezone.utc).timestamp()
    with Session() as s2:
        row = s2.get(User, u.id)
        if row:
            row.last_login_at = dt.datetime.now(dt.timezone.utc)
            s2.commit()


def governance_flags(s, isin: str) -> list[str]:
    """Factual flags from filings in the last 12 months — counts, not judgements."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=365)
    q = lambda *conds: s.scalar(select(func.count(Filing.id)).where(Filing.isin == isin,
                                                                     Filing.filed_at >= since, *conds)) or 0
    exits = q(Filing.category == "kmp_change",
              or_(Filing.subject.ilike("%resign%"), Filing.detail.ilike("%resign%"),
                  Filing.detail.ilike("%cessation%")))
    out = []
    if exits >= 2:
        out.append(f"{exits} director/KMP resignation filings in 12 months")
    if q(Filing.category == "auditor"):
        out.append("Auditor-related filing in 12 months")
    if (n := q(Filing.category == "pledge")):
        out.append(f"{n} pledge/encumbrance disclosures in 12 months")
    if (n := q(Filing.category == "litigation")):
        out.append(f"{n} litigation/regulatory filings in 12 months")
    return out


# ------------------------------------------------------------------ public pages
@app.get("/", response_class=HTMLResponse)
def home(request: Request, s=Depends(db), user=Depends(current_user)):
    today = dt.date.today()
    events = s.execute(select(Event, Company).join(Company, Company.isin == Event.isin, isouter=True)
                       .where(Event.event_date >= today, Event.event_date <= today + dt.timedelta(days=7))
                       .order_by(Event.event_date).limit(25)).all()
    filings = s.execute(select(Filing, Company, Summary).join(Company, Company.isin == Filing.isin, isouter=True)
                        .join(Summary, Summary.filing_id == Filing.id, isouter=True)
                        .order_by(Filing.filed_at.desc()).limit(25)).all()
    news = s.scalars(select(News).order_by(News.published_at.desc()).limit(15)).all()
    return render(request, "home.html", user, events=events, filings=filings, news=news, stats=counts())


@app.get("/companies", response_class=HTMLResponse)
def companies(request: Request, q: str = "", s=Depends(db), user=Depends(current_user)):
    rows = []
    if q.strip():
        like = f"%{q.strip()}%"
        rows = s.scalars(select(Company).where(or_(Company.name.ilike(like), Company.nse_symbol.ilike(like),
                                                   Company.bse_code == q.strip(), Company.isin == q.strip().upper()))
                         .order_by(Company.name).limit(50)).all()
    return render(request, "companies.html", user, rows=rows, q=q)


@app.get("/c/{key}", response_class=HTMLResponse)
def dossier(request: Request, key: str, s=Depends(db), user=Depends(current_user)):
    c = s.scalar(select(Company).where(or_(Company.nse_symbol == key.upper(), Company.isin == key.upper(),
                                           Company.bse_code == key)))
    if not c:
        raise HTTPException(404, "Company not found")
    limit = 60 if user else 5
    filings = s.execute(select(Filing, Summary).join(Summary, Summary.filing_id == Filing.id, isouter=True)
                        .where(Filing.isin == c.isin).order_by(Filing.filed_at.desc()).limit(limit)).all()
    ctx = dict(c=c, filings=filings, full=bool(user))
    if user:
        ctx["roles"] = s.execute(select(BoardRole, Person).join(Person).where(BoardRole.isin == c.isin)
                                 .order_by(BoardRole.end_date.is_not(None), BoardRole.start_date.desc())).all()
        ctx["events"] = s.scalars(select(Event).where(Event.isin == c.isin)
                                  .order_by(Event.event_date.desc()).limit(20)).all()
        ctx["flags"] = governance_flags(s, c.isin)
        recent = s.scalars(select(News).order_by(News.published_at.desc()).limit(2000)).all()
        ctx["news"] = [n for n in recent if c.nse_symbol in (n.symbols or [])][:15] if c.nse_symbol else []
        fin = s.scalars(select(Financial).where(Financial.isin == c.isin, Financial.period_type == "FY",
                                                Financial.consolidated.is_(True))).all()
        years = sorted({f.period_end for f in fin})[-10:]
        grid = defaultdict(dict)
        for f in fin:
            grid[f.line_item][f.period_end] = f.value
        ctx["fin_years"], ctx["fin"] = years, grid
        ctx["fin_rows"] = [r for r in ("sales", "total_expenses", "interest", "depreciation", "pbt", "tax",
                                       "net_profit", "eps_basic") if r in grid]
        ctx["watching"] = bool(s.scalar(select(Watch.id).where(Watch.user_id == user.id, Watch.isin == c.isin)))
    return render(request, "company.html", user, **ctx)


@app.get("/calendar", response_class=HTMLResponse)
def calendar(request: Request, kind: str = "", mine: int = 0, s=Depends(db), user=Depends(current_user)):
    today = dt.date.today()
    q = (select(Event, Company).join(Company, Company.isin == Event.isin, isouter=True)
         .where(Event.event_date >= today, Event.event_date <= today + dt.timedelta(days=45)))
    if kind in EVENT_LABEL:
        q = q.where(Event.kind == kind)
    if mine and user:
        q = q.where(Event.isin.in_(select(Watch.isin).where(Watch.user_id == user.id)))
    return render(request, "calendar.html", user, rows=s.execute(q.order_by(Event.event_date).limit(400)).all(),
                  kind=kind, mine=mine)


@app.get("/news", response_class=HTMLResponse)
def news_page(request: Request, s=Depends(db), user=Depends(current_user)):
    rows = s.scalars(select(News).order_by(News.published_at.desc()).limit(100)).all()
    return render(request, "news.html", user, rows=rows)


@app.get("/about", response_class=HTMLResponse)
def about(request: Request, user=Depends(current_user)):
    return render(request, "about.html", user, stats=counts())


@app.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request, user=Depends(current_user)):
    return render(request, "privacy.html", user, version=NOTICE_VERSION)


# ------------------------------------------------------------------ auth (DPDP-aware)
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.get("/signup")
@app.post("/signup")
def signup_closed():
    """No self sign-up: accounts are by invitation only."""
    return RedirectResponse("/login?invite_only=1", status_code=303)


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /\n"


@app.get("/invite/{token}", response_class=HTMLResponse)
def invite_form(request: Request, token: str):
    throttle(f"invite:ip:{client_ip(request)}", limit=60, window=600)
    inv = invites.find(token)
    if not inv:
        return render(request, "invite.html", None, inv=None, token="", error=None)
    request.session.clear()                       # a different person's session must not carry over
    return render(request, "invite.html", None, inv=inv, token=token, error=None)


@app.post("/invite/{token}")
def invite_accept(request: Request, token: str, name: str = Form(""), password: str = Form(""),
                  confirm: str = Form(""), consent_account: str = Form(""), consent_alerts: str = Form(""),
                  csrf_token: str = Form("", alias="token")):
    check_csrf(request, csrf_token)
    throttle(f"invite:ip:{client_ip(request)}", limit=60, window=600)
    inv = invites.find(token)
    err = None
    if not inv:
        err = "This invitation link has expired or was already used. Ask the admin for a new one."
    elif password != confirm:
        err = "The passwords don't match."
    elif consent_account != "yes":
        err = "Please accept the privacy notice to create your account."
    if not err:
        try:
            u = invites.accept(token, name, password, consent_alerts == "yes")
        except invites.InviteError as e:
            err = str(e)
    if err:
        return render(request, "invite.html", None, inv=inv, token=token if inv else "", error=err)
    if u.is_admin:                                # admins set up the authenticator before anything else
        request.session.clear()
        request.session.update(pending_uid=u.id, pending_at=_now(), next="/admin")
        return RedirectResponse("/mfa/setup", status_code=303)
    start_session(request, u, mfa=False)
    return RedirectResponse("/", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/", invite_only: int = 0, user=Depends(current_user)):
    if user:
        return RedirectResponse(sec.safe_next(next), status_code=303)
    return render(request, "login.html", None, error=None, next=sec.safe_next(next), invite_only=invite_only)


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), token: str = Form(""),
          next: str = Form("/"), s=Depends(db)):
    check_csrf(request, token)
    email = email.strip().lower()
    throttle(f"login:ip:{client_ip(request)}", limit=30, window=600)
    throttle(f"login:acct:{email}", limit=8, window=600)
    u = s.scalar(select(User).where(User.email == email))
    if not sec.verify_password(password, u.password_hash if u else None) or u.disabled:
        return render(request, "login.html", None, error="Email or password is incorrect.", next=sec.safe_next(next))
    sec.throttle_clear(f"login:acct:{email}")
    if u.mfa_enabled or u.is_admin:
        # password OK, second factor pending: no "uid" in the session yet
        request.session.clear()
        request.session.update(pending_uid=u.id, pending_at=_now(), next=sec.safe_next(next))
        return RedirectResponse("/login/mfa" if u.mfa_enabled else "/mfa/setup", status_code=303)
    start_session(request, u, mfa=False)
    return RedirectResponse(sec.safe_next(next), status_code=303)


def _now() -> float:
    return dt.datetime.now(dt.timezone.utc).timestamp()


PENDING_TTL_S = 300


def pending_user(request: Request, s) -> User | None:
    uid, at = request.session.get("pending_uid"), request.session.get("pending_at", 0)
    if not uid or _now() - at > PENDING_TTL_S:
        return None
    u = s.get(User, uid)
    return None if u is None or u.disabled else u


@app.get("/login/mfa", response_class=HTMLResponse)
def mfa_form(request: Request, s=Depends(db)):
    if not pending_user(request, s):
        return RedirectResponse("/login", status_code=303)
    return render(request, "mfa_verify.html", None, error=None)


@app.post("/login/mfa")
def mfa_verify(request: Request, code: str = Form(""), token: str = Form(""), s=Depends(db)):
    check_csrf(request, token)
    u = pending_user(request, s)
    if not u or not u.mfa_enabled:
        return RedirectResponse("/login", status_code=303)
    throttle(f"mfa:{u.id}", limit=6, window=600)
    secret = sec.decrypt_secret(u.mfa_secret_enc)
    ok = False
    if secret and (step := sec.verify_totp(secret, code, u.mfa_last_step)) is not None:
        u.mfa_last_step, ok = step, True
    elif (remaining := sec.use_recovery_code(code, u.recovery_hashes or [])) is not None:
        u.recovery_hashes, ok = remaining, True
    if not ok:
        return render(request, "mfa_verify.html", None, error="That code didn't work. Try the current code.")
    s.commit()
    sec.throttle_clear(f"mfa:{u.id}")
    nxt = request.session.get("next", "/")
    start_session(request, u, mfa=True)
    return RedirectResponse(sec.safe_next(nxt), status_code=303)


def setup_user(request: Request, s, user: User | None) -> User | None:
    return user or pending_user(request, s)


@app.get("/mfa/setup", response_class=HTMLResponse)
def mfa_setup_form(request: Request, s=Depends(db), user=Depends(current_user)):
    u = setup_user(request, s, user)
    if not u:
        return RedirectResponse("/login", status_code=303)
    if u.mfa_enabled:
        return RedirectResponse("/account", status_code=303)
    secret = sec.decrypt_secret(u.mfa_secret_enc)
    if not secret:                       # create once, keep until confirmed (stable across reloads)
        secret = sec.new_totp_secret()
        u.mfa_secret_enc = sec.encrypt_secret(secret)
        s.commit()
    uri = sec.provisioning_uri(secret, u.email)
    return render(request, "mfa_setup.html", user, qr=sec.qr_svg_data_uri(uri), secret=secret,
                  forced=user is None, error=None)


@app.post("/mfa/setup")
def mfa_setup(request: Request, code: str = Form(""), token: str = Form(""), s=Depends(db),
              user=Depends(current_user)):
    check_csrf(request, token)
    u = setup_user(request, s, user)
    if not u or u.mfa_enabled:
        return RedirectResponse("/login", status_code=303)
    throttle(f"mfa:{u.id}", limit=6, window=600)
    secret = sec.decrypt_secret(u.mfa_secret_enc)
    step = sec.verify_totp(secret, code, None) if secret else None
    if step is None:
        uri = sec.provisioning_uri(secret, u.email)
        return render(request, "mfa_setup.html", user, qr=sec.qr_svg_data_uri(uri), secret=secret,
                      forced=user is None, error="That code didn't match. Check your phone's clock and try again.")
    codes, hashes = sec.new_recovery_codes()
    u.mfa_enabled, u.mfa_last_step, u.recovery_hashes = True, step, hashes
    u.session_epoch = (u.session_epoch or 0) + 1          # sign out other sessions
    s.commit()
    nxt = request.session.get("next", "/account")
    start_session(request, u, mfa=True)
    return render(request, "recovery_codes.html", u, codes=codes, next=sec.safe_next(nxt, "/account"))


@app.post("/mfa/disable")
def mfa_disable(request: Request, code: str = Form(""), token: str = Form(""), s=Depends(db),
                user=Depends(current_user)):
    check_csrf(request, token)
    if not user:
        raise HTTPException(401)
    if user.is_admin:
        raise HTTPException(400, "Two-step verification is required for admin accounts")
    throttle(f"mfa:{user.id}", limit=6, window=600)
    secret = sec.decrypt_secret(user.mfa_secret_enc)
    if not secret or sec.verify_totp(secret, code, user.mfa_last_step) is None:
        raise HTTPException(400, "Enter a current code from your authenticator app to turn this off")
    u = s.get(User, user.id)
    u.mfa_enabled, u.mfa_secret_enc, u.mfa_last_step, u.recovery_hashes = False, None, None, []
    s.commit()
    return RedirectResponse("/account", status_code=303)


@app.post("/logout")
def logout(request: Request, token: str = Form("")):
    check_csrf(request, token)
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.post("/account/logout-everywhere")
def logout_everywhere(request: Request, token: str = Form(""), s=Depends(db), user=Depends(current_user)):
    check_csrf(request, token)
    if user:
        u = s.get(User, user.id)
        u.session_epoch = (u.session_epoch or 0) + 1
        s.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


def require_user(user=Depends(current_user)) -> User:
    if not user:
        raise HTTPException(401, "Please log in")
    if user.must_change_password:
        raise StepUp("/password")
    return user


class StepUp(Exception):
    pass


@app.exception_handler(StepUp)
def _step_up(request: Request, exc: StepUp):
    return RedirectResponse(str(exc) or "/login/mfa", status_code=303)


def require_admin(request: Request, user=Depends(current_user)) -> User:
    """Admins need a password AND a fresh second factor (re-verified every ADMIN_MFA_MAX_AGE_H)."""
    if not user:
        raise HTTPException(401, "Please log in")
    if not user.is_admin:
        raise HTTPException(403)
    fresh = _now() - request.session.get("mfa_at", 0) < settings.ADMIN_MFA_MAX_AGE_H * 3600
    if not (user.mfa_enabled and fresh):
        request.session.clear()
        request.session.update(pending_uid=user.id, pending_at=_now(), next=request.url.path)
        raise StepUp("/login/mfa" if user.mfa_enabled else "/mfa/setup")
    if user.must_change_password:
        raise StepUp("/password")
    return user


@app.get("/password", response_class=HTMLResponse)
def password_form(request: Request, user=Depends(current_user)):
    if not user:
        return RedirectResponse("/login", status_code=303)
    return render(request, "password.html", user, error=None, forced=user.must_change_password)


@app.post("/password")
def change_password(request: Request, current: str = Form(""), new: str = Form(""), confirm: str = Form(""),
                    token: str = Form(""), s=Depends(db), user=Depends(current_user)):
    """Change password. Forced once for installer-created admins (their first password is stored in a
    root-only file on the server, so it must stop working). Signs out every other session."""
    check_csrf(request, token)
    if not user:
        return RedirectResponse("/login", status_code=303)
    throttle(f"pw:{user.id}", limit=6, window=600)
    err = None
    if not sec.verify_password(current, user.password_hash):
        err = "Your current password is incorrect."
    elif new != confirm:
        err = "The new passwords don't match."
    elif new == current:
        err = "Choose a password different from the current one."
    else:
        err = sec.password_problem(new)
    if err:
        return render(request, "password.html", user, error=err, forced=user.must_change_password)
    u = s.get(User, user.id)
    u.password_hash, u.must_change_password = sec.hash_password(new), False
    u.session_epoch = (u.session_epoch or 0) + 1
    s.commit()
    mfa_at = request.session.get("mfa_at")
    start_session(request, u, mfa=bool(mfa_at))
    if mfa_at:
        request.session["mfa_at"] = mfa_at            # keep the second factor just verified
    return RedirectResponse("/admin" if u.is_admin else "/account", status_code=303)


@app.get("/account", response_class=HTMLResponse)
def account(request: Request, s=Depends(db), user=Depends(require_user)):
    watch = s.execute(select(Company).join(Watch, Watch.isin == Company.isin)
                      .where(Watch.user_id == user.id).order_by(Company.name)).scalars().all()
    latest = {}
    for c in s.scalars(select(Consent).where(Consent.user_id == user.id).order_by(Consent.at)):
        latest[c.purpose] = c
    return render(request, "account.html", user, watch=watch, consents=latest,
                  recovery_left=len(user.recovery_hashes or []))


@app.post("/watch/{isin}")
def toggle_watch(request: Request, isin: str, token: str = Form(""), s=Depends(db), user=Depends(require_user)):
    check_csrf(request, token)
    w = s.scalar(select(Watch).where(Watch.user_id == user.id, Watch.isin == isin))
    if w:
        s.delete(w)
    elif s.get(Company, isin):
        s.add(Watch(user_id=user.id, isin=isin))
    s.commit()
    c = s.get(Company, isin)
    return RedirectResponse(f"/c/{c.nse_symbol or c.isin}" if c else "/account", status_code=303)


@app.post("/account/consent")
def update_consent(request: Request, email_alerts: str = Form(""), token: str = Form(""), s=Depends(db),
                   user=Depends(require_user)):
    check_csrf(request, token)
    s.add(Consent(user_id=user.id, purpose="email_alerts", notice_version=NOTICE_VERSION,
                  granted=email_alerts == "yes"))
    s.commit()
    return RedirectResponse("/account", status_code=303)


@app.get("/account/export")
def export(s=Depends(db), user=Depends(require_user)):
    """DPDP right to access: everything we hold about this user (secrets excluded)."""
    data = {"email": user.email, "name": user.name, "created_at": user.created_at.isoformat(),
            "two_step_verification": bool(user.mfa_enabled),
            "watchlist": list(s.scalars(select(Watch.isin).where(Watch.user_id == user.id))),
            "consents": [{"purpose": c.purpose, "granted": c.granted, "notice": c.notice_version,
                          "at": c.at.isoformat()} for c in s.scalars(select(Consent).where(Consent.user_id == user.id))]}
    return JSONResponse(data, headers={"Content-Disposition": "attachment; filename=my-data.json"})


@app.post("/account/delete")
def delete_account(request: Request, password: str = Form(""), token: str = Form(""), s=Depends(db),
                   user=Depends(require_user)):
    """DPDP right to erasure: removes the account, watchlist and consent records. Needs the password."""
    check_csrf(request, token)
    throttle(f"delete:{user.id}", limit=5, window=600)
    if not sec.verify_password(password, user.password_hash):
        raise HTTPException(400, "Password is incorrect")
    s.execute(delete(Watch).where(Watch.user_id == user.id))
    s.execute(delete(Consent).where(Consent.user_id == user.id))
    s.delete(s.get(User, user.id))
    s.commit()
    request.session.clear()
    return RedirectResponse("/login?deleted=1", status_code=303)


# ------------------------------------------------------------------ admin console
def _agents() -> dict:
    from ..agents import company_master, digest, filings, flows, fundamentals, housekeeping, news
    return {"companies": ("Company list", company_master.run), "filings": ("Filings (last day)", filings.run),
            "fundamentals": ("Results & annual-report XBRL (NSE feeds)", fundamentals.run),
            "news": ("News headlines", news.run), "flows": ("Bulk / block deals", flows.run),
            "digest": ("AI summaries", digest.run), "housekeeping": ("Clean-up of old data (weekly)", housekeeping.run)}


_RUNNING: set[str] = set()
_RUN_LOCK = threading.Lock()


def _run_agent(name: str):
    try:
        _agents()[name][1]()
    except Exception:                                  # agents record their own failures in AgentRun
        pass
    finally:
        with _RUN_LOCK:
            _RUNNING.discard(name)


def _target(s, uid: int) -> User:
    u = s.get(User, uid)
    if not u:
        raise HTTPException(404, "No such person")
    return u


def _admin_msg(request: Request, user: User, title: str, msg: str, secret: str | None = None, back: str = "/admin/people"):
    return render(request, "admin_msg.html", user, title=title, msg=msg, secret=secret, back=back, tab="people")


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, s=Depends(db), user=Depends(require_admin)):
    runs = s.scalars(select(AgentRun).order_by(AgentRun.started_at.desc()).limit(60)).all()
    last = {}
    for r in s.scalars(select(AgentRun).order_by(AgentRun.started_at.desc()).limit(500)):
        last.setdefault(r.agent, r)
    agents = [(k, label, last.get(k), k in _RUNNING) for k, (label, _f) in _agents().items()]
    people = s.scalar(select(func.count(User.id))) or 0
    week = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
    active = s.scalar(select(func.count(User.id)).where(User.last_login_at >= week)) or 0
    return render(request, "admin.html", user, tab="overview", runs=runs, agents=agents, stats=counts(),
                  deals=s.scalar(select(func.count(Deal.id))), people=people, active=active,
                  pending=len(invites.pending()), no_mfa=s.scalar(select(func.count(User.id)).where(
                      User.is_admin.is_(True), User.mfa_enabled.is_(False))) or 0)


@app.post("/admin/companies/upload", response_class=HTMLResponse)
async def admin_upload_companies(request: Request, s=Depends(db), user=Depends(require_admin)):
    """NSE's company and industry lists, for a server NSE doesn't answer."""
    form = await request.form(max_files=2, max_fields=5)
    check_csrf(request, str(form.get("token") or ""))
    from ..agents import company_master
    try:
        files = [f for f in form.getlist("files") if hasattr(f, "read")]
        raw = [await f.read(5_000_001) for f in files]
        raw = [x for x in raw if x]
        if not raw or any(len(x) > 5_000_000 for x in raw):
            raise ValueError("choose one or two CSV files, each up to 5 MB")
        n = await run_in_threadpool(company_master.load_files, [x.decode("utf-8-sig", errors="replace") for x in raw])
        title, msg = "Company list updated", f"{n:,} companies read. Filings that found no company before are read again on the next check."
    except ValueError as e:
        title, msg = "Nothing was changed", str(e)[:300]
    except Exception as e:
        logging.getLogger("invplat").exception("company list upload failed")
        title, msg = "Nothing was changed", f"That file couldn't be read ({type(e).__name__})."
    invites.audit(s, user.email, "upload_companies", title)
    s.commit()
    return render(request, "admin_msg.html", user, title=title, msg=msg, secret=None, back="/admin", tab="overview")


@app.post("/admin/agents/{name}/run")
def admin_run_agent(request: Request, name: str, background: BackgroundTasks, token: str = Form(""),
                    s=Depends(db), user=Depends(require_admin)):
    check_csrf(request, token)
    if name not in _agents():
        raise HTTPException(404)
    with _RUN_LOCK:
        if name in _RUNNING:
            return RedirectResponse("/admin?busy=" + name, status_code=303)
        _RUNNING.add(name)
    invites.audit(s, user.email, "run_agent", name)
    s.commit()
    background.add_task(_run_agent, name)
    return RedirectResponse("/admin?started=" + name, status_code=303)


@app.get("/admin/people", response_class=HTMLResponse)
def admin_people(request: Request, s=Depends(db), user=Depends(require_admin)):
    people = s.scalars(select(User).order_by(User.is_admin.desc(), User.created_at)).all()
    return render(request, "admin_people.html", user, tab="people", people=people, pending=invites.pending(),
                  invite_days=settings.INVITE_DAYS, error=None)


@app.post("/admin/invites", response_class=HTMLResponse)
def admin_invite(request: Request, email: str = Form(""), name: str = Form(""), role: str = Form("member"),
                 days: int = Form(0), token: str = Form(""), s=Depends(db), user=Depends(require_admin)):
    check_csrf(request, token)
    try:
        inv, raw = invites.create(email, is_admin=role == "admin", name=name, created_by=user, days=days or None)
    except invites.InviteError as e:
        people = s.scalars(select(User).order_by(User.is_admin.desc(), User.created_at)).all()
        return render(request, "admin_people.html", user, tab="people", people=people, pending=invites.pending(),
                      invite_days=settings.INVITE_DAYS, error=str(e))
    url = invites.link(raw)
    text = (f"You're invited to {settings.SITE_NAME}. Open this link to create your account "
            f"(valid until {inv.expires_at.strftime('%d %b %Y')}): {url}")
    return render(request, "admin_invite.html", user, tab="people", inv=inv, url=url,
                  mailto=f"mailto:{quote(inv.email)}?subject={quote('Your ' + settings.SITE_NAME + ' invitation')}"
                         f"&body={quote(text)}",
                  whatsapp="https://wa.me/?text=" + quote(text))


@app.post("/admin/invites/{invite_id}/revoke")
def admin_invite_revoke(request: Request, invite_id: int, token: str = Form(""), user=Depends(require_admin)):
    check_csrf(request, token)
    invites.revoke(invite_id, user)
    return RedirectResponse("/admin/people", status_code=303)


@app.post("/admin/people/{uid}/{action}", response_class=HTMLResponse)
def admin_person_action(request: Request, uid: int, action: str, token: str = Form(""), s=Depends(db),
                        user=Depends(require_admin)):
    """One place for every per-person action, each audited. Nobody can lock themselves out by accident,
    and there is always at least one active admin."""
    check_csrf(request, token)
    u = _target(s, uid)
    me_ = u.id == user.id
    admins = s.scalar(select(func.count(User.id)).where(User.is_admin.is_(True), User.disabled.is_(False))) or 0
    if action in ("disable", "remove_admin", "delete") and me_:
        return _admin_msg(request, user, "Not allowed", "You can't do that to your own account here.")
    if action in ("disable", "remove_admin", "delete") and u.is_admin and not u.disabled and admins <= 1:
        return _admin_msg(request, user, "Not allowed", "This is the last active admin. Make someone else an admin first.")
    secret, msg, email = None, "", u.email
    if action == "reset_password":
        secret = secrets.token_urlsafe(12)
        u.password_hash, u.must_change_password = sec.hash_password(secret), True
        u.session_epoch = (u.session_epoch or 0) + 1
        msg = (f"Temporary password for {u.email}. Give it to them in person or by phone. It works once: "
               "after signing in they must choose their own.")
    elif action == "reset_mfa":
        u.mfa_enabled, u.mfa_secret_enc, u.mfa_last_step, u.recovery_hashes = False, None, None, []
        u.session_epoch = (u.session_epoch or 0) + 1
        msg = (f"Authenticator removed for {u.email}. " + ("As an admin they'll set up a new one at their next sign-in."
               if u.is_admin else "They can set up a new one from their account page."))
    elif action == "make_admin":
        u.is_admin, u.session_epoch = True, (u.session_epoch or 0) + 1
        msg = f"{u.email} is now an admin. They'll be asked to set up an authenticator at their next sign-in."
    elif action == "remove_admin":
        u.is_admin, u.session_epoch = False, (u.session_epoch or 0) + 1
        msg = f"{u.email} is no longer an admin."
    elif action == "disable":
        u.disabled, u.session_epoch = True, (u.session_epoch or 0) + 1
        msg = f"{u.email} can no longer sign in. Their data is kept; you can turn the account back on any time."
    elif action == "enable":
        u.disabled = False
        msg = f"{u.email} can sign in again."
    elif action == "sign_out":
        u.session_epoch = (u.session_epoch or 0) + 1
        msg = f"{u.email} is signed out on every device."
    elif action == "delete":
        s.execute(delete(Watch).where(Watch.user_id == u.id))
        s.execute(delete(Consent).where(Consent.user_id == u.id))
        s.delete(u)
        msg = f"{email} and their watchlist and consent records were deleted."
    else:
        raise HTTPException(404)
    invites.audit(s, user.email, action, email)
    s.commit()
    return _admin_msg(request, user, "Done", msg, secret=secret)


@app.get("/admin/activity", response_class=HTMLResponse)
def admin_activity(request: Request, s=Depends(db), user=Depends(require_admin)):
    rows = s.scalars(select(AdminAudit).order_by(AdminAudit.at.desc()).limit(200)).all()
    return render(request, "admin_activity.html", user, tab="activity", rows=rows)


@app.get("/healthz")
def health():
    return {"ok": True}
