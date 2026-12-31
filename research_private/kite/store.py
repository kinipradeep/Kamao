"""Private database: Kite session, instruments, candles, portfolio snapshots, latest ticks.
Separate engine + metadata from the public site's database on purpose."""
from __future__ import annotations
import datetime as dt
from sqlalchemy import (JSON, BigInteger, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text,
                        UniqueConstraint, create_engine)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from . import settings

_sqlite = settings.PRIVATE_DATABASE_URL.startswith("sqlite")
engine = create_engine(settings.PRIVATE_DATABASE_URL, pool_pre_ping=True, future=True,
                       connect_args={"timeout": 30} if _sqlite else {})
if _sqlite:
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(conn, _record):
        """The web app and the scheduler share this file. WAL lets readers and one writer work at the same time
        (no more "database is locked" while a long job reads), and a writer waits up to 30 s for another."""
        cur = conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=30000")
        finally:
            cur.close()
Session = sessionmaker(engine, expire_on_commit=False)
now = lambda: dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class PrivateUser(Base):
    """People allowed into the private app: the admin and close-family sub-admins. TOTP is mandatory."""
    __tablename__ = "private_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(16))                       # admin | subadmin | breakglass
    relation: Mapped[str | None] = mapped_column(String(32))            # self, spouse, dependent_child, dependent_parent
    password_hash: Mapped[str] = mapped_column(String(128))
    totp_secret_enc: Mapped[str | None] = mapped_column(Text)
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mfa_last_step: Mapped[int | None] = mapped_column(Integer)
    session_epoch: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)   # temporary / generated password
    recovery_hashes: Mapped[list | None] = mapped_column(JSON, default=list)      # one-time MFA recovery codes
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))  # break-glass window


class AdminAudit(Base):
    """Who changed what in the private app: people, Zerodha links, limits, recovery, break-glass.
    actor_id is None for actions taken by root on the server (CLI)."""
    __tablename__ = "admin_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    actor_id: Mapped[int | None] = mapped_column(Integer)
    actor: Mapped[str] = mapped_column(String(64))          # username, or "root (server CLI)"
    action: Mapped[str] = mapped_column(String(48))
    target_user_id: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[str | None] = mapped_column(Text)


class KiteAccount(Base):
    """One Zerodha account per person, each with its own Kite Connect app (API key) under the admin's
    developer profile. All share the VM's static IP, which Zerodha only permits for immediate family."""
    __tablename__ = "kite_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("private_users.id"), unique=True)
    label: Mapped[str] = mapped_column(String(64))
    api_key: Mapped[str] = mapped_column(String(64))
    api_secret_enc: Mapped[str] = mapped_column(Text)
    kite_user_id: Mapped[str | None] = mapped_column(String(32))          # filled on first login
    trading_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    family_declared_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # risk limits
    max_order_value: Mapped[float] = mapped_column(Float, default=100000.0)
    max_orders_per_day: Mapped[int] = mapped_column(Integer, default=20)
    max_position_pct: Mapped[float] = mapped_column(Float, default=10.0)   # of account value
    risk_per_trade_pct: Mapped[float] = mapped_column(Float, default=1.0)  # for position sizing
    allow_intraday: Mapped[bool] = mapped_column(Boolean, default=False)
    # intraday short selling (MIS only; sells shares you don't own and buys them back the same day)
    allow_short: Mapped[bool] = mapped_column(Boolean, default=False)
    max_short_value: Mapped[float] = mapped_column(Float, default=25000.0)  # per short order


class DhanAccount(Base):
    """The owner's Dhan account (trading only; prices come from Zerodha). Same limits as a Kite account.
    Dhan also whitelists the VM's static IP; family accounts on one IP need Dhan's approval."""
    __tablename__ = "dhan_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("private_users.id"), unique=True)
    label: Mapped[str] = mapped_column(String(64))
    client_id: Mapped[str] = mapped_column(String(32))
    api_key: Mapped[str] = mapped_column(String(128))
    api_secret_enc: Mapped[str] = mapped_column(Text)
    trading_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    family_declared_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    max_order_value: Mapped[float] = mapped_column(Float, default=100000.0)
    max_orders_per_day: Mapped[int] = mapped_column(Integer, default=20)
    max_position_pct: Mapped[float] = mapped_column(Float, default=10.0)
    risk_per_trade_pct: Mapped[float] = mapped_column(Float, default=1.0)
    allow_intraday: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_short: Mapped[bool] = mapped_column(Boolean, default=False)
    max_short_value: Mapped[float] = mapped_column(Float, default=25000.0)


