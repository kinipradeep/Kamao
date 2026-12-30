"""Database models. SQLite for local dev/tests, PostgreSQL on the VM (set DATABASE_URL).
ISIN is the master key for companies; every fact keeps source_url + fetched_at."""
from __future__ import annotations
import datetime as dt
from sqlalchemy import (JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text,
                        UniqueConstraint, create_engine, func, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from . import settings

engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True, future=True)
Session = sessionmaker(engine, expire_on_commit=False)
now = lambda: dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class Sourced:
    source_url: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class Company(Base, Sourced):
    __tablename__ = "companies"
    isin: Mapped[str] = mapped_column(String(12), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    nse_symbol: Mapped[str | None] = mapped_column(String(32), index=True, unique=True)
    bse_code: Mapped[str | None] = mapped_column(String(16), index=True)
    series: Mapped[str | None] = mapped_column(String(8))
    industry: Mapped[str | None] = mapped_column(String(128))
    listing_date: Mapped[dt.date | None] = mapped_column(Date)
    face_value: Mapped[float | None] = mapped_column(Float)
    website: Mapped[str | None] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Person(Base):
    __tablename__ = "people"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    din: Mapped[str | None] = mapped_column(String(16), unique=True)


class BoardRole(Base, Sourced):
    __tablename__ = "board_roles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    isin: Mapped[str] = mapped_column(ForeignKey("companies.isin"), index=True)
    role: Mapped[str] = mapped_column(String(64))       # MD, CEO, CFO, CS, Chair, ID, NID, Auditor
    start_date: Mapped[dt.date | None] = mapped_column(Date)
    end_date: Mapped[dt.date | None] = mapped_column(Date)
    person: Mapped[Person] = relationship()


class Filing(Base, Sourced):
    __tablename__ = "filings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    isin: Mapped[str | None] = mapped_column(ForeignKey("companies.isin"), index=True)
    symbol: Mapped[str | None] = mapped_column(String(32), index=True)
    exchange: Mapped[str] = mapped_column(String(8))
    exchange_ref: Mapped[str] = mapped_column(String(128))          # exchange's own id / hash
    category: Mapped[str] = mapped_column(String(48), index=True)  # our classification
    subject: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    filed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    pdf_url: Mapped[str | None] = mapped_column(Text)
    local_path: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("exchange", "exchange_ref"),)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    isin: Mapped[str | None] = mapped_column(ForeignKey("companies.isin"), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)  # board_meeting, results, investor_meet, concall, agm, record_date
    event_date: Mapped[dt.date | None] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(Text)
    filing_id: Mapped[int | None] = mapped_column(ForeignKey("filings.id"), unique=True)


class Financial(Base, Sourced):
    __tablename__ = "financials"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    isin: Mapped[str] = mapped_column(ForeignKey("companies.isin"), index=True)
    period_end: Mapped[dt.date] = mapped_column(Date)
    period_type: Mapped[str] = mapped_column(String(2))      # Q / FY
    consolidated: Mapped[bool] = mapped_column(Boolean, default=True)
    line_item: Mapped[str] = mapped_column(String(64))
    value: Mapped[float | None] = mapped_column(Float)      # INR crore
    __table_args__ = (UniqueConstraint("isin", "period_end", "period_type", "consolidated", "line_item"),)


class Shareholding(Base, Sourced):
    __tablename__ = "shareholding"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    isin: Mapped[str] = mapped_column(ForeignKey("companies.isin"), index=True)
    quarter_end: Mapped[dt.date] = mapped_column(Date)
    promoter: Mapped[float | None] = mapped_column(Float)
    pledged: Mapped[float | None] = mapped_column(Float)
    fii: Mapped[float | None] = mapped_column(Float)
    dii: Mapped[float | None] = mapped_column(Float)
    public: Mapped[float | None] = mapped_column(Float)
    __table_args__ = (UniqueConstraint("isin", "quarter_end"),)


