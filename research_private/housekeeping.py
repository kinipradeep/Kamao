"""Weekly clean-up of the private database (Sunday 03:40 IST, or `python -m research_private.kite purge`).

Deleted (defaults; override with RETAIN_<NAME>_DAYS in kamao.env):
  expired Zerodha / Dhan sessions (encrypted tokens now useless)   after 1 day
  latest-tick cache                                                 after 7 days
  intraday candles (minute ... 60minute)                            after 90 days (15-minute: 200, the lab uses 150)
  daily candles                                                     after 1100 days (~3 years; the models use 2)
  instruments no longer in Zerodha's list (delisted / renamed) and their candles    after 30 days
  portfolio snapshots: thinned to one per day after 30 days, deleted after 730 days
  news sentiment scores                                             after 180 days
  daily-capture rows and capture files                              after 120 days
  recommendations                                                   after 400 days
  trade ideas: scored ones after 730 days; ones that could never be scored after 400 days
  forecasts in the live scoreboard: scored ones after 730 days; never-scored ones after 60 days
  Zerodha order postbacks                                           after 730 days
  strategy-lab results                                              after 400 days
  Autopilot decision log (P(win), EV, evidence per candidate)       after 400 days
  AI lessons: only the newest 300 are kept
  learned-model weights files: the ones in use / in shadow / last demoted, plus the newest 5 per list
  the private SQLite file is compacted (VACUUM) after any clean-up, so the space goes back to the disk
Never deleted: Autopilot trades (its P&L ledger), order audit, activity log, people/accounts, Zerodha account links, learned setup weights.
"""
from __future__ import annotations
import datetime as dt
import logging
import os
import time
from sqlalchemy import and_, delete, func, or_, select, text
from .kite import settings
from .kite.store import (BrowserCapture, Candle, DecisionLog, DhanSession, LabResult, Instrument, KiteSession, LatestTick, Lesson, OrderUpdate, PredictionLog,
                         Recommendation, SentimentScore, Session, Snapshot, TradeIdea, engine, init_db)

log = logging.getLogger("housekeeping")
DEFAULTS = {"SESSIONS": 1, "TICKS": 7, "INTRADAY_CANDLES": 90, "CANDLES_15M": 200, "DAILY_CANDLES": 1100, "DELISTED": 30,
            "SNAPSHOT_THIN": 30, "SNAPSHOTS": 730, "SENTIMENT": 180, "CAPTURES": 120, "RECOMMENDATIONS": 400,
            "IDEAS_SCORED": 730, "IDEAS_UNSCORABLE": 400, "FORECASTS_SCORED": 730, "FORECASTS_UNSCORED": 60,
            "POSTBACKS": 730, "LAB": 400, "DECISIONS": 400}
KEEP_LESSONS = 300
KEEP_MODELS = 5


def days(name: str) -> int:
    v = os.environ.get(f"RETAIN_{name}_DAYS", "")
    return int(v) if v.isdigit() and int(v) > 0 else DEFAULTS[name]


def _ago(name: str, now: dt.datetime) -> dt.datetime:
    return now - dt.timedelta(days=days(name))