class DhanSession(Base):
    __tablename__ = "dhan_session"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    token_encrypted: Mapped[str] = mapped_column(Text)
    login_time: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class OrderAudit(Base):
    """Every order attempt, allowed or refused, with who did it and what Kite answered."""
    __tablename__ = "order_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    user_id: Mapped[int] = mapped_column(Integer)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(16))          # preview, place, gtt, refused, error
    request: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON)
    source: Mapped[str | None] = mapped_column(String(64))   # manual | prediction:<id>
    broker: Mapped[str] = mapped_column(String(8), default="zerodha", server_default="zerodha")


class PendingStop(Base):
    """A manual order whose stop-loss waits for the entry to fill (a stop sent before the fill could sell
    shares you don't hold, or open a short). Checked right after confirm and then every minute."""
    __tablename__ = "pending_stops"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    broker: Mapped[str] = mapped_column(String(8), default="zerodha")
    order_id: Mapped[str] = mapped_column(String(32))
    ticket: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(10), default="waiting")   # waiting | placed | dropped
    trail: Mapped[bool] = mapped_column(Boolean, default=False)          # trail this stop once placed (manual option)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class TrailWatch(Base):
    """A manual trade whose stop trails (ticked on the order ticket). Watched every minute until the stop fires,
    the position is closed, or (intraday) the day ends."""
    __tablename__ = "trail_watch"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    broker: Mapped[str] = mapped_column(String(8), default="zerodha")
    symbol: Mapped[str] = mapped_column(String(32))
    product: Mapped[str] = mapped_column(String(4))
    side: Mapped[str] = mapped_column(String(4))                         # the entry side: BUY (long) | SELL (short)
    qty: Mapped[int] = mapped_column(Integer)
    entry: Mapped[float] = mapped_column(Float)
    init_stop: Mapped[float] = mapped_column(Float)
    stop: Mapped[float] = mapped_column(Float)
    target: Mapped[float | None] = mapped_column(Float)
    best: Mapped[float] = mapped_column(Float)
    stop_ref: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(10), default="active")    # active | done
    note: Mapped[str | None] = mapped_column(Text)
    opened_on: Mapped[dt.date] = mapped_column(Date)


class OrderUpdate(Base):
    """Order status pushed by Zerodha to /kite/postback (checksum-verified), for the person's own account."""
    __tablename__ = "order_updates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, index=True)    # None = admin's default app
    kite_user_id: Mapped[str] = mapped_column(String(32))
    order_id: Mapped[str] = mapped_column(String(64), index=True)
    order_timestamp: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    tradingsymbol: Mapped[str | None] = mapped_column(String(64))
    transaction_type: Mapped[str | None] = mapped_column(String(8))
    quantity: Mapped[int | None] = mapped_column(Integer)
    filled_quantity: Mapped[int | None] = mapped_column(Integer)
    average_price: Mapped[float | None] = mapped_column(Float)
    status_message: Mapped[str | None] = mapped_column(String(255))
    payload: Mapped[dict] = mapped_column(JSON)


class SentimentScore(Base):
    __tablename__ = "sentiment_scores"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_kind: Mapped[str] = mapped_column(String(8))         # news | filing
    item_id: Mapped[int] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    sentiment: Mapped[float] = mapped_column(Float)           # -1 .. +1
    relevance: Mapped[float] = mapped_column(Float)           # 0 .. 1
    event: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(64))
    published_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    scored_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("item_kind", "item_id", "symbol", "provider"),)


