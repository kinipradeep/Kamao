"""Command line + scheduler.

  python -m invplat.cli init                 # create tables
  python -m invplat.cli companies            # company master
  python -m invplat.cli filings --days 7     # announcements -> filings/events/people
  python -m invplat.cli news
  python -m invplat.cli flows
  python -m invplat.cli digest
  python -m invplat.cli xbrl                 # fundamentals from data/inbox/xbrl
  python -m invplat.cli fundamentals         # new results / annual-report XBRL from NSE's feeds (+ inbox)
  python -m invplat.cli shareholding         # promoter holding and pledges from NSE's feed
  python -m invplat.cli schedule             # run everything on a timetable (worker container)
  python -m invplat.cli invite you@example.com --admin  # one-time invitation link (members: drop --admin)
  python -m invplat.cli users                         # who has an account, role, authenticator, last sign-in
  python -m invplat.cli purge [--dry-run]             # delete old data (weekly by itself, Sunday 03:10)
  python -m invplat.cli enable / disable you@example.com  # let someone sign in / stop them
  python -m invplat.cli create-admin you@example.com  # new admin; password prompted (installer: --password-stdin)
  python -m invplat.cli make-admin you@example.com    # promote an existing account
  python -m invplat.cli reset-mfa you@example.com     # lost phone + recovery codes
  python -m invplat.cli reset-password you@example.com  # forgotten: prints a temporary one (must be replaced)
"""
import argparse
import datetime as dt
import getpass
import logging
import os
import sys
from . import security as sec, settings
from .db import Consent, Session, User, init_db
from .agents import company_master, digest, filings, flows, fundamentals, housekeeping, news, shareholding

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
    sch.add_job(safe, "interval", args=[company_master.ensure], minutes=30, max_instances=1, coalesce=True,
                next_run_time=dt.datetime.now(dt.timezone.utc))          # no company list, no matched filings: don't wait for 07:05
    sch.add_job(safe, "cron", args=[filings.run], kwargs={"days": 1}, minute="*/15", hour="8-22")
    sch.add_job(safe, "cron", args=[news.run], minute="*/10", hour="6-23")
    sch.add_job(safe, "cron", args=[digest.run], minute="7,37", hour="9-23")
    sch.add_job(safe, "cron", args=[flows.run], day_of_week="mon-fri", hour=18, minute=30)
    sch.add_job(safe, "cron", args=[fundamentals.run_inbox], hour=23, minute=15)
    sch.add_job(safe, "cron", args=[fundamentals.run_feeds], minute="3-59/15", max_instances=1, coalesce=True)
    sch.add_job(safe, "cron", args=[shareholding.run], minute="8-59/15", max_instances=1, coalesce=True)   # day and night:
    # the feeds hold only the newest filings, and companies file until midnight
    sch.add_job(safe, "cron", args=[housekeeping.run], day_of_week="sun", hour=3, minute=10)   # old data clean-up
    log.info("scheduler started")
    sch.start()


EXISTS = 3   # create-admin exit code when the account already exists (installer treats it as "keep")


