"""Shareholding agent: quarterly shareholding patterns (SEBI LODR regulation 31) from NSE's official feed.

feed https://nsearchives.nseindia.com/content/RSS/Shareholding_Pattern.xml  -> one XBRL file per company.
Stored per company and quarter: promoter, foreign institutions, domestic institutions, public (% of shares) and
`pledged` = promoter shares pledged or otherwise encumbered, as % of the promoters' own holding.

The taxonomy (in-bse-shp) changed over the years: percentages are fractions (0.6177) in current files and percent
(61.77) in old ones; "pledged or encumbered" was one figure before 2025 and is split since. A company without any
encumbrance leaves the figure out and says so in the declaration ("Whether any shares held by promoters are
encumbered ...: false"). No figure and no declaration means unknown, never zero.
"""
from __future__ import annotations
import datetime as dt
from collections import defaultdict
from sqlalchemy import select
from defusedxml import ElementTree as ET
from .. import fetch
from ..db import AgentRun, Session, Shareholding
from . import feeds
from .fundamentals import _date, _local, _maps, _resolve, _text, feed_items

FEED = "https://nsearchives.nseindia.com/content/RSS/Shareholding_Pattern.xml"
PROMOTER, PUBLIC = "ShareholdingOfPromoterAndPromoterGroup", "PublicShareholding"
PCT = "ShareholdingAsAPercentageOfTotalNumberOfShares"
ENC_SHARES = ("NumberOfSharesEncumbered", "PledgedOrEncumberedNumberOfShares", "NumberOfSharesEncumberedUnderPledged")
ENC_PCT = ("EncumberedSharesHeldAsPercentageOfTotalNumberOfShares",
           "PledgedOrEncumberedSharesHeldAsPercentageOfTotalNumberOfShares",
           "EncumberedShareUnderPledgedAsPercentageOfTotalNumberOfShares")
DECLARED = ("WhetherAnySharesHeldByPromotersAreEncumberedUnderPledged",
            "WhetherAnySharesHeldByPromotersAreEncumberedUnderNonDisposalUndertaking",
            "WhetherAnySharesHeldByPromotersAreEncumberedOtherThanByWayOfPledgeOrNDU",
            "WhetherAnySharesHeldByPromotersArePledgeOrOtherwiseEncumbered")


def parse(xml: bytes) -> dict:
    """{symbol, scrip, isin, quarter_end, promoter, public, fii, dii, pledged}; a missing figure is None."""
    start = xml.find(b"<")
    root = ET.fromstring(xml[start:] if start > 0 else xml)
    member: dict[str, str] = {}
    instants: dict[str, dt.date] = {}
    for c in root.iter():
        if _local(c.tag) == "context":
            dims = [(_text(e).split(":")[-1]) for e in c.iter() if _local(e.tag) == "explicitMember"]
            typed = any(_local(e.tag) == "typedMember" for e in c.iter())
            if len(dims) == 1 and not typed:
                member[c.get("id")] = dims[0].removesuffix("Member")
                at = next((_date(e.text) for e in c.iter() if _local(e.tag) == "instant"), None)
                if at:
                    instants.setdefault(member[c.get("id")], at)
    meta = {"symbol": None, "scrip": None, "isin": None, "quarter_end": None}
    first = {"Symbol": "symbol", "NSESymbol": "symbol", "ScripCode": "scrip", "ISIN": "isin", "DateOfReport": "quarter_end"}
    vals, declared = defaultdict(dict), []
    for el in root.iter():
        name, ref = _local(el.tag), el.get("contextRef")
        if not ref:
            continue
        if name in first and _text(el) and not meta[first[name]]:
            meta[first[name]] = _text(el)
        elif name in DECLARED:
            declared.append(_text(el).lower() in ("true", "yes"))
        elif ref in member:
            try:
                vals[member[ref]].setdefault(name, float(_text(el)))
            except ValueError:
                pass
    pro, pub = vals.get(PROMOTER, {}), vals.get(PUBLIC, {})
    total = (pro.get(PCT) or 0) + (pub.get(PCT) or 0)
    if not total:
        raise ValueError("no promoter / public percentages found")
    scale = 100.0 if total <= 1.5 else 1.0
    if not 85 <= total * scale <= 100.6:            # shares held by employee trusts etc. make up the rest
        raise ValueError(f"promoter + public is {total * scale:.1f}%, not about 100%")

    def pct(*names):
        got = [vals[n][PCT] * scale for n in names if PCT in vals.get(n, {})]
        return round(sum(got), 3) if got else None
    promoter = pct(PROMOTER) or 0.0
    held = pro.get("NumberOfShares") or pro.get("NumberOfFullyPaidUpEquityShares")
    enc = next((pro[k] for k in ENC_SHARES if k in pro), None)
    pledged = None
    if enc is not None and held:
        pledged = enc / held * 100
    elif any(k in pro for k in ENC_PCT):
        pledged = next(pro[k] for k in ENC_PCT if k in pro) * scale
    elif promoter == 0 or (declared and not any(declared)):
        pledged = 0.0
    if pledged is not None and not 0 <= pledged <= 100.5:
        raise ValueError(f"pledge of {pledged:.0f}% of the promoters' holding can't be right")
    q = _date(meta["quarter_end"]) or instants.get(PROMOTER) or instants.get(PUBLIC)   # the figures' own date
    if not q:
        raise ValueError("no report date")
    return {**meta, "quarter_end": q, "promoter": promoter, "public": pct(PUBLIC),
            "fii": pct("InstitutionsForeign"), "dii": pct("InstitutionsDomestic"),
            "pledged": None if pledged is None else round(min(pledged, 100.0), 3)}


def ingest(xml: bytes, source_url: str, maps: dict | None = None) -> int:
    p = parse(xml)
    isin = _resolve(p, maps or _maps())
    if not isin:
        return 0
    with Session() as s:
        row = s.scalar(select(Shareholding).filter_by(isin=isin, quarter_end=p["quarter_end"])) \
            or Shareholding(isin=isin, quarter_end=p["quarter_end"])
        for k in ("promoter", "pledged", "fii", "dii", "public"):
            setattr(row, k, p[k])
        row.source_url, row.fetched_at = source_url, dt.datetime.now(dt.timezone.utc)
        s.add(row)
        s.commit()
    return 1


def run(url: str = FEED, max_docs: int = 60) -> int:
    from .digest import attachment_allowed
    errors: list[str] = []
    links: list[str] = []
    try:
        links = [i["link"] for i in feed_items(fetch.get(url, max_bytes=5 * 1024 * 1024).content)
                 if attachment_allowed(i["link"]) and i["link"].lower().endswith(".xml")]
    except Exception as e:
        errors.append(f"feed: {type(e).__name__}: {e}"[:240])
    maps = _maps()
    n, _ = feeds.work("shareholding", links + feeds.retry_queue("shareholding"), lambda x, u: ingest(x, u, maps), max_docs, errors)
    with Session() as s:
        s.add(AgentRun(agent="shareholding", rows=n, ok=not errors or n > 0, message="; ".join(errors) or None))
        s.commit()
    return n
