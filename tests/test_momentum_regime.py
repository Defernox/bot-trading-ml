"""Tests filtre de régime — classification brute et hystérésis."""

import pandas as pd
import pytest

from momentum.cfg import load_config
from momentum.regime import BULL, NEUTRE, RISK_OFF, compute_regime_series, raw_regime


@pytest.fixture
def cfg():
    return load_config()


def test_raw_bull(cfg):
    assert raw_regime(close=110, sma50=105, sma200=100, vix=15, cfg=cfg) == BULL


def test_raw_neutre_vix(cfg):
    # Close > SMA200 mais VIX dans la bande NEUTRE [vix_bull_max=22, vix_riskoff=23)
    assert raw_regime(110, 105, 100, 22.5, cfg) == NEUTRE


def test_raw_neutre_sma(cfg):
    # Close > SMA200 mais SMA50 < SMA200
    assert raw_regime(110, 95, 100, 15, cfg) == NEUTRE


def test_raw_riskoff_below_sma200(cfg):
    assert raw_regime(95, 105, 100, 15, cfg) == RISK_OFF


def test_raw_riskoff_vix(cfg):
    assert raw_regime(110, 105, 100, 30, cfg) == RISK_OFF


def test_raw_nan_is_riskoff(cfg):
    assert raw_regime(float("nan"), 105, 100, 15, cfg) == RISK_OFF


def _series(closes, vixes):
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    return pd.Series(closes, index=idx), pd.Series(vixes, index=idx)


def test_hysteresis_blocks_short_spikes(cfg):
    """Un pic VIX de 2 jours ne doit PAS faire basculer le régime (hystérésis 3 j)."""
    n = 260
    closes = list(range(100, 100 + n))          # tendance haussière
    vixes = [15.0] * n
    vixes[230] = vixes[231] = 35.0              # spike 2 jours seulement
    close_s, vix_s = _series(closes, vixes)
    out = compute_regime_series(close_s, vix_s, cfg)
    # une fois la SMA200 disponible et BULL confirmé, le spike de 2 j est ignoré
    assert out["regime"].iloc[235] == BULL
    assert out["raw"].iloc[230] == RISK_OFF      # le brut, lui, voit le spike


def test_hysteresis_confirms_after_3_days(cfg):
    """3 clôtures consécutives en RISK_OFF → changement confirmé."""
    n = 260
    closes = list(range(100, 100 + n))
    vixes = [15.0] * n
    for i in range(230, 240):                    # stress durable
        vixes[i] = 35.0
    close_s, vix_s = _series(closes, vixes)
    out = compute_regime_series(close_s, vix_s, cfg)
    assert out["regime"].iloc[230] == BULL       # jour 1 du spike : pas encore
    assert out["regime"].iloc[233] == RISK_OFF   # confirmé après 3 clôtures


def test_exposure_caps(cfg):
    n = 260
    closes = list(range(100, 100 + n))
    close_s, vix_s = _series(closes, [15.0] * n)
    out = compute_regime_series(close_s, vix_s, cfg)
    assert out[out["regime"] == BULL]["exposure_cap"].iloc[-1] == 0.80
    assert out[out["regime"] == RISK_OFF]["exposure_cap"].iloc[0] == 0.25
