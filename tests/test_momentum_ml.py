"""Tests module ML v2 — labellisation triple barrière et split temporel."""

import numpy as np
import pandas as pd
import pytest

from momentum.cfg import load_config, set_
from momentum.ml.dataset import triple_barrier
from momentum.ml.model import temporal_split


@pytest.fixture
def cfg():
    c = load_config()
    for k, v in {"exits.stop_atr_mult": 2.0, "exits.partial_r": 2.0,
                 "exits.time_stop_days": 45,
                 "ml_filter.train_end": "2021-12-31",
                 "ml_filter.val_end": "2023-12-31",
                 "ml_filter.purge_days": 65}.items():
        c = set_(c, k, v)
    return c


def _df(prices: list[float], atr=5.0):
    """OHLC plat construit autour d'une série de clôtures (range ±1)."""
    idx = pd.bdate_range("2024-01-01", periods=len(prices))
    s = pd.Series(prices, index=idx, dtype=float)
    return pd.DataFrame({"Open": s, "High": s + 1, "Low": s - 1,
                         "Close": s, "atr14": atr}, index=idx)


def test_triple_barrier_win(cfg):
    # entrée ~100 (open J+1), R = 2×5 = 10 → up 120, down 90. Monte direct à 125.
    prices = [100.0] * 10 + [100, 105, 112, 118, 125] + [125.0] * 50
    df = _df(prices)
    label, r = triple_barrier(df, df.index[9], cfg)
    assert label == 1 and r == pytest.approx(2.0)


def test_triple_barrier_loss(cfg):
    # Descend à 85 sans jamais toucher 120 → perte (-1R)
    prices = [100.0] * 10 + [98, 95, 91, 88, 85] + [85.0] * 50
    df = _df(prices)
    label, r = triple_barrier(df, df.index[9], cfg)
    assert label == 0 and r == pytest.approx(-1.0)


def test_triple_barrier_timeout(cfg):
    # Entrée 100 (open J+1) puis stagne à 105 : ni +2R ni −1R en 45 j
    # → label 0, R réalisé ≈ +0.5
    prices = [100.0] * 10 + [100.0] + [105.0] * 60
    df = _df(prices)
    label, r = triple_barrier(df, df.index[9], cfg)
    assert label == 0
    assert 0.0 < r < 1.0


def test_triple_barrier_no_future(cfg):
    prices = [100.0] * 12
    df = _df(prices)
    assert triple_barrier(df, df.index[-2], cfg) is None


def test_temporal_split_no_overlap(cfg):
    dates = pd.date_range("2018-01-01", "2025-06-01", freq="3D")
    df = pd.DataFrame({"date": dates, "label": np.random.default_rng(0)
                       .integers(0, 2, len(dates))})
    train, val, test = temporal_split(df, cfg)
    # purge : aucune date de train à moins de 65 j de la fin du split
    assert train["date"].max() <= pd.Timestamp("2021-12-31") - pd.Timedelta(days=65)
    assert val["date"].min() > pd.Timestamp("2021-12-31")
    assert val["date"].max() <= pd.Timestamp("2023-12-31") - pd.Timedelta(days=65)
    assert test["date"].min() > pd.Timestamp("2023-12-31")
    # partition propre (avec les zones purgées en moins)
    assert len(train) + len(val) + len(test) <= len(df)