class PredictionLog(Base):
    """Every forecast, frozen when made, scored when its horizon matures: the live scoreboard."""
    __tablename__ = "prediction_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    made_on: Mapped[dt.date] = mapped_column(Date, index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    horizon: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(64))           # quant | llm:anthropic | ... | blend
    p_up: Mapped[float] = mapped_column(Float)
    q10: Mapped[float | None] = mapped_column(Float)
    q50: Mapped[float | None] = mapped_column(Float)
    q90: Mapped[float | None] = mapped_column(Float)
    entry_close: Mapped[float] = mapped_column(Float)
    rationale: Mapped[str | None] = mapped_column(Text)
    realized: Mapped[float | None] = mapped_column(Float)
    matured_on: Mapped[dt.date | None] = mapped_column(Date)
    __table_args__ = (UniqueConstraint("made_on", "symbol", "horizon", "source"),)


class BrowserCapture(Base):
    """Data captured by the daily Claude-in-Chrome session from your own logged-in sites."""
    __tablename__ = "browser_captures"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    captured_on: Mapped[dt.date] = mapped_column(Date, index=True)
    source: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str | None] = mapped_column(String(32), index=True)
    data: Mapped[dict] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("captured_on", "source", "symbol"),)


class CompanySite(Base):
    """A company's own website, found from its filings (or typed in by the owner), and how reading it went."""
    __tablename__ = "company_sites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True)
    website: Mapped[str | None] = mapped_column(String(300))
    cin: Mapped[str | None] = mapped_column(String(21))
    status: Mapped[str | None] = mapped_column(String(24))
    note: Mapped[str | None] = mapped_column(String(300))
    checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class IrDocument(Base):
    """One PDF from a company's site and the figures that passed the checks (Rs crore). Private research only."""
    __tablename__ = "ir_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    url: Mapped[str] = mapped_column(String(1000), unique=True)
    period_end: Mapped[dt.date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12))
    figures: Mapped[dict] = mapped_column(JSON, default=dict)
    note: Mapped[str | None] = mapped_column(String(600))
    model: Mapped[str | None] = mapped_column(String(80))
    tries: Mapped[int] = mapped_column(Integer, default=0)
    read_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class SheetFigure(Base):
    """Figures from an uploaded fundamentals workbook that passed the checks (Rs crore). Private research only."""
    __tablename__ = "sheet_figures"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(12))                  # accounts | holding
    period_end: Mapped[dt.date] = mapped_column(Date)
    data: Mapped[dict] = mapped_column(JSON)
    source_url: Mapped[str] = mapped_column(String(1000))
    added_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("symbol", "kind"),)


class TradeIdea(Base):
    """A bot proposal. The admin decides whether and how much to trade; skipped ideas are still
    scored (counterfactually) so the bot learns from everything it proposed."""
    __tablename__ = "trade_ideas"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    made_on: Mapped[dt.date] = mapped_column(Date, index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    p_up: Mapped[float] = mapped_column(Float)                  # calibrated P(up) over the horizon
    exp_pct: Mapped[float] = mapped_column(Float)
    entry: Mapped[float] = mapped_column(Float)
    stop: Mapped[float] = mapped_column(Float)
    target: Mapped[float] = mapped_column(Float)
    horizon: Mapped[int] = mapped_column(Integer, default=20)
    qty_suggested: Mapped[int] = mapped_column(Integer, default=0)
    arms: Mapped[list] = mapped_column(JSON, default=list)       # strategy variants this idea qualifies for
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(12), default="proposed")   # proposed|taken|skipped|closed
    taken_qty: Mapped[int | None] = mapped_column(Integer)
    taken_by: Mapped[int | None] = mapped_column(Integer)
    gtt_id: Mapped[str | None] = mapped_column(String(32))
    outcome: Mapped[str | None] = mapped_column(String(12))     # target|stop|time
    ret: Mapped[float | None] = mapped_column(Float)
    r_multiple: Mapped[float | None] = mapped_column(Float)
    closed_on: Mapped[dt.date | None] = mapped_column(Date)
    made_at: Mapped[str | None] = mapped_column(String(5))      # "HH:MM" IST for intraday picks (scored after it)
    __table_args__ = (UniqueConstraint("made_on", "symbol"),)


