"""Prediction engine v2: no look-ahead in features, sane calibrated outputs and ranges."""
import warnings

import numpy as np
import pandas as pd

from research_private.agent import synthetic_prices
from research_private.predict import v2

warnings.filterwarnings("ignore")


def test_features_have_no_lookahead():
    prices, bench = synthetic_prices(n_sym=4, days=700, seed=5)
    full = v2.build(prices, bench, horizons=(5,))
    cut = {s: p.iloc[:-60] for s, p in prices.items()}
    part = v2.build(cut, bench.iloc[:-60], horizons=(5,))
    cols = [c for c in v2.feature_cols(full) if c in part.columns]
    d = part.date.max() - pd.Timedelta(days=10)
    a = full[full.date == d].set_index("symbol")[cols].sort_index()
    b = part[part.date == d].set_index("symbol")[cols].sort_index()
    pd.testing.assert_frame_equal(a, b, check_exact=False, rtol=1e-9)   # adding future data changes nothing


def test_run_outputs_calibrated_probabilities_and_ranges():
    prices, bench = synthetic_prices(n_sym=12, days=900, seed=11)
    res = v2.run(prices, bench, horizons=(5, 20))
    p = res["predictions"]
    for h in (5, 20):
        assert p[f"p_up_{h}d"].between(0, 1).all()
        assert np.allclose(p[f"p_up_{h}d"] + p[f"p_down_{h}d"], 1)
        assert (p[f"low_pct_{h}d"] <= p[f"exp_pct_{h}d"] + 1e-9).all()
        assert (p[f"high_pct_{h}d"] >= p[f"exp_pct_{h}d"] - 1e-9).all()
        m = res["models"][h]
        assert not m.metrics.empty and {"auc", "brier", "brier_base", "coverage80"} <= set(m.metrics.columns)
        assert 1.0 <= m.widen <= 3.0
    # on near-random synthetic prices there must be no fake edge (a leak would show up here)
    assert res["models"][20].metrics.auc.mean() < 0.62