def create_admin(email: str, password: str, name: str = "") -> bool:
    """Create the site admin with the given password and NO second factor yet: login sends an admin
    without MFA to /mfa/setup, so the authenticator is enrolled at first sign-in.
    If the email already exists it is made admin; its password and MFA are left alone. Returns created?"""
    email = email.strip().lower()
    if not email or "@" not in email:
        raise SystemExit("create-admin: give a valid email")
    with Session() as s:
        u = s.query(User).filter_by(email=email).one_or_none()
        if u:
            if not u.is_admin:
                u.is_admin, u.session_epoch = True, (u.session_epoch or 0) + 1
                s.commit()
            return False
        if (err := sec.password_problem(password)):
            raise SystemExit(f"create-admin: {err}")
        # must_change_password: the generated password sits in /root/kamao-credentials.txt, so it is
        # single-use: after the authenticator is set up, the admin must choose their own password.
        u = User(email=email, name=name.strip()[:120] or None, password_hash=sec.hash_password(password),
                 is_admin=True, mfa_enabled=False, must_change_password=True)
        s.add(u)
        s.flush()
        # The owner creates their own account at install time: log it like a sign-up (DPDP), alerts off.
        s.add(Consent(user_id=u.id, purpose="account", notice_version=settings.NOTICE_VERSION, granted=True))
        s.add(Consent(user_id=u.id, purpose="email_alerts", notice_version=settings.NOTICE_VERSION, granted=False))
        s.commit()
        return True


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="invplat")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("init", "companies", "news", "flows", "digest", "xbrl", "fundamentals", "shareholding", "schedule"):
        sub.add_parser(c)
    p = sub.add_parser("filings"); p.add_argument("--days", type=int, default=1)
    p = sub.add_parser("create-admin"); p.add_argument("email"); p.add_argument("--name", default="")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (installer)")
    p = sub.add_parser("make-admin"); p.add_argument("email")
    p = sub.add_parser("purge", help="delete old data (see invplat/agents/housekeeping.py)")
    p.add_argument("--dry-run", action="store_true", help="only count what would be deleted")
    p = sub.add_parser("set-admin", help="create or update an admin with a password read from stdin (root)")
    p.add_argument("email"); p.add_argument("--name", default="")
    p = sub.add_parser("invite"); p.add_argument("email"); p.add_argument("--admin", action="store_true")
    p.add_argument("--name", default=""); p.add_argument("--days", type=int, default=0)
    sub.add_parser("users")
    p = sub.add_parser("enable"); p.add_argument("email")
    p = sub.add_parser("disable"); p.add_argument("email")
    p = sub.add_parser("reset-mfa"); p.add_argument("email")
    p = sub.add_parser("reset-password"); p.add_argument("email")
    a = ap.parse_args(argv)
    init_db()
    match a.cmd:
        case "companies": safe(company_master.run)
        case "filings": safe(filings.run, days=a.days)
        case "news": safe(news.run)
        case "flows": safe(flows.run)
        case "digest": safe(digest.run)
        case "xbrl": safe(fundamentals.run_inbox)
        case "fundamentals": safe(fundamentals.run)
        case "shareholding": safe(shareholding.run)
        case "schedule": schedule()
        case "create-admin":
            pw = sys.stdin.readline().strip() if a.password_stdin else os.environ.pop("KAMAO_ADMIN_PASSWORD", "")
            with Session() as s:
                exists = s.query(User).filter_by(email=a.email.strip().lower()).one_or_none() is not None
            if not pw and not exists and not a.password_stdin:
                pw = getpass.getpass("Password (10+ chars): ")
            if create_admin(a.email, pw, a.name):
                print("Admin created. Sign in at /login; you'll be asked to set up your authenticator app.")
            else:
                print("Account already exists: it is an admin now; password and authenticator unchanged.")
                sys.exit(EXISTS)
        case "make-admin":
            with Session() as s:
                u = s.query(User).filter_by(email=a.email.strip().lower()).one_or_none()
                if not u:
                    sys.exit(f"No account for {a.email}. Create one with:  invite {a.email} --admin")
                u.is_admin = True
                u.session_epoch = (u.session_epoch or 0) + 1   # must sign in again (and enrol MFA)
                s.commit()
                print("ok: next sign-in requires two-step verification setup")
        case "purge":
            out = housekeeping.clean(dry_run=a.dry_run)
            print(("Would delete" if a.dry_run else "Deleted") + ": " +
                  (", ".join(f"{k} {v}" for k, v in out.items() if v) or "nothing (all data is within its retention period)"))
        case "set-admin":
            from . import invites
            email = a.email.strip().lower()
            pw = sys.stdin.readline().rstrip("\n")
            if not invites.EMAIL.match(email):
                sys.exit("set-admin: give a valid email")
            if (err := sec.password_problem(pw)):
                sys.exit(f"set-admin: {err}")
            with Session() as s:
                u = s.query(User).filter_by(email=email).one_or_none()
                created = u is None
                if created:
                    u = User(email=email, name=a.name.strip()[:120] or None, password_hash=sec.hash_password(pw),
                             is_admin=True)
                    s.add(u)
                    s.flush()
                    s.add(Consent(user_id=u.id, purpose="account", notice_version=settings.NOTICE_VERSION, granted=True))
                    s.add(Consent(user_id=u.id, purpose="email_alerts", notice_version=settings.NOTICE_VERSION, granted=False))
                else:
                    u.password_hash, u.is_admin = sec.hash_password(pw), True
                    u.must_change_password, u.disabled = False, False
                    u.session_epoch = (u.session_epoch or 0) + 1
                invites.audit(s, "server", "admin_password_set", email, "created" if created else "updated")
                s.commit()
            print(f"Site admin {email} {'created' if created else 'updated'}; other sessions signed out.")
        case "invite":
            from . import invites
            try:
                inv, raw = invites.create(a.email, is_admin=a.admin, name=a.name, days=a.days or None)
            except invites.InviteError as e:
                print(e, file=sys.stderr)
                sys.exit(EXISTS)
            print(f"Invitation for {inv.email} ({'admin' if inv.is_admin else 'member'}), works once, "
                  f"expires {inv.expires_at:%d %b %Y %H:%M} UTC:\n{invites.link(raw)}")
        case "users":
            with Session() as s:
                rows = s.query(User).order_by(User.is_admin.desc(), User.email).all()
            for u in rows:
                last = u.last_login_at.strftime("%Y-%m-%d %H:%M") if u.last_login_at else "never"
                print(f"{u.email:40} {'admin ' if u.is_admin else 'member'} auth={'on ' if u.mfa_enabled else 'off'} "
                      f"{'OFF ' if u.disabled else ''}last={last}")
            if not rows:
                print("No accounts yet. Create one:  invite you@example.com --admin")
        case "enable" | "disable":
            from . import invites
            with Session() as s:
                u = s.query(User).filter_by(email=a.email.strip().lower()).one_or_none()
                if not u:
                    sys.exit(f"No account for {a.email}")
                u.disabled = a.cmd == "disable"
                if u.disabled:
                    u.session_epoch = (u.session_epoch or 0) + 1
                invites.audit(s, "server", a.cmd, u.email)
                s.commit()
            print(f"{a.email}: sign-in {'switched off' if a.cmd == 'disable' else 'allowed'}")
        case "reset-password":
            import secrets as _secrets
            pw = _secrets.token_urlsafe(15)
            with Session() as s:
                u = s.query(User).filter_by(email=a.email.strip().lower()).one_or_none()
                if not u:
                    sys.exit(f"No account for {a.email}. Create one with:  invite {a.email} --admin")
                u.password_hash, u.must_change_password = sec.hash_password(pw), True
                u.session_epoch = (u.session_epoch or 0) + 1
                s.commit()
            print(f"Temporary password for {u.email}: {pw}\n(shown once; must be replaced after signing in)")
        case "reset-mfa":
            with Session() as s:
                u = s.query(User).filter_by(email=a.email.strip().lower()).one_or_none()
                if not u:
                    sys.exit(f"No account for {a.email}. Create one with:  invite {a.email} --admin")
                u.mfa_enabled, u.mfa_secret_enc, u.mfa_last_step, u.recovery_hashes = False, None, None, []
                u.session_epoch = (u.session_epoch or 0) + 1
                s.commit()
                print("MFA reset; all sessions signed out")


if __name__ == "__main__":
    main()