class Recommendation(Base):
    """One row per stock on the daily short-term / long-term lists (scanner + AI review)."""
    __tablename__ = "recommendations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_on: Mapped[dt.date] = mapped_column(Date, index=True)
    horizon: Mapped[str] = mapped_column(String(8))                  # short | long
    rank: Mapped[int] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    score: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    entry: Mapped[float] = mapped_column(Float)
    stop: Mapped[float] = mapped_column(Float)
    target: Mapped[float] = mapped_column(Float)
    rr: Mapped[float] = mapped_column(Float)
    hold_days: Mapped[int] = mapped_column(Integer)
    qty: Mapped[int] = mapped_column(Integer, default=0)
    p_up: Mapped[float | None] = mapped_column(Float)                 # quant forecast for the horizon
    exp_pct: Mapped[float | None] = mapped_column(Float)
    setups: Mapped[list] = mapped_column(JSON, default=list)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    flags: Mapped[list] = mapped_column(JSON, default=list)           # risks: results soon, governance, ...
    facts: Mapped[dict] = mapped_column(JSON, default=dict)           # indicators shown on the page
    llm: Mapped[dict] = mapped_column(JSON, default=dict)             # provider id -> verdict
    idea_id: Mapped[int | None] = mapped_column(Integer)              # TradeIdea scored for learning
    __table_args__ = (UniqueConstraint("run_on", "horizon", "symbol"),)


class IndexState(Base):
    """Kamao's own index (kindex.py): settings, the paper book and the latest backtest (one row)."""
    __tablename__ = "index_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    capital: Mapped[float] = mapped_column(Float, default=200000.0)          # rupees the Dhan basket is sized to
    size: Mapped[int] = mapped_column(Integer, default=30)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)               # weights, caps, bucket mix, cut-offs
    paper: Mapped[dict] = mapped_column(JSON, default=dict)                  # {"units": {sym: n}, "cash": x, "start": d}
    backtest: Mapped[dict | None] = mapped_column(JSON)
    scores: Mapped[dict | None] = mapped_column(JSON)                        # today's scores: members + waiting list
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class IndexRebalance(Base):
    """One proposal: the full constituent list with weights and reasons. Paper adopts it at the next close;
    real money only when the owner previews and confirms the Dhan basket."""
    __tablename__ = "index_rebalance"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    made_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    asof: Mapped[dt.date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(12))                             # monthly / weekly / manual
    members: Mapped[list] = mapped_column(JSON)                               # [{symbol, weight, score, ...}]
    changes: Mapped[dict] = mapped_column(JSON, default=dict)                 # {"added": [...], "removed": [...]}
    sectors: Mapped[list] = mapped_column(JSON, default=list)                 # sector rotation table that day
    invested: Mapped[float] = mapped_column(Float, default=1.0)               # < 1 when the market filter is on
    paper_on: Mapped[dt.date | None] = mapped_column(Date)
    basket_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class IndexNav(Base):
    __tablename__ = "index_nav"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[dt.date] = mapped_column(Date, unique=True)
    nav: Mapped[float] = mapped_column(Float)                                 # paper index, starts at 100
    bench: Mapped[float | None] = mapped_column(Float)                        # NIFTY 50 rebased to 100
    benches: Mapped[dict | None] = mapped_column(JSON)                        # NIFTY 500, SENSEX, BSE 500 rebased


class IndexHolding(Base):
    """What the index owns in the owner's Dhan account (its own book: other Dhan holdings are never sold)."""
    __tablename__ = "index_holding"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True)
    qty: Mapped[int] = mapped_column(Integer, default=0)
    avg_price: Mapped[float] = mapped_column(Float, default=0.0)


