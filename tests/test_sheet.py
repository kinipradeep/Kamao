"""Fundamentals workbook: export, checks, upload, and the plugin that fills it in."""
import datetime as dt
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook
from research_private import coverage, exchange_fundamentals, figures, ir_reader, kindex, sheet

ROOT = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 12, 31)
GOOD = {"symbol": "ACME", "type": "Company", "basis": "Consolidated", "year_end": dt.datetime(2026, 3, 31), "sales": 1000, "pbt": 200,
        "interest": 10, "tax": 50, "net_profit": 150, "total_equity": 800, "total_liabilities": 400, "total_assets": 1200,
        "borrowings_noncurrent": 60, "borrowings_current": 40, "cfo": 180, "cfi": -100, "cff": -60, "net_cash_change": 20,
        "prev_net_profit": 120, "prev_total_equity": 700, "accounts_url": "https://acme.example/fy26.pdf",
        "quarter_end": "30-09-2026", "promoter": 55, "public": 45, "pledged": 0, "holding_url": "https://acme.example/shp.pdf"}


def test_a_complete_row_passes():
    c = figures.check(GOOD, TODAY)
    assert not c["problems"] and c["accounts"]["items"]["cfo"] == 180 and c["holding"]["pledged"] == 0


@pytest.mark.parametrize("change, reason", [
    ({"net_profit": 170}, "profit doesn't add up"), ({"total_assets": 1300}, "balance sheet doesn't add up"),
    ({"cfo": 400}, "cash flow doesn't add up"), ({"pledged": None}, "Pledge is blank"), ({"promoter": 20}, "about 100"),
    ({"accounts_url": "http://acme.example/x"}, "https"), ({"accounts_url": "javascript:alert(1)"}, "https"),
    ({"year_end": dt.date(2024, 3, 31)}, "18 months"), ({"year_end": dt.date(2027, 3, 31)}, "18 months"),
    ({"quarter_end": dt.date(2026, 3, 31)}, "200 days"), ({"interest": None}, "Interest is blank"),
    ({"borrowings_current": None}, "Borrowings are blank"), ({"borrowings_current": 900}, "more than total liabilities"),
    ({"basis": ""}, "Basis"), ({"tax": "n/a"}, "can't read"), ({"pledged": 140}, "between 0 and 100"),
    ({"prev_net_profit": None}, "two years"), ({"sales": float("nan")}, "can't read"), ({"symbol": "<b>"}, "not an NSE symbol")])
def test_bad_rows_say_why(change, reason):
    c = figures.check({**GOOD, **change}, TODAY)
    assert any(reason in p for p in c["problems"]), c["problems"]


def test_blank_is_never_zero():
    rows = lambda ch: [(dt.date(2026, 3, 31), "FY", True, k, v) for k, v in figures.check({**GOOD, **ch}, TODAY)["accounts"]["items"].items()]
    assert exchange_fundamentals.ratios(rows({}))["debt_to_equity"] == 0.12 and exchange_fundamentals.ratios(rows({}))["roce"] == 23.33
    no_debt = exchange_fundamentals.ratios(rows({"borrowings_current": None}))
    assert "debt_to_equity" not in no_debt and "roce" not in no_debt and no_debt["roe"] == 18.75
    assert "roce" not in exchange_fundamentals.ratios(rows({"interest": None}))
    lender = figures.check({**GOOD, "type": "Lender", "interest": None, "borrowings_noncurrent": None, "borrowings_current": None,
                            "cfo": None}, TODAY)
    assert not lender["problems"]


@pytest.fixture
def app_data(monkeypatch):
    from research_private.kite.store import SheetFigure, Session, init_db
    init_db()
    nse: dict = {}
    monkeypatch.setattr(exchange_fundamentals, "_exchange_rows", lambda s, y: nse)
    monkeypatch.setattr(ir_reader, "rows", lambda s: {})
    monkeypatch.setattr(ir_reader, "holdings", lambda s: {})
    monkeypatch.setattr(coverage, "focus", lambda n: ["ACME", "GAPCO"])
    monkeypatch.setattr(sheet, "_names", lambda s: {"ACME": ("=Acme Ltd", "INE000A01010"), "GAPCO": ("Gap Co", "INE000B01018")})
    monkeypatch.setattr(sheet, "_market_caps", lambda s: {"ACME": 9000.0})
    yield nse
    with Session() as s:
        s.query(SheetFigure).delete()
        s.commit()