class FeedDoc(Base):
    """Every file found through an exchange feed, and what became of it (ok / failed / unmatched)."""
    __tablename__ = "feed_docs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    status: Mapped[str] = mapped_column(String(12), index=True)
    tries: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class Deal(Base, Sourced):
    __tablename__ = "deals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    exchange: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(8))
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    client: Mapped[str] = mapped_column(String(255))
    side: Mapped[str] = mapped_column(String(1))
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    __table_args__ = (UniqueConstraint("date", "exchange", "kind", "symbol", "client", "side", "qty"),)


class News(Base, Sourced):
    __tablename__ = "news"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text, unique=True)
    source: Mapped[str] = mapped_column(String(64))
    published_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    symbols: Mapped[list] = mapped_column(JSON, default=list)


class Summary(Base):
    __tablename__ = "summaries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("filings.id"), unique=True)
    model: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(Text)
    flags: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str | None] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mfa_secret_enc: Mapped[str | None] = mapped_column(Text)          # Fernet-encrypted TOTP secret
    mfa_last_step: Mapped[int | None] = mapped_column(Integer)         # replay protection
    recovery_hashes: Mapped[list] = mapped_column(JSON, default=list)  # HMAC-SHA256 of one-time codes
    session_epoch: Mapped[int] = mapped_column(Integer, default=0)     # bump to revoke all sessions
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)  # installer-generated password
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)                # admin switched the account off
    last_login_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    invited_by: Mapped[int | None] = mapped_column(Integer)


class Invite(Base):
    """Invitation-only accounts: an admin creates a one-time link for one email address.
    Only the SHA-256 of the token is stored, so a database leak doesn't hand out working links."""
    __tablename__ = "invites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str | None] = mapped_column(String(120))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[int | None] = mapped_column(Integer)          # None = created on the server (CLI)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    used_by: Mapped[int | None] = mapped_column(Integer)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class AdminAudit(Base):
    """Every admin action (invites, resets, role and access changes, agent runs): who, what, when."""
    __tablename__ = "admin_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    actor: Mapped[str] = mapped_column(String(255))                  # admin email, or "server" for the CLI
    action: Mapped[str] = mapped_column(String(48))
    target: Mapped[str | None] = mapped_column(String(255))
    detail: Mapped[str | None] = mapped_column(Text)


class AuthAttempt(Base):
    """Login / MFA attempt log for throttling (shared across web workers)."""
    __tablename__ = "auth_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(255), index=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)


class Consent(Base):
    """DPDP Act consent log: what the user agreed to, which notice version, when; withdrawals kept."""
    __tablename__ = "consents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(String(64))       # account, email_alerts
    notice_version: Mapped[str] = mapped_column(String(16))
    granted: Mapped[bool] = mapped_column(Boolean)
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)


class Watch(Base):
    __tablename__ = "watchlist"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    isin: Mapped[str] = mapped_column(ForeignKey("companies.isin"))
    __table_args__ = (UniqueConstraint("user_id", "isin"),)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent: Mapped[str] = mapped_column(String(48))
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=now)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    rows: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text)


_NEW_USER_COLUMNS = {   # columns added after Phase 1; added in place on existing databases
    "mfa_enabled": "BOOLEAN DEFAULT FALSE", "mfa_secret_enc": "TEXT", "mfa_last_step": "INTEGER",
    "recovery_hashes": "JSON", "session_epoch": "INTEGER DEFAULT 0",
    "must_change_password": "BOOLEAN DEFAULT FALSE", "disabled": "BOOLEAN DEFAULT FALSE",
    "last_login_at": "TIMESTAMP WITH TIME ZONE", "invited_by": "INTEGER",
}


def init_db():
    from sqlalchemy import inspect, text
    Base.metadata.create_all(engine)
    have = {c["name"] for c in inspect(engine).get_columns("users")}
    with engine.begin() as conn:
        for col, ddl in _NEW_USER_COLUMNS.items():
            if col not in have:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {col} {ddl}"))


def isin_for_symbol(s, symbol: str | None) -> str | None:
    if not symbol:
        return None
    return s.scalar(select(Company.isin).where(Company.nse_symbol == symbol.upper()))


def counts() -> dict:
    with Session() as s:
        return {name: s.scalar(select(func.count()).select_from(m)) or 0
                for name, m in [("companies", Company), ("filings", Filing), ("events", Event),
                                ("people", Person), ("news", News), ("deals", Deal)]}
