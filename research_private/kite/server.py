"""Private dashboard — YOUR eyes only. Binds to 127.0.0.1; reach it with
    ssh -L 8765:127.0.0.1:8765 you@your-vm      then open http://127.0.0.1:8765
Register http://127.0.0.1:8765/kite/callback as the redirect URL in the Kite developer console.
Never expose this port publicly: Kite data may not be displayed to anyone else."""
from __future__ import annotations
import html
import secrets
import pandas as pd
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from . import auth, settings, sync
from .client import NotLoggedIn, get_client
from .store import LatestTick, Session, init_db

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_TESTING = __import__("os").getenv("KAMAO_TESTING") == "1"
basic = HTTPBasic()
CSRF = secrets.token_urlsafe(24)          # per-process; forms carry it
_LOGIN_STATES: dict[str, float] = {}      # one-time OAuth-style state values (login CSRF protection)
STATE_TTL_S = 600


def owner(cred: HTTPBasicCredentials = Depends(basic)):
    ok = settings.PRIVATE_PASSWORD and secrets.compare_digest(cred.username, settings.PRIVATE_USER) \
        and secrets.compare_digest(cred.password, settings.PRIVATE_PASSWORD)
    if not ok:
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})
    return cred.username


@app.middleware("http")
async def local_only(request: Request, call_next):
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1") and not (host == "testclient" and _TESTING):
        return HTMLResponse("Forbidden", status_code=403)
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def page(body: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Private research</title><style>body{{font:15px system-ui;margin:24px;max-width:1100px;color:#14202b}}
table{{border-collapse:collapse;width:100%;margin:8px 0 24px}}td,th{{padding:6px 8px;border-bottom:1px solid #e3e8ec;text-align:right}}
td:first-child,th:first-child{{text-align:left}}.pos{{color:#0b6e4f}}.neg{{color:#a12a2a}}.btn{{background:#0b6e4f;color:#fff;border:0;border-radius:6px;padding:8px 14px;cursor:pointer;text-decoration:none}}
.note{{color:#5b6b78;font-size:13px}}form{{display:inline}}</style>
<h1>Private research <small class=note>personal use only — not shared or published</small></h1>{body}""")


def table(df: pd.DataFrame, pct=(), money=()) -> str:
    if df.empty:
        return "<p class=note>Nothing yet.</p>"
    head = "".join(f"<th>{html.escape(str(c))}</th>" for c in df.columns)
    rows = []
    for _, r in df.iterrows():
        cells = []
        for c in df.columns:
            v = r[c]
            if isinstance(v, float) and pd.notna(v):
                cls = " class=pos" if c in pct and v > 0 else " class=neg" if c in pct and v < 0 else ""
                txt = f"{v:,.2f}%" if c in pct else f"{v:,.0f}" if c in money else f"{v:,.2f}"
                cells.append(f"<td{cls}>{txt}</td>")
            else:
                cells.append(f"<td>{html.escape('' if v is None or (isinstance(v, float) and pd.isna(v)) else str(v))}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"


@app.get("/", response_class=HTMLResponse)
def home(_=Depends(owner)):
    init_db()
    st = auth.status()
    login = (f"<p>Kite: logged in as <b>{html.escape(st['user_id'])}</b>, valid until {st['expires_at']}. "
             f"<form method=post action=/sync><input type=hidden name=csrf value={CSRF}><button class=btn>Sync now</button></form> "
             f"<form method=post action=/kite/logout><input type=hidden name=csrf value={CSRF}><button>Log out</button></form></p>"
             if st["logged_in"] else "<p>Kite: <b>not logged in today</b>. <a class=btn href=/kite/login>Log in to Zerodha</a></p>")
    hold = sync.holdings_frame()
    _, taken = sync.latest_snapshot("holdings")
    summary = ""
    if not hold.empty:
        inv, val = hold["invested"].sum(), hold["value"].sum()
        summary = (f"<p>Invested ₹{inv:,.0f} · Value ₹{val:,.0f} · P&L ₹{val - inv:,.0f} ({(val / inv - 1) * 100:.2f}%) "
                   f"<span class=note>snapshot {taken:%d %b %H:%M} UTC</span></p>")
        hold = _with_scores(hold)
    with Session() as s:
        ticks = pd.DataFrame([{"symbol": t.tradingsymbol, "ltp": t.last_price, "chg %": t.change_pct,
                               "volume": t.volume, "at": t.at.strftime("%H:%M:%S")} for t in s.query(LatestTick)])
    return page(login + "<h2>Holdings</h2>" + summary +
                table(hold, pct=("pnl_pct", "day_change_percentage", "weight_pct"), money=("invested", "value", "pnl")) +
                "<h2>Live watchlist</h2><p class=note>Filled by <code>python -m research_private.kite stream</code>.</p>" +
                table(ticks, pct=("chg %",)) +
                "<p><a href=/predictions>Model ranking (walk-forward validated) →</a></p>")


def _with_scores(hold: pd.DataFrame) -> pd.DataFrame:
    """Attach Graham/Piotroski/Buffett composite where Screener exports exist in inbox/."""
    from ..data import fundamentals
    from ..scoring.scores import scorecard
    comp = {}
    for sym, px in zip(hold["tradingsymbol"], hold["last_price"]):
        df = fundamentals.load(sym)
        if df is not None:
            try:
                comp[sym] = scorecard(df, price=px)["composite_value_score"]
            except Exception:
                pass
    hold = hold.copy()
    hold["value score"] = hold["tradingsymbol"].map(comp)
    return hold


@app.get("/kite/login")
def kite_login(_=Depends(owner)):
    import time
    from urllib.parse import quote
    state = secrets.token_urlsafe(24)
    _LOGIN_STATES[state] = time.time()
    # Kite echoes redirect_params back on the callback; we require our one-time state.
    return RedirectResponse(auth.login_url() + "&redirect_params=" + quote(f"state={state}"))


def _consume_state(state: str) -> bool:
    import time
    for k, at in list(_LOGIN_STATES.items()):
        if time.time() - at > STATE_TTL_S:
            _LOGIN_STATES.pop(k, None)
    return bool(state) and _LOGIN_STATES.pop(state, None) is not None


@app.get("/kite/callback", response_class=HTMLResponse)
def kite_callback(request_token: str = "", status: str = "", state: str = "", _=Depends(owner)):
    if not _consume_state(state):
        return page("<p>Login link expired or wasn't started here. <a href=/kite/login>Start again</a></p>")
    if status != "success" or not request_token:
        return page("<p>Login was cancelled or failed. <a href=/>Back</a></p>")
    info = auth.complete_login(request_token)
    return page(f"<p>Logged in as <b>{html.escape(info['user_id'] or '')}</b>. <a href=/>Continue</a></p>")


@app.post("/kite/logout")
def kite_logout(csrf: str = Form(""), _=Depends(owner)):
    if csrf != CSRF:
        raise HTTPException(400)
    auth.logout()
    return RedirectResponse("/", status_code=303)


@app.post("/sync")
def do_sync(csrf: str = Form(""), _=Depends(owner)):
    if csrf != CSRF:
        raise HTTPException(400)
    from .__main__ import daily
    try:
        daily()
    except NotLoggedIn:
        pass
    return RedirectResponse("/", status_code=303)


@app.get("/predictions", response_class=HTMLResponse)
def predictions(_=Depends(owner)):
    from ..agent import cmd_predict, universe
    from ..agent import load_prices
    try:
        prices, bench = load_prices(universe(), sync=False)
        preds, val = cmd_predict(prices, bench)
    except Exception as e:
        return page(f"<p>Can't run the model yet: {html.escape(str(e))}</p><p><a href=/>Back</a></p>")
    return page("<h2>Validation (out-of-sample)</h2>" + table(val["folds"].round(3)) +
                "<h2>P(beat NIFTY 50 over next 20 trading days)</h2>"
                "<p class=note>Research output for personal use. Probabilities, not advice; check validation first.</p>" +
                table(preds.head(40).drop(columns=["date"]).round(3)) + "<p><a href=/>Back</a></p>")


_ = get_client  # imported for tests
