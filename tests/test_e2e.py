"""End-to-end on sample data: agents -> DB -> site. Run: python -m pytest -q tests"""
import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["DATA_DIR"] = str(TMP)
os.environ["DATABASE_URL"] = f"sqlite:///{TMP / 'test.db'}"

from fastapi.testclient import TestClient  # noqa: E402
from invplat import settings  # noqa: E402
from invplat.db import BoardRole, Event, Filing, Financial, News, Person, Session, init_db  # noqa: E402
from invplat.agents import company_master, filings, fundamentals, news  # noqa: E402
from invplat.web.app import app  # noqa: E402

TODAY = dt.date.today()
D = lambda n: (TODAY + dt.timedelta(days=n))

NSE_CSV = """SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE
TCS,Tata Consultancy Services Limited,EQ,25-AUG-2004,1,1,INE467B01029,1
INFY,Infosys Limited,EQ,08-FEB-1995,5,1,INE009A01021,5
ACMEPOWER,Acme Precision Gears Limited,EQ,01-JAN-2010,10,1,INE000X01011,10
"""
ANNOUNCEMENTS = [
    {"symbol": "TCS", "sm_isin": "INE467B01029", "desc": "Board Meeting Intimation", "seq_id": "1",
     "an_dt": (TODAY - dt.timedelta(days=1)).strftime("%d-%b-%Y 18:02:11"),
     "attchmntText": f"Meeting of the Board on {D(5).strftime('%B %d, %Y')} to consider financial results",
     "attchmntFile": "https://example.com/tcs1.pdf"},
    {"symbol": "TCS", "sm_isin": "INE467B01029", "desc": "Analysts/Institutional Investor Meet/Con. Call Updates",
     "seq_id": "2", "an_dt": TODAY.strftime("%d-%b-%Y 09:10:00"),
     "attchmntText": f"Schedule of analyst meet on {D(3).strftime('%d/%m/%Y')}", "attchmntFile": None},
    {"symbol": "ACMEPOWER", "sm_isin": "INE000X01011", "desc": "Change in Directors/ Key Managerial Personnel/ Auditor",
     "seq_id": "3", "an_dt": TODAY.strftime("%d-%b-%Y 11:00:00"),
     "attchmntText": "Appointment of Mr. Rajesh Kumar Gupta (DIN: 01234567) as Chief Financial Officer of the Company",
     "attchmntFile": None},
    {"symbol": "ACMEPOWER", "sm_isin": "INE000X01011", "desc": "Change in Directors/ Key Managerial Personnel/ Auditor",
     "seq_id": "4", "an_dt": TODAY.strftime("%d-%b-%Y 11:05:00"),
     "attchmntText": "Resignation of Ms. Anita Rao as Company Secretary of the Company", "attchmntFile": None},
    {"symbol": "ACMEPOWER", "sm_isin": "INE000X01011", "desc": "Resignation", "seq_id": "5",
     "an_dt": TODAY.strftime("%d-%b-%Y 11:06:00"),
     "attchmntText": "Resignation of Mr. Vikram Shah as Independent Director", "attchmntFile": None},
]
RSS = f"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Infosys wins large deal from European bank</title><link>https://news.example/1</link><pubDate>{TODAY.strftime('%a, %d %b %Y')} 08:00:00 +0530</pubDate></item>
<item><title>Bank stocks rally as power sector shines</title><link>https://news.example/2</link><pubDate>{TODAY.strftime('%a, %d %b %Y')} 09:00:00 +0530</pubDate></item>
</channel></rss>"""
XBRL = """<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin">
<xbrli:context id="FY"><xbrli:entity><xbrli:identifier scheme="x">INE467B01029</xbrli:identifier></xbrli:entity>
<xbrli:period><xbrli:startDate>2025-04-01</xbrli:startDate><xbrli:endDate>2026-03-31</xbrli:endDate></xbrli:period></xbrli:context>
<in-bse-fin:Symbol contextRef="FY">TCS</in-bse-fin:Symbol>
<in-bse-fin:NatureOfReportStandaloneConsolidated contextRef="FY">Consolidated</in-bse-fin:NatureOfReportStandaloneConsolidated>
<in-bse-fin:RevenueFromOperations contextRef="FY" unitRef="INR" decimals="-5">2550000000000</in-bse-fin:RevenueFromOperations>
<in-bse-fin:ProfitLossForPeriod contextRef="FY" unitRef="INR" decimals="-5">485000000000</in-bse-fin:ProfitLossForPeriod>
</xbrli:xbrl>"""


def setup_module():
    init_db()
    assert company_master.run(NSE_CSV) == 3
    (settings.INBOX / "announcements_test.json").write_text(json.dumps(ANNOUNCEMENTS))
    filings.SOURCES[:] = [filings.InboxSource()]
    assert filings.run() == 5
    feed = TMP / "feed.xml"
    feed.write_text(RSS)
    assert news.run({"Test": str(feed)}) == 2
    (settings.INBOX / "xbrl").mkdir(exist_ok=True)
    (settings.INBOX / "xbrl" / "tcs.xml").write_text(XBRL)
    assert fundamentals.run_inbox() == 2


def test_agents_populated_db():
    with Session() as s:
        cats = {f.subject: f.category for f in s.query(Filing)}
        assert cats["Board Meeting Intimation"] == "board_meeting"
        assert cats["Analysts/Institutional Investor Meet/Con. Call Updates"] == "investor_meet"
        ev = {e.kind: e.event_date for e in s.query(Event)}
        assert ev["board_meeting"] == D(5) and ev["investor_meet"] == D(3)
        people = {p.name: p.din for p in s.query(Person)}
        assert people["Rajesh Kumar Gupta"] == "01234567" and "Anita Rao" in people
        roles = {(r.person.name, r.role, r.end_date is None) for r in s.query(BoardRole)}
        assert ("Rajesh Kumar Gupta", "CFO", True) in roles
        assert ("Anita Rao", "CS", False) in roles
        n = {x.url: x.symbols for x in s.query(News)}
        assert n["https://news.example/1"] == ["INFY"]
        assert n["https://news.example/2"] == []          # "power"/"bank" must not false-match
        rev = s.query(Financial).filter_by(line_item="sales").one()
        assert abs(rev.value - 255000) < 1e-6 and rev.period_type == "FY"


def _token(c, path):
    return re.search(r'name="token" value="([^"]+)"', c.get(path).text)[1]


def test_site_flow():
    c = TestClient(app)
    home = c.get("/")
    assert home.status_code == 200 and "Board Meeting Intimation" in home.text and "Infosys wins" in home.text
    assert "not registered with SEBI" in home.text
    teaser = c.get("/c/ACMEPOWER")
    assert "Sign up free to see the full dossier" in teaser.text and "key managerial personnel</h2>" not in teaser.text
    r = c.post("/signup", data={"email": "a@b.in", "password": "short", "consent_account": "yes",
                                "token": _token(c, "/signup")})
    assert "at least 10" in r.text
    r = c.post("/signup", data={"email": "kini@example.in", "password": "correct horse 42", "name": "Kini",
                                "consent_account": "yes", "token": _token(c, "/signup")}, follow_redirects=True)
    assert "Your account" in r.text
    full = c.get("/c/ACMEPOWER").text
    assert "Rajesh Kumar Gupta" in full and "Governance signals" in full and "2 director/KMP resignation" in full
    tcs = c.get("/c/TCS").text
    assert "FY26" in tcs and "2,55,000" not in tcs and "255,000" in tcs
    c.post("/watch/INE467B01029", data={"token": _token(c, "/c/TCS")})
    cal = c.get("/calendar?mine=1").text
    assert "TCS" in cal and "ACMEPOWER" not in cal
    data = c.get("/account/export").json()
    assert data["watchlist"] == ["INE467B01029"] and data["consents"][0]["purpose"] == "account"
    assert c.post("/signup", data={"email": "x@y.in", "password": "x" * 12}).status_code == 400   # CSRF
    r = c.post("/account/delete", data={"password": "wrong password", "token": _token(c, "/account")},
               follow_redirects=False)
    assert r.status_code == 400                                     # deletion needs the password
    r = c.post("/account/delete", data={"password": "correct horse 42", "token": _token(c, "/account")},
               follow_redirects=False)
    assert r.status_code == 303
    assert c.post("/login", data={"email": "kini@example.in", "password": "correct horse 42",
                                  "token": _token(c, "/login")}).text.count("incorrect") == 1


def test_no_advice_language_in_templates():
    banned = re.compile(r"\b(buy|sell|target price|undervalued|multibagger|top picks?|recommended stocks?|"
                        r"guaranteed|best investment)\b", re.I)
    allowed = {"to buy, sell or hold", "sell your data"}   # disclaimer + privacy notice
    for p in (Path(__file__).parent.parent / "invplat/web/templates").glob("*.html"):
        text = p.read_text()
        for a in allowed:
            text = text.replace(a, "")
        assert not banned.search(text), f"{p.name}: {banned.search(text)[0]}"