class IndexExec(Base):
    """One stock's buy or sell for a confirmed basket, worked in blocks through the day: each block is a limit
    order placed at its time, never above `cap` (buys) or below `floor` (sells); an unfilled block is cancelled
    and its shares roll into the next. What's left at the end of the day is cancelled, not chased."""
    __tablename__ = "index_exec"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rebalance_id: Mapped[int | None] = mapped_column(Integer, index=True)
    account_id: Mapped[int] = mapped_column(Integer)
    owner_id: Mapped[int] = mapped_column(Integer)
    day: Mapped[dt.date] = mapped_column(Date, index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[int] = mapped_column(Integer)
    done: Mapped[int] = mapped_column(Integer, default=0)
    ref_price: Mapped[float] = mapped_column(Float)
    cap: Mapped[float | None] = mapped_column(Float)          # highest buy price allowed
    floor: Mapped[float | None] = mapped_column(Float)        # lowest sell price allowed (None: must exit)
    blocks: Mapped[list] = mapped_column(JSON)                # [{at, qty, offset, order_id, status, filled, limit}]
    status: Mapped[str] = mapped_column(String(12), default="planned")   # planned / working / done / partial / stopped
    note: Mapped[str | None] = mapped_column(String(300))


class MarketSeries(Base):
    """Daily closes of market-context series Kite has as futures (MCX commodities, USDINR), stitched continuously.
    NSE indices (NIFTY 50, NIFTY BANK, sectors, INDIA VIX) are ordinary daily candles in kite_candles."""
    __tablename__ = "market_series"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(24), index=True)
    day: Mapped[dt.date] = mapped_column(Date, index=True)
    close: Mapped[float] = mapped_column(Float)
    __table_args__ = (UniqueConstraint("name", "day"),)


class LabResult(Base):
    """One backtest of one strategy (after Zerodha charges and slippage). The newest per strategy decides
    whether the Autopilot may use real money on it."""
    __tablename__ = "lab_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    strategy: Mapped[str] = mapped_column(String(48), index=True)
    style: Mapped[str] = mapped_column(String(16))                    # swing | momentum | intraday | btst
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)          # in-sample and out-of-sample stats
    note: Mapped[str | None] = mapped_column(Text)


class StrategyTrial(Base):
    """Every distinct strategy ever backtested. Never purged: the more were tried, the higher the bar (luck.py)."""
    __tablename__ = "strategy_trials"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    first_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class Screen(Base):
    """A screener built in the app (Chartink-style conditions on daily indicators)."""
    __tablename__ = "screens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)
    conditions: Mapped[list] = mapped_column(JSON, default=list)       # [{"left","op","right","mult"}]
    active: Mapped[bool] = mapped_column(Boolean, default=True)         # feeds the daily scans
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_symbols: Mapped[list] = mapped_column(JSON, default=list)


