"""Old-data clean-up: what goes, what stays, dry runs, and the guard against wiping prices after a long
Kite pause."""
import datetime as dt
import os
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from invplat import settings as pub_settings
from invplat.agents import housekeeping as pub
from invplat.db import AgentRun, AuthAttempt, Base as PubBase, Consent, Invite, News, User
from research_private import housekeeping as priv
from research_private.kite.store import (Base, Candle, Instrument, KiteSession, OrderAudit, PredictionLog, Snapshot,
                                         TradeIdea)

NOW = dt.datetime.now(dt.timezone.utc)
Session = PubSession = None                              # set by the fixture: throwaway databases


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Each test gets its own empty databases, so cleaning never touches other tests' data."""
    global Session, PubSession
    tmp = Path(tempfile.mkdtemp())
    e1 = create_engine(f"sqlite:///{tmp / 'private.db'}")
    Base.metadata.create_all(e1)
    Session = sessionmaker(e1, expire_on_commit=False)
    monkeypatch.setattr(priv, "Session", Session)
    monkeypatch.setattr(priv, "engine", e1)
    monkeypatch.setattr(priv, "init_db", lambda: None)
    e2 = create_engine(f"sqlite:///{tmp / 'public.db'}")
    PubBase.metadata.create_all(e2)
    PubSession = sessionmaker(e2, expire_on_commit=False)
    monkeypatch.setattr(pub, "Session", PubSession)
    yield
OLD = NOW - dt.timedelta(days=2000)


def test_private_cleanup_keeps_records_and_respects_dry_run():
    today = NOW.date()
    with Session() as s:
        s.add_all([
            Instrument(instrument_token=9001, exchange="NSE", tradingsymbol="HKLIVE", segment="NSE", instrument_type="EQ",
                       updated_on=today),
            Instrument(instrument_token=9002, exchange="NSE", tradingsymbol="HKGONE", segment="NSE", instrument_type="EQ",
                       updated_on=today - dt.timedelta(days=60)),
            Candle(instrument_token=9001, interval="day", ts=dt.datetime(2020, 1, 2), open=1, high=1, low=1, close=1, volume=1),
            Candle(instrument_token=9001, interval="day", ts=dt.datetime.combine(today, dt.time()), open=1, high=1, low=1,
                   close=1, volume=1),
            Candle(instrument_token=9001, interval="5minute", ts=dt.datetime.combine(today, dt.time()) - dt.timedelta(days=120),
                   open=1, high=1, low=1, close=1, volume=1),
            Candle(instrument_token=9002, interval="day", ts=dt.datetime.combine(today, dt.time()), open=1, high=1, low=1,
                   close=1, volume=1),
            KiteSession(account_id=None, user_id="HK", login_time=OLD, expires_at=OLD, token_encrypted="x"),
            OrderAudit(at=OLD, user_id=1, account_id=1, action="place", request={}, result={}),
            TradeIdea(made_on=OLD.date(), symbol="HKOLD", p_up=0.5, exp_pct=0, entry=1, stop=0.9, target=1.2, r_multiple=1.0,
                      ret=0.1, arms=[], reasons=[]),
            TradeIdea(made_on=today, symbol="HKNEW", p_up=0.5, exp_pct=0, entry=1, stop=0.9, target=1.2, arms=[], reasons=[]),
            PredictionLog(made_on=today - dt.timedelta(days=90), symbol="HKP", horizon=5, source="quant", p_up=0.5,
                          entry_close=1.0),
        ])
        for h in range(3):                                # three snapshots on one old day -> one kept
            s.add(Snapshot(account_id=1, kind="holdings", taken_at=NOW - dt.timedelta(days=60, hours=h), data=[]))
        s.commit()
    dry = priv.run(dry_run=True)
    assert dry["daily_candles"] >= 1 and dry["expired_sessions"] >= 1 and dry["delisted_instruments"] >= 1
    with Session() as s:
        assert s.query(Candle).filter_by(instrument_token=9002).count() == 1            # dry run deleted nothing
    priv.run()
    with Session() as s:
        assert s.query(Candle).filter_by(instrument_token=9001, interval="day").count() == 1   # recent kept, 2020 gone
        assert s.query(Candle).filter_by(instrument_token=9001, interval="5minute").count() == 0
        assert s.query(Candle).filter_by(instrument_token=9002).count() == 0 and not s.get(Instrument, 9002)
        assert s.get(Instrument, 9001)
        assert s.query(KiteSession).filter_by(user_id="HK").count() == 0
        assert s.query(OrderAudit).filter(OrderAudit.at <= OLD + dt.timedelta(days=1)).count() >= 1   # never purged
        assert s.query(TradeIdea).filter_by(symbol="HKOLD").count() == 0 and s.query(TradeIdea).filter_by(symbol="HKNEW").count() == 1
        assert s.query(PredictionLog).filter_by(symbol="HKP").count() == 0                       # never scorable
        assert s.query(Snapshot).filter(Snapshot.account_id == 1, Snapshot.kind == "holdings",
                                        Snapshot.taken_at < NOW - dt.timedelta(days=59)).count() == 1


