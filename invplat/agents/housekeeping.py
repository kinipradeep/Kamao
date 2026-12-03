"""Weekly clean-up of the members' site database (Sunday 03:10 IST; Admin → Run now; `invplat.cli purge`).

Deleted (defaults; override with RETAIN_<NAME>_DAYS):
  sign-in throttle records                         after 2 days
  used, revoked or expired invitations              after 30 days
  agent run log                                     after 90 days
  cached filing PDFs (can be fetched again)         after 180 days
  news headlines                                    after 400 days
  bulk / block deals                                after 1100 days
  admin activity log                                after 1100 days
Never deleted: companies, filings, events, people, financials, shareholding, AI summaries, members'
accounts, watchlists and their consent records (DPDP: kept while the account exists; deleting an account
removes them).
"""
from __future__ import annotations
import datetime as dt
import logging
import os
import time
from sqlalchemy import delete, func, or_, select
from .. import settings
from ..db import AdminAudit, AgentRun, AuthAttempt, Deal, Invite, News, Session

log = logging.getLogger("housekeeping")
DEFAULTS = {"THROTTLE": 2, "INVITES": 30, "AGENT_RUNS": 90, "PDFS": 180, "NEWS": 400, "DEALS": 1100, "ADMIN_LOG": 1100}


def days(name: str) -> int:
    v = os.environ.get(f"RETAIN_{name}_DAYS", "")
    return int(v) if v.isdigit() and int(v) > 0 else DEFAULTS[name]


def clean(dry_run: bool = False, now: dt.datetime | None = None) -> dict[str, int]:
    """{what: rows/files deleted (or that would be with dry_run)}."""
    now = now or dt.datetime.now(dt.timezone.utc)
    ago = lambda name: now - dt.timedelta(days=days(name))
    out: dict[str, int] = {}
    with Session() as s:
        def purge(label, model, *where):
            n = s.scalar(select(func.count()).select_from(model).where(*where)) or 0
            if n and not dry_run:
                s.execute(delete(model).where(*where))
            out[label] = n

        purge("throttle", AuthAttempt, AuthAttempt.at < ago("THROTTLE"))
        purge("invites", Invite, or_(Invite.used_at < ago("INVITES"), Invite.revoked_at < ago("INVITES"),
                                     Invite.expires_at < ago("INVITES")))
        purge("agent_runs", AgentRun, AgentRun.started_at < ago("AGENT_RUNS"))
        purge("news", News, News.published_at < ago("NEWS"))
        purge("deals", Deal, Deal.date < ago("DEALS").date())
        purge("admin_log", AdminAudit, AdminAudit.at < ago("ADMIN_LOG"))
        cut = time.time() - days("PDFS") * 86400
        pdfs = [p for p in settings.PDF_DIR.glob("**/*") if p.is_file() and p.stat().st_mtime < cut]
        out["pdfs"] = len(pdfs)
        if not dry_run:
            for p in pdfs:
                p.unlink(missing_ok=True)
            total = sum(out.values())
            s.add(AgentRun(agent="housekeeping", rows=total,
                           message=", ".join(f"{k} {v}" for k, v in out.items() if v) or "nothing to clean"))
            s.commit()
    log.info("housekeeping%s: %s", " (dry run)" if dry_run else "", out)
    return out


def run() -> int:
    """Agent entry point (scheduler / admin "Run now")."""
    return sum(clean().values())
