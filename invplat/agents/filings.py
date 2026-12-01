"""Filings agent: exchange announcements -> filings, events (calendar), people changes.

Sources are pluggable (`SOURCES`):
  * nse_api      : NSE corporate-announcements JSON (low-volume, robots-respecting fallback)
  * inbox        : JSON/CSV exports dropped into data/inbox/announcements_*.json|csv
  * vendor       : licensed feed (e.g. TrueData Corporate Announcements API) — preferred
                   for production; fill in `VendorSource` once you have the API docs/key.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass
import pandas as pd
from sqlalchemy import select
from .. import fetch, settings
from ..db import AgentRun, BoardRole, Company, Event, Filing, Person, Session

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


@dataclass
class RawFiling:
    exchange: str
    ref: str
    symbol: str | None
    isin: str | None
    subject: str
    detail: str
    filed_at: dt.datetime
    pdf_url: str | None
    source_url: str


# --------------------------------------------------------------------------- classification
RULES = [  # (category, regex over subject+detail) — first match wins, order matters
    ("concall_transcript", r"transcript"),
    ("investor_meet", r"analyst|institutional investor|investor meet|investors? conference|con\.? ?call|"
                      r"conference call|earnings call|investor presentation|roadshow"),
    ("results", r"financial results?|outcome of board meeting.*result|unaudited|audited results"),
    ("board_meeting", r"board meeting|meeting of the board"),
    ("agm", r"annual general meeting|\bagm\b|e-?voting|postal ballot"),
    ("auditor", r"(statutory|secretarial|internal|cost) auditors?\b|resignation of .{0,40}auditor"),
    ("kmp_change", r"appointment|re-?appointment|resignation|cessation|change in (director|management|kmp)|"
                   r"key managerial|chief (executive|financial)|company secretary|managing director"),
    ("record_date", r"record date|book closure|dividend"),
    ("credit_rating", r"credit rating|rating"),
    ("pledge", r"pledge|encumbrance"),
    ("insider", r"insider trading|regulation 7\(2\)|sast|regulation 29|regulation 31"),
    ("shareholding", r"shareholding pattern"),
    ("corporate_action", r"bonus|split|buy-?back|rights issue|preferential|qip"),
    ("deal", r"acquisition|amalgamation|merger|demerger|scheme of arrangement|joint venture"),
    ("order", r"\border\b|contract|letter of award|bagg"),
    ("litigation", r"litigation|penalty|show cause|\bsebi order\b|tax demand"),
]
EVENT_KINDS = {"board_meeting", "results", "investor_meet", "agm", "record_date"}


def classify(subject: str, detail: str = "") -> str:
    """Exchange subjects are standardised ("Board Meeting Intimation", "Outcome of Board
    Meeting"...), so match the subject first and only fall back to the free-text detail."""
    s = subject.lower()
    if re.search(r"board meeting intimation|intimation of board meeting|prior intimation", s):
        return "board_meeting"
    if "outcome of board meeting" in s:
        return "results" if re.search(r"financial results?|audited|unaudited", detail.lower()) else "board_outcome"
    for text in (s, f"{s} {detail.lower()}"):
        for cat, rx in RULES:
            if re.search(rx, text):
                return cat
    return "other"


MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
DATE_RX = [
    (re.compile(rf"(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:of\s+)?({MONTHS})[a-z]*[,.]?\s*(\d{{4}})", re.I), "dmy"),
    (re.compile(rf"({MONTHS})[a-z]*\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(\d{{4}})", re.I), "mdy"),
    (re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b"), "num"),
]


def extract_event_date(text: str, filed: dt.date) -> dt.date | None:
    found = []
    for rx, kind in DATE_RX:
        for m in rx.finditer(text):
            try:
                if kind == "dmy":
                    d = dt.datetime.strptime(f"{m[1]} {m[2][:3]} {m[3]}", "%d %b %Y").date()
                elif kind == "mdy":
                    d = dt.datetime.strptime(f"{m[2]} {m[1][:3]} {m[3]}", "%d %b %Y").date()
                else:
                    d = dt.date(int(m[3]), int(m[2]), int(m[1]))   # Indian filings: DD-MM-YYYY
            except ValueError:
                continue
            found.append(d)
    future = sorted(d for d in found if filed - dt.timedelta(days=1) <= d <= filed + dt.timedelta(days=120))
    return future[0] if future else None


PEOPLE_RX = re.compile(
    r"(appointment|re-?appointment|resignation|cessation)\s+of\s+(?:mr\.?|ms\.?|mrs\.?|dr\.?|shri|smt\.?)\s+"
    r"([a-z][a-z.\s]{2,60}?)\s*(?:\(din[:\s]*(\d{8})\))?\s*(?:,|as|from|from the post of)\s+"
    r"(?:the\s+)?([a-z &()-]{3,60}?)(?:\s+of the company|\s+w\.?e\.?f|\s+with effect|[.,;]|$)",
    re.I)
ROLE_MAP = [("chief executive", "CEO"), ("managing director", "MD"), ("chief financial", "CFO"),
            ("company secretary", "CS"), ("independent", "ID"), ("chair", "Chair"),
            ("whole[- ]time", "WTD"), ("non-executive", "NID"), ("auditor", "Auditor"), ("director", "Director")]


def extract_people(text: str):
    out = []
    for m in PEOPLE_RX.finditer(text):
        role_txt = m[4].lower()
        role = next((r for k, r in ROLE_MAP if re.search(k, role_txt)), m[4].strip().title())
        out.append({"change": "start" if "appoint" in m[1].lower() else "end",
                    "name": " ".join(w.capitalize() for w in m[2].split()).strip(" ."),
                    "din": m[3], "role": role})
    return out


# --------------------------------------------------------------------------- sources
class NseApiSource:
    URL = ("https://www.nseindia.com/api/corporate-announcements?index=equities"
           "&from_date={f}&to_date={t}")

    def fetch(self, since: dt.date, until: dt.date) -> list[RawFiling]:
        url = self.URL.format(f=since.strftime("%d-%m-%Y"), t=until.strftime("%d-%m-%Y"))
        r = fetch.get(url, warmup="https://www.nseindia.com",
                      headers={"Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements"})
        return [self.parse(x, url) for x in r.json()]

    @staticmethod
    def parse(x: dict, url: str = "") -> RawFiling:
        when = x.get("an_dt") or x.get("sort_date") or x.get("dt")
        filed = pd.to_datetime(when, dayfirst=True, errors="coerce")
        filed = (filed.to_pydatetime() if pd.notna(filed) else dt.datetime.now()).replace(tzinfo=IST)
        subject = (x.get("desc") or "").strip()
        detail = (x.get("attchmntText") or "").strip()
        ref = str(x.get("seq_id") or hashlib.sha1(f"{x.get('symbol')}{when}{subject}".encode(), usedforsecurity=False).hexdigest()[:20])
        return RawFiling("NSE", ref, x.get("symbol"), x.get("sm_isin"), subject, detail, filed,
                         x.get("attchmntFile"), url)


class InboxSource:
    """Drop exchange/vendor exports: announcements_*.json (NSE JSON shape) or *.csv with
    columns symbol,isin,subject,detail,filed_at,pdf_url,exchange."""

    def fetch(self, since, until) -> list[RawFiling]:
        out = []
        for p in sorted(settings.INBOX.glob("announcements_*.json")):
            out += [NseApiSource.parse(x, f"file://{p.name}") for x in json.loads(p.read_text())]
        for p in sorted(settings.INBOX.glob("announcements_*.csv")):
            for r in pd.read_csv(p).fillna("").to_dict("records"):
                filed = pd.to_datetime(r["filed_at"], dayfirst=True).to_pydatetime().replace(tzinfo=IST)
                ref = hashlib.sha1(f"{r['symbol']}{r['filed_at']}{r['subject']}".encode(), usedforsecurity=False).hexdigest()[:20]
                out.append(RawFiling(r.get("exchange") or "BSE", ref, r["symbol"] or None, r["isin"] or None,
                                     r["subject"], r["detail"], filed, r["pdf_url"] or None, f"file://{p.name}"))
        return out


class VendorSource:
    """Licensed corporate-announcements feed. Implement once the vendor contract + docs arrive."""

    def fetch(self, since, until):
        return []


SOURCES = [VendorSource(), NseApiSource(), InboxSource()]


# --------------------------------------------------------------------------- persist
def _upsert_people(s, isin, filing: Filing):
    for p in extract_people(f"{filing.subject}. {filing.detail or ''}"):
        person = None
        if p["din"]:
            person = s.scalar(select(Person).where(Person.din == p["din"]))
        if person is None:
            person = s.scalar(select(Person).where(Person.name == p["name"]))
        if person is None:
            person = Person(name=p["name"], din=p["din"])
            s.add(person)
            s.flush()
        when = filing.filed_at.date()
        if p["change"] == "start":
            s.add(BoardRole(person_id=person.id, isin=isin, role=p["role"], start_date=when,
                            source_url=filing.pdf_url or filing.source_url))
        else:
            role = s.scalar(select(BoardRole).where(BoardRole.person_id == person.id, BoardRole.isin == isin,
                                                    BoardRole.end_date.is_(None)))
            if role:
                role.end_date = when
            else:
                s.add(BoardRole(person_id=person.id, isin=isin, role=p["role"], end_date=when,
                                source_url=filing.pdf_url or filing.source_url))


def ingest(raws: list[RawFiling]) -> int:
    n = 0
    with Session() as s:
        sym_to_isin = dict(s.execute(select(Company.nse_symbol, Company.isin)).all())
        known_isins = set(sym_to_isin.values())
        for r in raws:
            if s.scalar(select(Filing.id).where(Filing.exchange == r.exchange, Filing.exchange_ref == r.ref)):
                continue
            isin = r.isin if r.isin in known_isins else sym_to_isin.get((r.symbol or "").upper())
            cat = classify(r.subject, r.detail)
            f = Filing(isin=isin, symbol=r.symbol, exchange=r.exchange, exchange_ref=r.ref, category=cat,
                       subject=r.subject, detail=r.detail, filed_at=r.filed_at, pdf_url=r.pdf_url,
                       source_url=r.source_url)
            s.add(f)
            s.flush()
            if cat in EVENT_KINDS:
                s.add(Event(isin=isin, kind=cat, filing_id=f.id, title=r.subject,
                            event_date=extract_event_date(f"{r.subject} {r.detail}", r.filed_at.date())))
            if cat in ("kmp_change", "auditor") and isin:
                _upsert_people(s, isin, f)
            n += 1
        s.commit()
    return n


def run(days: int = 1) -> int:
    until = dt.date.today()
    since = until - dt.timedelta(days=days)
    total, errors = 0, []
    for src in SOURCES:
        try:
            total += ingest(src.fetch(since, until))
        except Exception as e:                       # one bad source never stops the others
            errors.append(f"{type(src).__name__}: {e}")
    with Session() as s:
        s.add(AgentRun(agent="filings", rows=total, ok=not errors or total > 0, message="; ".join(errors) or None))
        s.commit()
    return total