def fill(data: bytes, **rows) -> bytes:
    wb = load_workbook(io.BytesIO(data))
    ws, col = wb[figures.SHEET], {k: i for i, (_, k, _w) in enumerate(figures.COLUMNS, 1)}
    for r in range(2, ws.max_row + 1):
        for k, v in rows.get(ws.cell(r, 1).value, {}).items():
            ws.cell(r, col[k], v)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_export_fill_upload_round_trip(app_data):
    blank = sheet.export()
    ws = load_workbook(io.BytesIO(blank))[figures.SHEET]
    assert [ws.cell(r, 1).value for r in (2, 3)] == ["ACME", "GAPCO"] and ws["B2"].data_type == "s" and "ROE" in ws["F2"].value
    white = {k: v for k, v in GOOD.items() if k not in ("symbol", "type")}
    out = sheet.load(fill(blank, ACME=white))
    assert (out["saved"], out["ready"], out["empty"], out["problems"]) == (1, 1, 1, [])
    today = dt.date.today()
    if today > dt.date(2027, 3, 1):
        pytest.skip("sample dates have aged out")
    f = kindex.load_fundamentals(["ACME"], TODAY)["ACME"]
    assert f["sources"] == "spreadsheet" and f["roe"] == 20.0 and f["profit_years"] == 2 and f["pledge_source"] == "spreadsheet"
    import pandas as pd
    assert kindex.fundamental_gate(["ACME"], {"ACME": f}, pd.Series({"ACME": "IT"}), kindex.cfg())["ACME"][0] == "pass"
    assert [r["symbol"] for r in sheet.needed()] == ["GAPCO"]                 # the next export only asks for what's left
    end, before = dt.date(2026, 3, 31), dt.date(2025, 3, 31)
    app_data["ACME"] = [(before, "FY", True, "net_profit", 100.0)]           # restated last year: the filing wins, no clash
    assert "conflict" not in exchange_fundamentals.for_symbols(["ACME"])["ACME"]
    app_data["ACME"] = [(end, "FY", True, "net_profit", 90.0)]
    assert "your spreadsheet" in exchange_fundamentals.for_symbols(["ACME"])["ACME"]["conflict"]
    assert sheet.remove("ACME") == 2 and not sheet.uploaded()


def test_wrong_unit_duplicates_and_strangers_are_refused(app_data):
    lakh = {k: v * 100 if isinstance(v, (int, float)) and k not in ("promoter", "public", "pledged") else v for k, v in GOOD.items()}
    buf = io.BytesIO()
    figures.write([lakh, {**GOOD, "symbol": "GAPCO"}, {**GOOD, "symbol": "GAPCO"}, {**GOOD, "symbol": "NOBODY"}], buf)
    out = sheet.load(buf.getvalue())
    why = {s: " ".join(w) for s, w in out["problems"]}
    assert "check the unit" in why["ACME"] and "more than once" in why["GAPCO"] and "not a company" in why["NOBODY"]
    assert not sheet.rows(["ACME", "GAPCO", "NOBODY"])
    with pytest.raises(ValueError, match="Excel"):
        sheet.load(b"not a workbook")


def test_plugin_carries_the_same_checks_and_runs_alone(tmp_path):
    plug = ROOT / "plugin/kamao-fundamentals"
    copy = plug / "skills/collect-fundamentals/scripts/figures.py"
    assert copy.read_text() == (ROOT / "research_private/figures.py").read_text()
    assert json.loads((plug / ".claude-plugin/plugin.json").read_text())["name"] == "kamao-fundamentals"
    figures.write([{**GOOD, "net_profit": 170}, {"symbol": "EMPTY"}], tmp_path / "x.xlsx")
    r = subprocess.run([sys.executable, str(copy), str(tmp_path / "x.xlsx")], capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0 and "ACME: partly usable" in r.stdout and "1 still empty" in r.stdout


def test_pages_need_the_admin_and_a_token(app_data, monkeypatch):
    from fastapi.testclient import TestClient
    from research_private.kite.server import app
    c = TestClient(app)
    assert c.get("/coverage/export", follow_redirects=False).status_code in (302, 303, 401, 403)
    assert c.post("/coverage/upload", follow_redirects=False).status_code in (302, 303, 400, 401, 403)


def test_accounts_without_shareholding_are_not_called_ready():
    c = figures.check({**GOOD, "quarter_end": None, "promoter": None, "public": None, "pledged": None}, TODAY)
    assert c["accounts"] and "Shareholding is still blank" in c["problems"][0]
