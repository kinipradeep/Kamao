"""The company list: loads itself, says so when it can't, and survives a symbol moving to a new ISIN."""
import datetime as dt
import pytest
from invplat import fetch
from invplat.agents import company_master as cm, feeds
from invplat.db import AgentRun, Company, FeedDoc, Session, init_db
from research_private import coverage, kindex

HEAD = "SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
ROW = "{s},{n},EQ,06-OCT-2008,5,1,{i},5\n"
IND = "Company Name,Industry,Symbol,Series,ISIN Code\nZed Bank,Financial Services,ZEDBK,EQ,INE0ZED00011\n"


@pytest.fixture
def db():
    init_db()
    yield
    with Session() as s:
        s.query(Company).filter(Company.isin.like("INE0ZED%")).delete()
        s.query(FeedDoc).filter(FeedDoc.url.like("https://zed.test/%")).delete()
        s.query(AgentRun).filter_by(agent="company_master").delete()
        s.commit()


def _get(sym):
    with Session() as s:
        return s.query(Company).filter_by(nse_symbol=sym).one()


def test_industry_new_isin_and_unmatched_filings(db):
    feeds.record("https://zed.test/a.xml", "results", "unmatched", "company not in our list")
    assert feeds.due(["https://zed.test/a.xml"]) == []
    cm.run(HEAD + ROW.format(s="ZEDBK", n="Zed Bank Limited", i="INE0ZED00011"), IND)
    assert _get("ZEDBK").industry == "Financial Services"
    assert feeds.due(["https://zed.test/a.xml"]) == ["https://zed.test/a.xml"]      # read again now it can match
    cm.run(HEAD + ROW.format(s="ZEDBK", n="Zed Bank Limited", i="INE0ZED00029"))      # after a split
    assert _get("ZEDBK").isin == "INE0ZED00029"
    cm.run(HEAD + ROW.format(s="ZEDFN", n="Zed Housing Finance Limited", i="INE0ZED00037"))
    assert kindex.sector_of(kindex.company_facts(["ZEDFN"]).at["ZEDFN", "industry"]) == "Financials"      # from its name


def test_a_failed_load_is_recorded_shown_and_retried(db, monkeypatch):
    def refuse(*a, **k):
        raise RuntimeError("403 Forbidden")
    monkeypatch.setattr(fetch, "get", refuse)
    with pytest.raises(RuntimeError):
        cm.ensure()
    row = coverage.feeds()[0]
    assert row["feed"] == "Company list" and not row["ok"] and "403 Forbidden" in row["note"]
    warn = coverage.warnings({"n": 50, "late": 50, "pct": 0, "conflicts": 0}, coverage.feeds()[:1], [], dt.date(2026, 12, 31))
    assert len(warn) == 1 and "no filing can be matched" in warn[0]
    monkeypatch.setattr(fetch, "get", lambda *a, **k: type("R", (), {"text": HEAD + ROW.format(s="Z", n="Z", i="INE0ZED00045")})())
    with pytest.raises(ValueError, match="only 1"):                                   # a stub page isn't a list
        cm.run()
    monkeypatch.setattr(cm, "count", lambda: 2300)
    assert cm.ensure() == 0


def test_bonds_and_trusts_are_not_companies():
    out = {"757GS2033", "755GJ31", "SGBJUN29II-GB", "PGINVIT-IV", "GOLD1", "SILVER", "EBBETF0431"}
    keep = {"20MICRONS", "3MINDIA", "360ONE", "63MOONS", "BAJAJ-AUTO", "ARE&M", "GOLDIAM", "SILVERTUC", "RAYMOND-BE", "IEX"}
    assert all(kindex.NOT_A_COMPANY.search(x) for x in out) and not any(kindex.NOT_A_COMPANY.search(x) for x in keep)
