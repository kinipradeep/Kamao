"""News agent: publisher RSS feeds -> headline, link, source, time, matched NSE symbols.

Only metadata is stored (headline + link); we never copy article bodies. Feed URLs change
over time; edit FEEDS or set NEWS_FEEDS (comma-separated name|url pairs) in .env.
"""
from __future__ import annotations
import datetime as dt
import os
import re
import feedparser
from sqlalchemy import select
from .. import settings
from ..db import AgentRun, Company, News, Session

FEEDS = {
    "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET Stocks": "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms",
    "Business Standard": "https://www.business-standard.com/rss/markets-106.rss",
    "Mint Markets": "https://www.livemint.com/rss/markets",
    "Moneycontrol": "https://www.moneycontrol.com/rss/business.xml",
    "SEBI": "https://www.sebi.gov.in/sebirss.xml",
    "RBI": "https://www.rbi.org.in/pressreleases_rss.xml",
}
if os.getenv("NEWS_FEEDS"):
    FEEDS = dict(x.split("|", 1) for x in os.getenv("NEWS_FEEDS").split(","))

SUFFIX = re.compile(r"\b(limited|ltd\.?|india|industries|corporation|corp\.?|company|co\.?|"
                    r"enterprises|holdings|the)\b", re.I)
AMBIGUOUS = {"bank", "power", "steel", "finance", "capital", "energy", "infra", "global", "united",
             "national", "indian", "first", "future", "star", "gold", "sun", "life", "home", "auto"}


def build_matcher(companies: list[tuple[str, str]]):
    """companies: (symbol, name). Matches distinctive names and symbols as whole words."""
    alias = {}
    for sym, name in companies:
        short = re.sub(r"\s+", " ", SUFFIX.sub("", name or "")).strip(" .&,-")
        if len(short) >= 4 and short.lower() not in AMBIGUOUS:
            alias[short.lower()] = sym
        if sym and len(sym) >= 4 and sym.isalpha() and sym.lower() not in AMBIGUOUS:
            alias[sym.lower()] = sym
    if not alias:
        return lambda text: []
    keys = sorted(alias, key=len, reverse=True)
    rx = re.compile(r"\b(" + "|".join(map(re.escape, keys)) + r")\b", re.I)
    return lambda text: sorted({alias[m.lower()] for m in rx.findall(text or "")})


def _when(entry) -> dt.datetime:
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    return dt.datetime(*t[:6], tzinfo=dt.timezone.utc) if t else dt.datetime.now(dt.timezone.utc)


def run(feeds: dict | None = None) -> int:
    feeds = feeds or FEEDS
    with Session() as s:
        match = build_matcher(s.execute(select(Company.nse_symbol, Company.name)).all())
        seen = set(s.scalars(select(News.url).where(
            News.published_at > dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7))))
        n, errors = 0, []
        for source, url in feeds.items():
            try:
                parsed = feedparser.parse(url, agent=settings.USER_AGENT)
            except Exception as e:
                errors.append(f"{source}: {e}")
                continue
            for e in parsed.entries:
                link = e.get("link")
                if not link or link in seen:
                    continue
                if s.scalar(select(News.id).where(News.url == link)):
                    continue
                title = re.sub(r"<[^>]+>", "", e.get("title", "")).strip()
                s.add(News(title=title, url=link, source=source, published_at=_when(e),
                           symbols=match(f"{title} {e.get('summary', '')[:300]}"), source_url=url))
                seen.add(link)
                n += 1
        s.add(AgentRun(agent="news", rows=n, ok=not errors or n > 0, message="; ".join(errors) or None))
        s.commit()
    return n
