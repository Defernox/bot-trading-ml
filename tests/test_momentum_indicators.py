"""Tests indicateurs momentum/ — exactitude sur séries de référence."""

import numpy as np
import pandas as pd
import pytest

from momentum import indicators as ind


@pytest.fixture
def close():
    idx = pd.bdate_range("2024-01-01", periods=60)
    return pd.Series(np.linspace(100, 130, 60), index=idx)


def test_sma_exact(close):
    s = ind.sma(close, 5)
    assert np.isnan(s.iloc[3])
    assert s.iloc[4] == pytest.approx(close.iloc[:5].mean())
    assert s.iloc[-1] == pytest.approx(close.iloc[-5:].mean())


def test_ema_converges_to_constant():
    c = pd.Series([50.0] * 100)
    e = ind.ema(c, 10)
    assert e.iloc[-1] == pytest.approx(50.0)


def test_rsi_bounds_and_direction():
    up = pd.Series(np.linspace(100, 200, 50))
    down = pd.Series(np.linspace(200, 100, 50))
    assert ind.rsi(up, 14).iloc[-1] > 90      # hausse continue → RSI ~100
    assert ind.rsi(down, 14).iloc[-1] < 10    # baisse continue → RSI ~0
    mixed = pd.Series(100 + np.sin(np.arange(100)) * 5)
    r = ind.rsi(mixed, 14).dropna()
    assert ((r >= 0) & (r <= 100)).all()


def test_atr_constant_range():
    # Range fixe de 2 chaque jour, pas de gaps → ATR converge vers 2
    n = 200
    close = pd.Series([100.0] * n)
    high = close + 1
    low = close - 1
    a = ind.atr(high, low, close, 14)
    assert a.iloc[-1] == pytest.approx(2.0, rel=1e-3)


def test_rolling_high(close):
    rh = ind.rolling_high(close, 10)
    assert rh.iloc[-1] == pytest.approx(close.iloc[-10:].max())


def test_relative_volume_excludes_today():
    vol = pd.Series([100.0] * 30)
    vol.iloc[-1] = 300.0
    rv = ind.relative_volume(vol, 20)
    assert rv.iloc[-1] == pytest.approx(3.0)  # moyenne 20j SANS le jour courant


def test_perf():
    c = pd.Series([100.0, 110.0, 121.0])
    assert ind.perf(c, 1).iloc[-1] == pytest.approx(0.10)
    assert ind.perf(c, 2).iloc[-1] == pytest.approx(0.21)


def test_macd_hist_sign():
    up = pd.Series(np.linspace(100, 200, 100))
    m = ind.macd(up)
    assert m["macd"].iloc[-1] > 0


def test_enrich_columns():
    from momentum.cfg import load_config
    cfg = load_config()
    idx = pd.bdate_range("2022-01-01", periods=400)
    rng = np.random.default_rng(1)
    c = pd.Series(100 * np.cumprod(1 + rng.normal(0.0005, 0.01, 400)), index=idx)
    df = pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99,
                       "Close": c, "Volume": 1e6}, index=idx)
    out = ind.enrich(df, cfg)
    for col in ("sma200", "ema20", "ema50", "rsi14", "atr14", "atr22", "adx14",
                "macd_hist", "high55", "high52w", "rel_vol", "mom_score", "atr_pct"):
        assert col in out.columns
        assert pd.notna(out[col].iloc[-1]), col
    # high55 est calculé sur J-1 (anti look-ahead) : un plus haut absolu du jour
    # ne doit PAS être inclus dans son propre seuil de breakout
    assert out["high55"].iloc[-1] == pytest.approx(
        out["Close"].iloc[-56:-1].max())
