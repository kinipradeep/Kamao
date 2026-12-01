"""Command line + scheduler.

  python -m invplat.cli init                 # create tables
  python -m invplat.cli companies            # company master
  python -m invplat.cli filings --days 7     # announcements -> filings/events/people
  python -m invplat.cli news
  python -m invplat.cli flows
  python -m invplat.cli digest
  python -m invplat.cli xbrl                 # fundamentals from data/inbox/xbrl
  python -m invplat.cli schedule             # run everything on a timetable (worker container)
  python -m invplat.cli make-admin you@example.com
  python -m invplat.cli reset-mfa you@example.com     # lost phone + recovery codes
"""
import argparse
import logging
from .db import Session, User, init_db
from .agents import company_master, digest, filings, flows, fundamentals, news

log = logging.getLogger("invplat")


def safe(fn, *a, **kw):
    try:
        n = fn(*a, **kw)
        log.info("%s.%s -> %s rows", fn.__module__.rsplit(".", 1)[-1], fn.__name__, n)
    except Exception:
        log.exception("agent failed: %s", fn.__module__)


def schedule():
    from apscheduler.schedulers.blocking import BlockingScheduler
    sch = BlockingScheduler(timezone="Asia/Kolkata")
    sch.add_job(safe, "cron", args=[company_master.run], day_of_week="mon-fri", hour=7, minute=5)
    sch.add_job(safe, "cron", args=[filings.run], kwargs={"days": 1}, minute="*/15", hour="8-22")
    sch.add_job(safe, "cron", args=[news.run], minute="*/10", hour="6-23")
    sch.add_job(safe, "cron", args=[digest.run], minute="7,37", hour="9-23")
    sch.add_job(safe, "cron", args=[flows.run], day_of_week="mon-fri", hour=18, minute=30)
    sch.add_job(safe, "cron", args=[fundamentals.run_inbox], hour=23, minute=15)
    log.info("scheduler started")
    sch.start()


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="invplat")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("init", "companies", "news", "flows", "digest", "xbrl", "schedule"):
        sub.add_parser(c)
    p = sub.add_parser("filings"); p.add_argument("--days", type=int, default=1)
    p = sub.add_parser("make-admin"); p.add_argument("email")
    p = sub.add_parser("reset-mfa"); p.add_argument("email")
    a = ap.parse_args(argv)
    init_db()
    match a.cmd:
        case "companies": safe(company_master.run)
        case "filings": safe(filings.run, days=a.days)
        case "news": safe(news.run)
        case "flows": safe(flows.run)
        case "digest": safe(digest.run)
        case "xbrl": safe(fundamentals.run_inbox)
        case "schedule": schedule()
        case "make-admin":
            with Session() as s:
                u = s.query(User).filter_by(email=a.email.lower()).one()
                u.is_admin = True
                u.session_epoch = (u.session_epoch or 0) + 1   # must sign in again (and enrol MFA)
                s.commit()
                print("ok: next sign-in requires two-step verification setup")
        case "reset-mfa":
            with Session() as s:
                u = s.query(User).filter_by(email=a.email.lower()).one()
                u.mfa_enabled, u.mfa_secret_enc, u.mfa_last_step, u.recovery_hashes = False, None, None, []
                u.session_epoch = (u.session_epoch or 0) + 1
                s.commit()
                print("MFA reset; all sessions signed out")


if __name__ == "__main__":
    main()
