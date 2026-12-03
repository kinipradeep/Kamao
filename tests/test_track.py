"""Learning from every pick: outcomes from real candles (target / stop / time), per-list and per-setup track
record, setup weights, and the live status shown next to each pick."""
import datetime as dt

import pandas as pd
import pytest

from research_private import bot, recommend, track
from research_private.kite.store import ArmState, Session, TradeIdea, init_db

D0 = dt.date.today() - dt.timedelta(days=30)


def candles(rows):
    """rows: list of (date, high, low, close)."""
    return pd.DataFrame({"date": [pd.Timestamp(d) for d, *_ in rows], "open": [c for *_, c in rows],
                         "high": [h for _, h, _, _ in rows], "low": [l for _, _, l, _ in rows],
                         "close": [c for *_, c in rows], "volume": 1e6})


def pick(sym, horizon, entry, stop, target, hold, setups):
    return {"symbol": sym, "horizon": horizon, "score": 60.0, "close": entry, "entry": entry, "stop": stop,
            "target": target, "rr": 2.0, "hold_days": hold, "qty": 5, "p_up": None, "exp_pct": None,
            "setups": setups, "reasons": ["test"], "flags": [], "facts": {}, "llm": {}}


@pytest.fixture
def scored():
    init_db()
    with Session() as s:                                  # isolate from other test files' ideas
        s.query(TradeIdea).filter(TradeIdea.symbol.like("TRK%")).delete(synchronize_session=False)
        s.query(ArmState).filter(ArmState.arm.like("%:trk_%")).delete(synchronize_session=False)
        s.commit()
    recommend.save(D0, {
        "short": [pick("TRKWIN", "short", 100, 95, 110, 10, ["trk_breakout"]),
                  pick("TRKLOSS", "short", 100, 95, 110, 10, ["trk_breakout"])],
        "intraday": [pick("TRKDAY", "intraday", 50, 49.25, 51.5, 0, ["trk_gap"])],
        "btst": [pick("TRKBTST", "btst", 200, 194, 209, 1, ["trk_close"])]})
    d1, d2 = D0 + dt.timedelta(days=1), D0 + dt.timedelta(days=2)
    prices = {
        "TRKWIN": candles([(D0, 101, 99, 100), (d1, 104, 99, 103), (d2, 111, 102, 110)]),     # target on day 2
        "TRKLOSS": candles([(D0, 101, 99, 100), (d1, 101, 94, 95)]),                         # stop on day 1
        "TRKDAY": candles([(D0, 51.8, 49.6, 51.2)]),                                         # target same day
        "TRKBTST": candles([(D0, 201, 199, 200), (d1, 204, 198, 203)]),                      # neither: sell next day
    }
    out = track.score_open(use_llm=False, prices=prices)
    return out


def test_every_pick_is_scored_against_real_prices(scored):
    assert scored["closed"] >= 4
    with Session() as s:
        res = {i.symbol: (i.outcome, round(i.ret * 100, 2), i.status) for i in
               s.query(TradeIdea).filter(TradeIdea.symbol.like("TRK%"))}
    assert res["TRKWIN"][:2] == ("target", 10.0) and res["TRKLOSS"][:2] == ("stop", -5.0)
    assert res["TRKDAY"][:2] == ("target", 3.0) and res["TRKBTST"][:2] == ("time", 1.5)
    assert all(st == "skipped" for *_, st in res.values())              # not traded, still learned from


def test_track_record_and_setup_learning(scored):
    rec = track.record()
    short = rec["lists"]["short"]
    assert short["closed"] >= 2 and short["target"] >= 1 and short["stop"] >= 1
    setups = {(x["horizon"], x["setup"]): x for x in rec["setups"]}
    br = setups[("short", "trk_breakout")]
    assert br["closed"] == 2 and br["win_rate"] == 0.5 and br["avg_ret_pct"] == pytest.approx(2.5)
    assert setups[("intraday", "trk_gap")]["target"] == 1 and setups[("btst", "trk_close")]["time"] == 1
    assert {x["symbol"] for x in rec["recent"]} >= {"TRKWIN", "TRKLOSS", "TRKDAY", "TRKBTST"}
    w = bot.arm_weights()
    assert w["intraday:trk_gap"] > 1                                     # a win raises the setup's weight
    assert w["btst:trk_close"] > 1                                       # +1.5% on 3% risk = +0.5R, still a win
    assert w["scan:trk_breakout"] != 1.0                                 # +2R and -1R both counted


def test_live_status_next_to_each_pick(scored, monkeypatch):
    _, lists = recommend.latest()
    with Session() as s:
        from research_private.kite.store import Recommendation
        rows = s.query(Recommendation).filter_by(run_on=D0).all()
    st = track.open_status(rows)
    states = {r.symbol: st[r.idea_id]["state"] for r in rows if r.idea_id in st}
    assert states["TRKWIN"] == "target" and states["TRKLOSS"] == "stop"
