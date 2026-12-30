"""Shared polling for NSE's RSS feeds: remembers every file it has handled, so the feeds can be checked every
15 minutes (they hold only the newest filings; one seen in Dec 2026 held a single item) without fetching anything
twice, and a file that fails is tried again later instead of being lost."""
from __future__ import annotations
import datetime as dt
import logging
from sqlalchemy import select
from .. import fetch
from ..db import FeedDoc, Session

log = logging.getLogger("feeds")
MAX_TRIES = 5
MAX_BYTES = 15 * 1024 * 1024


def _aware(t: dt.datetime) -> dt.datetime:
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def due(links: list[str], now: dt.datetime | None = None) -> list[str]:
    """Links not handled yet, or whose last failure is old enough to retry (1, 4, 9, 16 hours)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    with Session() as s:
        got = {d.url: d for d in s.scalars(select(FeedDoc).where(FeedDoc.url.in_(links)))}
    out = []
    for u in dict.fromkeys(links):
        d = got.get(u)
        if d is None or (d.status != "ok" and d.tries < MAX_TRIES
                         and now - _aware(d.at) >= dt.timedelta(hours=d.tries ** 2)):
            out.append(u)
    return out


def record(url: str, kind: str, status: str, note: str | None = None) -> None:
    with Session() as s:
        d = s.scalar(select(FeedDoc).where(FeedDoc.url == url)) or FeedDoc(url=url, kind=kind, tries=0)
        d.status, d.note, d.tries = status, (note or None) and note[:300], (d.tries or 0) + 1
        d.at = dt.datetime.now(dt.timezone.utc)
        s.add(d)
        s.commit()


def retry_queue(kind: str, limit: int = 20) -> list[str]:
    """Failed files that have since dropped out of the feed still get their retries."""
    with Session() as s:
        urls = s.scalars(select(FeedDoc.url).where(FeedDoc.kind == kind, FeedDoc.status != "ok", FeedDoc.tries < MAX_TRIES)
                         .order_by(FeedDoc.at).limit(limit)).all()
    return due(list(urls))


def work(kind: str, links: list[str], ingest, max_docs: int, errors: list[str]) -> tuple[int, int]:
    """Fetch and ingest what's due. ingest(xml, url) returns rows written; 0 means no matching company."""
    n = docs = 0
    for link in due(links)[:max_docs]:
        docs += 1
        try:
            got = ingest(fetch.get(link, max_bytes=MAX_BYTES).content, link)
            n += got
            record(link, kind, "ok" if got else "unmatched", None if got else "company not in our list, or nothing readable")
        except Exception as e:
            log.warning("skipped %s: %s", link, e)
            record(link, kind, "failed", f"{type(e).__name__}: {e}")
            if len(errors) < 4:
                errors.append(f"{link.rsplit('/', 1)[-1]}: {type(e).__name__}: {e}"[:240])
    return n, docs
