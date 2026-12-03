"""Fundamentals from real NSE XBRL filings (Infosys): the quarterly Integrated Filing and a trimmed copy of the
annual-report XBRL, both in tests/fixtures. The feeds are faked; nothing hits NSE."""
import datetime as dt
from pathlib import Path

import pytest

from invplat import fetch
from invplat.agents import fundamentals as fx
from invplat.db import Company, Financial, Session, init_db

FIX = Path(__file__).parent / "fixtures"
IF_NAME = "INTEGRATED_FILING_INDAS_1745058_23102026082117_WEB.xml"
AR_NAME = "AR_XBRL_INFY_12012026193157.xml"
IF_URL = f"https://nsearchives.nseindia.com/corporate/xbrl/{IF_NAME}"
AR_URL = f"https://nsearchives.nseindia.com/corporate/xbrl/{AR_NAME}"


def by(parsed, end, ptype):
    return next(p["items"] for p in parsed["periods"] if p["period_end"] == end and p["period_type"] == ptype)


def test_integrated_filing_quarter_half_year_balance_sheet_and_cash_flow():
    p = fx.parse_xbrl((FIX / IF_NAME).read_bytes(), IF_NAME)     # saved from a browser: text banner before the XML
    assert (p["symbol"], p["scrip"], p["isin"], p["consolidated"]) == ("INFY", "500209", "INE009A01021", True)
    end = dt.date(2026, 9, 30)
    q, h = by(p, end, "Q"), by(p, end, "H")
    assert q["sales"] == pytest.approx(49244.0) and q["net_profit"] == pytest.approx(7838.0)
    assert q["eps_basic"] == pytest.approx(19.32) and q["net_profit_owners"] == pytest.approx(7823.0)
    assert h["sales"] == pytest.approx(97454.0) and h["cfo"] == pytest.approx(18958.0) and h["capex"] == pytest.approx(1585.0)
    assert h["total_assets"] == pytest.approx(163480.0) and h["total_equity"] == pytest.approx(99543.0)   # balance sheet at 30 Sep
    assert h["borrowings_current"] == 0 and h["current_liabilities"] == pytest.approx(53581.0)
    assert "other_expenses" not in q                                     # per-line breakdowns (dimensions) skipped


def test_annual_report_xbrl_by_cin_with_symbol_from_file_name():
    p = fx.parse_xbrl((FIX / AR_NAME).read_bytes(), AR_NAME)
    assert p["symbol"] == "INFY" and p["cin"] == "L85110KA1981PLC013115" and p["isin"] is None and not p["consolidated"]
    fy25, fy24 = by(p, dt.date(2025, 3, 31), "FY"), by(p, dt.date(2024, 3, 31), "FY")
    assert fy25["sales"] == pytest.approx(136592.0) and fy24["sales"] == pytest.approx(128933.0)
    assert fy25["net_profit"] == pytest.approx(25568.0) and fy25["eps_basic"] == pytest.approx(61.58)
    assert fy25["total_assets"] == pytest.approx(124936.0) and fy25["cfo"] == pytest.approx(29409.0)   # dates had line breaks
    assert fy25["current_assets"] == pytest.approx(77168.0)


FEED = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>NSE News - Latest INTEGRATED_FILING_FINANCIALS</title>
<item><title>Infosys Limited</title><link>{IF_URL}</link><description>Integrated Filing- Financials|Original|</description><pubDate>23-Oct-2026 08:21:17</pubDate></item>
<item><title>Evil</title><link>https://evil.example/x.xml</link><description>x</description><pubDate/></item>
</channel></rss>"""
AR_FEED = f"""<rss><channel><item><title>Infosys Limited</title><link>{AR_URL}</link><description>AS ON DATE : 12-JAN-26</description><pubDate/></item></channel></rss>"""


class Resp:
    def __init__(self, content):
        self.content = content


def test_feeds_store_new_filings_once_and_only_from_exchange_hosts(monkeypatch):
    init_db()
    with Session() as s:
        if not s.get(Company, "INE009A01021"):
            s.add(Company(isin="INE009A01021", name="Infosys Limited", nse_symbol="INFY", bse_code="500209"))
        s.query(Financial).filter_by(isin="INE009A01021").delete()
        s.commit()
    calls = []
    files = {"rss1": FEED.encode(), "rss2": AR_FEED.encode(), IF_URL: (FIX / IF_NAME).read_bytes(),
             AR_URL: (FIX / AR_NAME).read_bytes()}

    def fake_get(url, **kw):
        calls.append(url)
        if url not in files:
            raise AssertionError(f"unexpected fetch {url}")
        return Resp(files[url])

    monkeypatch.setattr(fetch, "get", fake_get)
    n = fx.run_feeds({"results": "rss1", "annual": "rss2"})
    assert n > 60 and "https://evil.example/x.xml" not in calls
    with Session() as s:
        rows = s.query(Financial).filter_by(isin="INE009A01021").all()
        q = {r.line_item: r for r in rows if r.period_type == "Q" and r.consolidated}
        assert q["sales"].value == pytest.approx(49244.0) and q["sales"].source_url == IF_URL
        assert any(r.period_type == "FY" and not r.consolidated and r.line_item == "cfo" for r in rows)   # annual report
    calls.clear()
    assert fx.run_feeds({"results": "rss1", "annual": "rss2"}) == 0 and calls == ["rss1", "rss2"]    # nothing fetched twice


def test_exchange_ratios_feed_the_fundamental_score():
    from research_private import exchange_fundamentals as ef
    from research_private.review import fundamental_from_capture, merged_fundamentals
    D = dt.date
    rows = []
    for end, items in ((D(2025, 3, 31), dict(sales=1000, net_profit=150, total_equity=900, pbt=200, interest=10,
                                               borrowings_noncurrent=100, cfo=180, current_assets=500, current_liabilities=250)),
                       (D(2024, 3, 31), dict(sales=900, net_profit=120, total_equity=700))):
        rows += [(end, "FY", True, k, float(v)) for k, v in items.items()]
    rows += [(D(2026, 9, 30), "Q", True, "net_profit", 50.0), (D(2025, 9, 30), "Q", True, "net_profit", 40.0),
             (D(2026, 9, 30), "Q", True, "sales", 300.0), (D(2025, 9, 30), "Q", True, "sales", 260.0),
             (D(2026, 9, 30), "Q", False, "net_profit", 999.0)]          # standalone ignored when consolidated exists
    r = ef.ratios(rows)
    assert r["roe"] == pytest.approx(150 / 800 * 100, abs=0.01) and r["debt_to_equity"] == pytest.approx(100 / 900, abs=0.01)
    assert r["roce"] == pytest.approx(210 / 1000 * 100, abs=0.01) and r["cfo_to_profit"] == pytest.approx(1.2)
    assert r["profit_growth_1y"] == pytest.approx(25.0) and r["q_profit_yoy"] == pytest.approx(25.0)
    assert r["current_ratio"] == pytest.approx(2.0) and r["results_date"] == "2026-09-30"
    score, why = fundamental_from_capture(merged_fundamentals({"pe": 25, "promoter_holding": 60}, r))
    assert score is not None and score > 80 and why == ["strong fundamentals"]
    assert fundamental_from_capture(merged_fundamentals({}, {}))[0] is None
    # end to end from the stored filings of the feed test
    got = ef.for_symbols(["INFY"])
    assert got["INFY"]["consolidated"] is True and "results_date" in got["INFY"]