def run(dry_run: bool = False, now: dt.datetime | None = None) -> dict:
    """Returns {what: rows deleted (or that would be deleted with dry_run)}."""
    init_db()
    now = now or dt.datetime.now(dt.timezone.utc)
    naive = now.replace(tzinfo=None)                    # candle timestamps are naive IST
    today = now.date()
    out: dict[str, int] = {}
    with Session() as s:
        def purge(label, model, *where):
            q = select(func.count()).select_from(model).where(*where)
            n = s.scalar(q) or 0
            if n and not dry_run:
                s.execute(delete(model).where(*where))
            out[label] = n

        purge("expired_sessions", KiteSession, KiteSession.expires_at < _ago("SESSIONS", now))
        purge("expired_dhan_sessions", DhanSession, DhanSession.expires_at < _ago("SESSIONS", now))
        purge("tick_cache", LatestTick, LatestTick.at < _ago("TICKS", now))
        purge("intraday_candles", Candle, Candle.interval.not_in(("day", "15minute")),
              Candle.ts < _ago("INTRADAY_CANDLES", now).replace(tzinfo=None))
        purge("candles_15m", Candle, Candle.interval == "15minute",
              Candle.ts < _ago("CANDLES_15M", now).replace(tzinfo=None))
        purge("daily_candles", Candle, Candle.interval == "day", Candle.ts < naive - dt.timedelta(days=days("DAILY_CANDLES")))

        # delisted / renamed: only when the instrument list itself is fresh (a long Kite pause mustn't wipe data)
        newest = s.scalar(select(func.max(Instrument.updated_on)))
        if newest and (today - newest).days <= 3:
            stale_cut = newest - dt.timedelta(days=days("DELISTED"))
            stale = list(s.scalars(select(Instrument.instrument_token).where(Instrument.updated_on < stale_cut)))
            out["delisted_instruments"] = len(stale)
            if stale:
                n = s.scalar(select(func.count()).select_from(Candle).where(Candle.instrument_token.in_(stale))) or 0
                out["delisted_candles"] = n
                if not dry_run:
                    s.execute(delete(Candle).where(Candle.instrument_token.in_(stale)))
                    s.execute(delete(Instrument).where(Instrument.instrument_token.in_(stale)))
        else:
            out["delisted_instruments"] = 0

        # snapshots: one per account/kind/day after 30 days, none after 730
        purge("old_snapshots", Snapshot, Snapshot.taken_at < _ago("SNAPSHOTS", now))
        keep, extra = set(), []
        for sid, acct, kind, at in s.execute(select(Snapshot.id, Snapshot.account_id, Snapshot.kind, Snapshot.taken_at)
                                             .where(Snapshot.taken_at < _ago("SNAPSHOT_THIN", now),
                                                    Snapshot.taken_at >= _ago("SNAPSHOTS", now))
                                             .order_by(Snapshot.taken_at.desc())):
            key = (acct, kind, at.date())
            if key in keep:
                extra.append(sid)
            else:
                keep.add(key)                        # newest of the day is kept
        out["thinned_snapshots"] = len(extra)
        if extra and not dry_run:
            s.execute(delete(Snapshot).where(Snapshot.id.in_(extra)))

        purge("sentiment_scores", SentimentScore, SentimentScore.published_at < _ago("SENTIMENT", now))
        purge("capture_rows", BrowserCapture, BrowserCapture.captured_on < today - dt.timedelta(days=days("CAPTURES")))
        purge("recommendations", Recommendation, Recommendation.run_on < today - dt.timedelta(days=days("RECOMMENDATIONS")))
        purge("trade_ideas", TradeIdea, or_(
            and_(TradeIdea.r_multiple.is_not(None), TradeIdea.made_on < today - dt.timedelta(days=days("IDEAS_SCORED"))),
            and_(TradeIdea.r_multiple.is_(None), TradeIdea.made_on < today - dt.timedelta(days=days("IDEAS_UNSCORABLE")))))
        purge("forecasts", PredictionLog, or_(
            and_(PredictionLog.realized.is_not(None), PredictionLog.made_on < today - dt.timedelta(days=days("FORECASTS_SCORED"))),
            and_(PredictionLog.realized.is_(None), PredictionLog.made_on < today - dt.timedelta(days=days("FORECASTS_UNSCORED")))))
        purge("order_postbacks", OrderUpdate, OrderUpdate.received_at < _ago("POSTBACKS", now))
        purge("lab_results", LabResult, LabResult.run_at < _ago("LAB", now))
        purge("decision_log", DecisionLog, DecisionLog.day < (now - dt.timedelta(days=days("DECISIONS"))).date())

        old_lessons = list(s.scalars(select(Lesson.id).order_by(Lesson.created_at.desc()).offset(KEEP_LESSONS)))
        out["lessons"] = len(old_lessons)
        if old_lessons and not dry_run:
            s.execute(delete(Lesson).where(Lesson.id.in_(old_lessons)))
        if not dry_run:
            s.commit()

    folder = settings.PRIVATE_DIR / "browser_captures"
    cut = time.time() - days("CAPTURES") * 86400
    files = [p for p in folder.glob("*.json") if p.stat().st_mtime < cut] if folder.exists() else []
    out["capture_files"] = len(files)
    if not dry_run:
        for p in files:
            p.unlink(missing_ok=True)
    out["model_files"] = _old_models(dry_run)
    if not dry_run and engine.dialect.name == "sqlite" and sum(out.values()) > 0:
        try:
            with engine.connect() as c:                   # give the space back to the disk
                c.execute(text("VACUUM"))
        except Exception as e:                            # busy: next week
            log.warning("VACUUM skipped: %s", e)
    log.info("housekeeping%s: %s", " (dry run)" if dry_run else "", out)
    return out


def _old_models(dry_run: bool) -> int:
    """Learned-model weights files no longer needed: keep those the registry points at and the newest KEEP_MODELS."""
    import json
    root = settings.PRIVATE_DIR / "ml"
    n = 0
    if not root.exists():
        return 0
    for d in [p for p in root.iterdir() if p.is_dir()]:
        keep = set()
        reg = d / "registry.json"
        if reg.exists():
            try:
                keep = {m.get("file") for m in json.loads(reg.read_text()).values() if isinstance(m, dict)}
            except ValueError:
                continue                                  # unreadable registry: touch nothing
        models = sorted(d.glob("model-*.txt"), key=lambda p: p.name, reverse=True)
        keep |= {p.name for p in models[:KEEP_MODELS]}
        for p in models:
            if p.name in keep:
                continue
            n += 1
            if not dry_run:
                p.unlink(missing_ok=True)
                p.with_suffix(".json").unlink(missing_ok=True)
    return n