class DecisionLog(Base):
    """Every Autopilot decision (taken or skipped) with its estimated P(win), expected value and evidence."""
    __tablename__ = "decision_log"
    __table_args__ = (UniqueConstraint("day", "style", "symbol"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[dt.date] = mapped_column(Date, index=True)
    style: Mapped[str] = mapped_column(String(16))
    symbol: Mapped[str] = mapped_column(String(32))
    reco_id: Mapped[int | None] = mapped_column(Integer)
    idea_id: Mapped[int | None] = mapped_column(Integer, index=True)
    p: Mapped[float] = mapped_column(Float, default=0.0)
    ev: Mapped[float] = mapped_column(Float, default=0.0)
    cost_r: Mapped[float] = mapped_column(Float, default=0.0)
    breakeven: Mapped[float] = mapped_column(Float, default=0.0)
    model: Mapped[str] = mapped_column(String(8), default="prior")
    taken: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(String(200))
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)


class AutoState(Base):
    """The Autopilot's settings and running state (one row). Hard limits live here and in code; the
    learning loop never changes them."""
    __tablename__ = "auto_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    broker: Mapped[str] = mapped_column(String(8), default="zerodha", server_default="zerodha")   # one pot per broker
    account_id: Mapped[int | None] = mapped_column(Integer)             # the admin's own Zerodha account
    paper_on: Mapped[bool] = mapped_column(Boolean, default=True)
    live_on: Mapped[bool] = mapped_column(Boolean, default=False)
    pot: Mapped[float] = mapped_column(Float, default=50000.0)
    live_fraction: Mapped[float] = mapped_column(Float, default=0.10)  # share of the pot real orders may use
    risk_per_trade_pct: Mapped[float] = mapped_column(Float, default=0.5)
    max_positions: Mapped[int] = mapped_column(Integer, default=5)
    max_per_stock_pct: Mapped[float] = mapped_column(Float, default=20.0)
    daily_loss_pct: Mapped[float] = mapped_column(Float, default=3.0)
    max_drawdown_pct: Mapped[float] = mapped_column(Float, default=10.0)
    styles: Mapped[list] = mapped_column(JSON, default=lambda: ["swing", "momentum", "intraday", "btst"])
    halted_until: Mapped[dt.date | None] = mapped_column(Date)           # daily stop: no new trades until then
    halted_reason: Mapped[str | None] = mapped_column(Text)
    live_killed: Mapped[bool] = mapped_column(Boolean, default=False)   # drawdown stop: needs you to re-enable
    peak_equity: Mapped[dict] = mapped_column(JSON, default=dict)        # {"paper": n, "live": n}
    # intraday shorts: their own limits on top of the pot's (the learning loop can't change these either)
    shorts_paper: Mapped[bool] = mapped_column(Boolean, default=True)    # paper shorts (learning)
    shorts_live: Mapped[bool] = mapped_column(Boolean, default=False)    # real shorts: separate explicit opt-in
    short_risk_pct: Mapped[float] = mapped_column(Float, default=0.25)   # risk per short, % of the pot
    max_shorts: Mapped[int] = mapped_column(Integer, default=1)           # open shorts at once
    short_exposure_pct: Mapped[float] = mapped_column(Float, default=20.0)  # all open shorts, % of the pot
    short_daily_loss_pct: Mapped[float] = mapped_column(Float, default=1.0)  # shorts stop for the day at this loss
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class AutoPosition(Base):
    """A paper or real Autopilot trade, from entry to exit, with charges."""
    __tablename__ = "auto_positions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(8), index=True)            # paper | live (Zerodha) | dhan (live, Dhan)
    style: Mapped[str] = mapped_column(String(16))
    strategy: Mapped[str] = mapped_column(String(48))
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    product: Mapped[str] = mapped_column(String(4))                     # CNC | MIS
    side: Mapped[str] = mapped_column(String(4), default="BUY", server_default="BUY")   # BUY (long) | SELL (short, MIS)
    init_stop: Mapped[float | None] = mapped_column(Float)               # the stop at entry (1R); stop may trail from it
    best: Mapped[float | None] = mapped_column(Float)                    # best price since entry (trailing)
    trail: Mapped[bool] = mapped_column(Boolean, default=False)          # this position's stop trails
    qty: Mapped[int] = mapped_column(Integer)
    entry: Mapped[float] = mapped_column(Float)
    stop: Mapped[float] = mapped_column(Float)
    target: Mapped[float | None] = mapped_column(Float)
    opened_on: Mapped[dt.date] = mapped_column(Date, index=True)
    opened_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    exit_by: Mapped[dt.date] = mapped_column(Date)                      # time exit (same day for intraday)
    status: Mapped[str] = mapped_column(String(10), default="open")    # pending | open | closed | cancelled
    exit_price: Mapped[float | None] = mapped_column(Float)
    exit_reason: Mapped[str | None] = mapped_column(String(16))        # target | stop | time | rebalance | manual
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    gross_pnl: Mapped[float | None] = mapped_column(Float)
    charges: Mapped[float | None] = mapped_column(Float)
    pnl: Mapped[float | None] = mapped_column(Float)
    order_id: Mapped[str | None] = mapped_column(String(32))
    stop_ref: Mapped[str | None] = mapped_column(String(32))            # GTT id or SL order id (live)
    reco_id: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)


class ArmState(Base):
    """Learned weight per strategy variant (multiplicative weights on realised R-multiples)."""
    __tablename__ = "arm_state"
    arm: Mapped[str] = mapped_column(String(64), primary_key=True)
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    n: Mapped[int] = mapped_column(Integer, default=0)
    total_r: Mapped[float] = mapped_column(Float, default=0.0)
    wins: Mapped[int] = mapped_column(Integer, default=0)


class Lesson(Base):
    """Post-mortem written after an idea closes: fed back into future AI prompts."""
    __tablename__ = "lessons"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idea_id: Mapped[int] = mapped_column(Integer, unique=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    kind: Mapped[str] = mapped_column(String(8))                 # loss | win
    text: Mapped[str] = mapped_column(Text)
    tag: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(64))


