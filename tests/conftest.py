"""Shared test environment for the private research modules (set before anything imports them)."""
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

_TMP = Path(tempfile.mkdtemp())
os.environ.update(PRIVATE_DATA_DIR=str(_TMP), PRIVATE_DATABASE_URL=f"sqlite:///{_TMP / 'p.db'}",
                  KITE_API_KEY="k", KITE_API_SECRET="s", KITE_TOKEN_KEY=Fernet.generate_key().decode(),
                  KAMAO_TESTING="1", PRIVATE_SECRET_KEY="t" * 40)
# Public-site DB: a throwaway default, so a single test file never writes to the repo's data/dev.db
# (test_e2e / test_security still choose their own).
os.environ.setdefault("DATA_DIR", str(_TMP / "public"))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP / 'public.db'}")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_fill_wait(monkeypatch):
    """Manual confirms poll the broker for a few seconds for the fill; the fakes answer at once."""
    from research_private import trading
    monkeypatch.setattr(trading, "FILL_WAIT_S", 0.0)


@pytest.fixture(autouse=True)
def _published_brokerage(monkeypatch):
    """Most tests check mechanics on Zerodha's published rule; tests of the per-order setting clear these."""
    monkeypatch.setenv("BROKERAGE_MIS_PER_ORDER", "zerodha")
    monkeypatch.setenv("BROKERAGE_BTST_PER_ORDER", "zerodha")


@pytest.fixture(autouse=True)
def _measured_risk(request, monkeypatch):
    """Most tests have no candles, and real money isn't used on a stock whose risk can't be measured. They get calm,
    unrelated stocks; test_riskdesk.py uses the real model."""
    if request.module.__name__.endswith("test_riskdesk"):
        return
    import pandas as pd
    from research_private import riskdesk

    def calm(symbols, today=None):
        names = sorted(set(symbols))
        corr = pd.DataFrame([[float(a == b) for a in names] for b in names], names, names)
        return riskdesk.Model(pd.Series(0.005, index=names), corr, pd.DataFrame())
    monkeypatch.setattr(riskdesk, "load", calm)
