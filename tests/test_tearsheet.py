"""tests/test_tearsheet.py — conversion equity → rendements (helper pur).

On teste la fonction pure `_to_returns` (rapide, déterministe). La génération
quantstats elle-même (lente, matplotlib) est vérifiée manuellement, pas en CI.
"""

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

import tearsheet


def test_to_returns_basic():
    idx = pd.date_range("2020-01-01", periods=4, freq="D")
    eq = pd.Series([100.0, 110.0, 99.0, 99.0], index=idx)
    r = tearsheet._to_returns(eq)
    assert [round(x, 4) for x in r] == [0.1, -0.1, 0.0]
    assert r.index.tz is None                          # index tz-naïf


def test_to_returns_strips_tz_and_sorts():
    idx = pd.to_datetime(["2020-01-03", "2020-01-01", "2020-01-02"]).tz_localize("UTC")
    eq = pd.Series([102.0, 100.0, 101.0], index=idx)
    r = tearsheet._to_returns(eq)
    assert r.index.tz is None                          # tz retiré
    assert list(r.index) == [pd.Timestamp("2020-01-02"),
                             pd.Timestamp("2020-01-03")]  # trié + 1re ligne (NaN) retirée
    assert round(r.iloc[0], 6) == 0.01                 # 101/100 - 1
