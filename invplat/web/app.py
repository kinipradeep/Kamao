"""Public site: FastAPI + server-rendered templates.
Run: uvicorn invplat.web.app:app --host 0.0.0.0 --port 8000"""
from __future__ import annotations
import datetime as dt
import json
import re
import secrets
import time
from collections import defaultdict
from pathlib import Path
import bcrypt
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, or_, select
from starlette.middleware.sessions import SessionMiddleware
from .. import settings
from ..db import (AgentRun, BoardRole, Company, Consent, Deal, Event, Filing, Financial, News, Person,
                  Session, Summary, User, Watch, counts, init_db)

HERE = Path(__file__).parent
NOTICE_VERSION = "2026-12-01"
app = FastAPI(title=settings.SITE_NAME, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, same_site="lax",
                   https_only=settings.SECRET_KEY != "dev-only-change-me", max_age=14 * 86400)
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


@app.on_event("startup")
def _startup():
    init_db()


# ------------------------------------------------------------------ helpers
def db():
    with Session() as s:
        yield s


def current_user(request: Request, s=Depends(db)) -> User | None:
    uid = request.session.get("uid")
    return s.get(User, uid) if uid else None


def csrf(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


def check_csrf(request: Request, token: str):
    if not token or token != request.session.get("csrf"):
        raise HTTPException(400, "Form expired, please reload the page")


def render(request: Request, name: str, user=None, **ctx):
    return tpl.TemplateResponse(request, name, {"user": user, "csrf": csrf(request), **ctx})


_attempts: dict[str, list[float]] = defaultdict(list)


def throttle(key: str, limit=8, window=600):
    now = time.time()
    _attempts[key] = [t for t in _attempts[key] if now - t < window]
    if len(_attempts[key]) >= limit:
        raise HTTPException(429, "Too many attempts, try again in a few minutes")
    _attempts[key].append(now)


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


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request, user=Depends(current_user)):
    return render(request, "signup.html", user, error=None)


@app.post("/signup")
def signup(request: Request, email: str = Form(...), password: str = Form(...), name: str = Form(""),
           consent_account: str = Form(""), consent_alerts: str = Form(""), token: str = Form(""),
           s=Depends(db)):
    check_csrf(request, token)
    throttle(f"signup:{request.client.host if request.client else ''}")
    email = email.strip().lower()
    err = None
    if not EMAIL.match(email):
        err = "Enter a valid email address."
    elif len(password) < 10:
        err = "Use at least 10 characters for your password."
    elif consent_account != "yes":
        err = "Please accept the privacy notice to create an account."
    elif s.scalar(select(User.id).where(User.email == email)):
        err = "An account with this email already exists."
    if err:
        return render(request, "signup.html", None, error=err)
    u = User(email=email, name=name.strip()[:120] or None,
             password_hash=bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode())
    s.add(u)
    s.flush()
    s.add(Consent(user_id=u.id, purpose="account", notice_version=NOTICE_VERSION, granted=True))
    s.add(Consent(user_id=u.id, purpose="email_alerts", notice_version=NOTICE_VERSION, granted=consent_alerts == "yes"))
    s.commit()
    request.session.clear()
    request.session["uid"] = u.id
    return RedirectResponse("/account", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, user=Depends(current_user)):
    return render(request, "login.html", user, error=None)


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), token: str = Form(""),
          s=Depends(db)):
    check_csrf(request, token)
    throttle(f"login:{email.lower()}")
    u = s.scalar(select(User).where(User.email == email.strip().lower()))
    if not u or not bcrypt.checkpw(password.encode(), u.password_hash.encode()):
        return render(request, "login.html", None, error="Email or password is incorrect.")
    request.session.clear()
    request.session["uid"] = u.id
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, token: str = Form("")):
    check_csrf(request, token)
    request.session.clear()
    return RedirectResponse("/", status_code=303)


def require_user(user=Depends(current_user)) -> User:
    if not user:
        raise HTTPException(401, "Please log in")
    return user


@app.get("/account", response_class=HTMLResponse)
def account(request: Request, s=Depends(db), user=Depends(require_user)):
    watch = s.execute(select(Company).join(Watch, Watch.isin == Company.isin)
                      .where(Watch.user_id == user.id).order_by(Company.name)).scalars().all()
    latest = {}
    for c in s.scalars(select(Consent).where(Consent.user_id == user.id).order_by(Consent.at)):
        latest[c.purpose] = c
    return render(request, "account.html", user, watch=watch, consents=latest)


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
    """DPDP right to access: everything we hold about this user."""
    data = {"email": user.email, "name": user.name, "created_at": user.created_at.isoformat(),
            "watchlist": list(s.scalars(select(Watch.isin).where(Watch.user_id == user.id))),
            "consents": [{"purpose": c.purpose, "granted": c.granted, "notice": c.notice_version,
                          "at": c.at.isoformat()} for c in s.scalars(select(Consent).where(Consent.user_id == user.id))]}
    return JSONResponse(data, headers={"Content-Disposition": "attachment; filename=my-data.json"})


@app.post("/account/delete")
def delete_account(request: Request, confirm: str = Form(""), token: str = Form(""), s=Depends(db),
                   user=Depends(require_user)):
    """DPDP right to erasure: removes the account, watchlist and consent records."""
    check_csrf(request, token)
    if confirm.strip().lower() != user.email:
        raise HTTPException(400, "Type your email to confirm deletion")
    s.execute(delete(Watch).where(Watch.user_id == user.id))
    s.execute(delete(Consent).where(Consent.user_id == user.id))
    s.delete(s.get(User, user.id))
    s.commit()
    request.session.clear()
    return RedirectResponse("/?deleted=1", status_code=303)


# ------------------------------------------------------------------ admin
@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, s=Depends(db), user=Depends(require_user)):
    if not user.is_admin:
        raise HTTPException(403)
    runs = s.scalars(select(AgentRun).order_by(AgentRun.started_at.desc()).limit(60)).all()
    deals = s.scalar(select(func.count(Deal.id)))
    return render(request, "admin.html", user, runs=runs, stats=counts(), deals=deals,
                  users=s.scalar(select(func.count(User.id))))


@app.get("/healthz")
def health():
    return {"ok": True}