class KiteSession(Base):
    __tablename__ = "kite_session"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(Integer, index=True)   # None = default app from .env
    user_id: Mapped[str] = mapped_column(String(32))
    token_encrypted: Mapped[str] = mapped_column(Text)
    login_time: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class Instrument(Base):
    __tablename__ = "kite_instruments"
    instrument_token: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    exchange: Mapped[str] = mapped_column(String(8), index=True)
    tradingsymbol: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    segment: Mapped[str] = mapped_column(String(16))
    instrument_type: Mapped[str] = mapped_column(String(8))
    lot_size: Mapped[int | None] = mapped_column(Integer)
    tick_size: Mapped[float | None] = mapped_column(Float)
    expiry: Mapped[dt.date | None] = mapped_column(Date)
    updated_on: Mapped[dt.date] = mapped_column(Date)


class Candle(Base):
    __tablename__ = "kite_candles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instrument_token: Mapped[int] = mapped_column(BigInteger, index=True)
    interval: Mapped[str] = mapped_column(String(12))
    ts: Mapped[dt.datetime] = mapped_column(DateTime, index=True)    # exchange time (IST, naive)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)
    oi: Mapped[float | None] = mapped_column(Float)
    __table_args__ = (UniqueConstraint("instrument_token", "interval", "ts"),)


class Snapshot(Base):
    """Daily copy of holdings / positions / margins as returned by Kite (personal records)."""
    __tablename__ = "kite_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int | None] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)        # holdings, positions, margins
    taken_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    data: Mapped[list | dict] = mapped_column(JSON)


class LatestTick(Base):
    __tablename__ = "kite_latest_ticks"
    instrument_token: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tradingsymbol: Mapped[str | None] = mapped_column(String(64))
    last_price: Mapped[float] = mapped_column(Float)
    change_pct: Mapped[float | None] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


_NEW_USER_COLUMNS = {   # added after the first release; created in place on existing databases
    "must_change_password": "BOOLEAN DEFAULT FALSE", "recovery_hashes": "JSON",
    "expires_at": "TIMESTAMP WITH TIME ZONE",
}


_NEW_COLUMNS = {   # table -> {column: DDL}, added in place on databases created before the column existed
    "order_audit": {"broker": "VARCHAR(8) DEFAULT 'zerodha'"},
    "auto_state": {"broker": "VARCHAR(8) DEFAULT 'zerodha'", "shorts_paper": "BOOLEAN DEFAULT TRUE",
                   "shorts_live": "BOOLEAN DEFAULT FALSE", "short_risk_pct": "FLOAT DEFAULT 0.25",
                   "max_shorts": "INTEGER DEFAULT 1", "short_exposure_pct": "FLOAT DEFAULT 20.0",
                   "short_daily_loss_pct": "FLOAT DEFAULT 1.0"},
    "auto_positions": {"side": "VARCHAR(4) DEFAULT 'BUY'", "init_stop": "FLOAT", "best": "FLOAT",
                       "trail": "BOOLEAN DEFAULT FALSE"},
    "pending_stops": {"trail": "BOOLEAN DEFAULT FALSE"},
    "trade_ideas": {"made_at": "VARCHAR(5)"},
    "kite_accounts": {"allow_short": "BOOLEAN DEFAULT FALSE", "max_short_value": "FLOAT DEFAULT 25000.0"},
    "dhan_accounts": {"allow_short": "BOOLEAN DEFAULT FALSE", "max_short_value": "FLOAT DEFAULT 25000.0"},
}


def init_db():
    from sqlalchemy import inspect, text
    Base.metadata.create_all(engine)
    insp = inspect(engine)
    have = {c["name"] for c in insp.get_columns("private_users")}
    with engine.begin() as conn:
        for col, ddl in _NEW_USER_COLUMNS.items():
            if col not in have:
                conn.execute(text(f"ALTER TABLE private_users ADD COLUMN {col} {ddl}"))
        for table, cols in _NEW_COLUMNS.items():
            existing = {c["name"] for c in insp.get_columns(table)}
            for col, ddl in cols.items():
                if col not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