def test_stale_instrument_list_never_wipes_prices():
    """If Zerodha hasn't been logged in for weeks, the instrument list is old: delisting is skipped."""
    stale = NOW.date() - dt.timedelta(days=40)
    with Session() as s:
        s.add(Instrument(instrument_token=9101, exchange="NSE", tradingsymbol="HKPAUSE", segment="NSE",
                         instrument_type="EQ", updated_on=stale))
        s.add(Candle(instrument_token=9101, interval="day", ts=dt.datetime.combine(NOW.date(), dt.time()),
                     open=1, high=1, low=1, close=1, volume=1))
        s.commit()
    out = priv.run()
    assert out["delisted_instruments"] == 0
    with Session() as s:
        assert s.get(Instrument, 9101) and s.query(Candle).filter_by(instrument_token=9101).count() == 1


def test_members_site_cleanup(monkeypatch):
    with PubSession() as s:
        s.add_all([AuthAttempt(key="login:x", at=OLD), AgentRun(agent="news", started_at=OLD, rows=1),
                   News(title="old headline", url="https://news.example/old-hk", source="t", published_at=OLD, symbols=[],
                        source_url="https://news.example", fetched_at=OLD),
                   Invite(token_hash="h" * 64, email="hk@x.in", expires_at=OLD, created_at=OLD)])
        u = User(email="hkkeep@x.in", password_hash="x")
        s.add(u)
        s.flush()
        s.add(Consent(user_id=u.id, purpose="account", notice_version="v", granted=True, at=OLD))
        s.commit()
    pdf = pub_settings.PDF_DIR / "hk-old.pdf"
    pdf.write_bytes(b"%PDF")
    os.utime(pdf, (OLD.timestamp(), OLD.timestamp()))
    assert pub.clean(dry_run=True)["news"] >= 1 and pdf.exists()
    out = pub.clean()
    assert out["throttle"] >= 1 and out["invites"] >= 1 and out["pdfs"] >= 1 and not pdf.exists()
    with PubSession() as s:
        assert s.query(News).filter_by(url="https://news.example/old-hk").count() == 0
        assert s.query(User).filter_by(email="hkkeep@x.in").count() == 1                     # accounts kept
        assert s.query(Consent).join(User, User.id == Consent.user_id).filter(User.email == "hkkeep@x.in").count() == 1
        assert s.query(AgentRun).filter_by(agent="housekeeping").count() >= 1                # shows in Admin


def test_old_model_files_and_15_minute_candles(tmp_path, monkeypatch):
    import json
    from research_private import housekeeping as hk
    from research_private.kite import settings
    monkeypatch.setattr(settings, "PRIVATE_DIR", tmp_path)
    d = tmp_path / "ml" / "swing"
    d.mkdir(parents=True)
    names = [f"model-202611{day:02d}-1730.txt" for day in range(1, 11)]
    for n in names:
        (d / n).write_text("tree")
        (d / n).with_suffix(".json").write_text("{}")
    (d / "registry.json").write_text(json.dumps({"champion": {"file": names[0]}, "challenger": {"file": names[-1]}}))
    assert hk._old_models(dry_run=True) == 4 and len(list(d.glob("*.txt"))) == 10
    assert hk._old_models(dry_run=False) == 4
    left = {p.name for p in d.glob("*.txt")}
    assert names[0] in left and set(names[-5:]) <= left and len(left) == 6          # in use + newest 5
    assert not (d / names[1]).with_suffix(".json").exists()
    now = dt.datetime.now(dt.timezone.utc)
    base = now.replace(tzinfo=None)
    with Session() as s:
        s.query(Candle).filter(Candle.instrument_token.in_((9301, 9302))).delete(synchronize_session=False)
        s.add_all([Candle(instrument_token=9301, interval="15minute", ts=base - dt.timedelta(days=d_), open=1, high=1,
                          low=1, close=1, volume=1) for d_ in (120, 250)] +
                  [Candle(instrument_token=9302, interval="3minute", ts=base - dt.timedelta(days=120), open=1, high=1,
                          low=1, close=1, volume=1)])
        s.commit()
    hk.run(now=now)
    with Session() as s:
        assert s.query(Candle).filter_by(instrument_token=9301).count() == 1     # 120 days kept: the lab uses 150
        assert s.query(Candle).filter_by(instrument_token=9302).count() == 0
        s.query(Candle).filter_by(instrument_token=9301).delete()
        s.commit()


def test_private_sqlite_uses_wal_and_waits_for_locks(tmp_path):
    from sqlalchemy import create_engine, event, text
    from research_private.kite import store
    if not store._sqlite:
        return
    eng = create_engine(f"sqlite:///{tmp_path}/p.db", connect_args={"timeout": 30})
    event.listen(eng, "connect", store._sqlite_pragmas)
    with eng.connect() as c:
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert c.execute(text("PRAGMA busy_timeout")).scalar() == 30000
