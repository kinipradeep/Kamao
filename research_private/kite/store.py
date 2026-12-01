"""Private database: Kite session, instruments, candles, portfolio snapshots, latest ticks.
Separate engine + metadata from the public site's database on purpose."""
from __future__ import annotations
import datetime as dt
from sqlalchemy import (JSON, BigInteger, Date, DateTime, Float, Integer, String, Text, UniqueConstraint,
                        create_engine)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from . import settings

engine = create_engine(settings.PRIVATE_DATABASE_URL, pool_pre_ping=True, future=True)
Session = sessionmaker(engine, expire_on_commit=False)
now = lambda: dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class KiteSession(Base):
    __tablename__ = "kite_session"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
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


def init_db():
    Base.metadata.create_all(engine)
