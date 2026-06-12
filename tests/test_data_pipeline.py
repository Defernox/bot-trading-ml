"""
tests/test_data_pipeline.py
============================
Tests unitaires pour ml/data_pipeline.py
Les appels API externes sont mockés.
"""

import pytest
import pandas as pd
import numpy as np
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock
import tempfile
import os
import sys

# Ajouter la racine du projet au path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ml.data_pipeline import (
    DataCache,
    DataPipeline,
    normalize_ohlcv,
    handle_missing,
    detect_anomalies,
    load_config,
)


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture
def sample_ohlcv() -> pd.DataFrame:
    """DataFrame OHLCV propre sur 10 jours."""
    idx = pd.date_range("2024-01-01", periods=10, freq="D", tz="UTC")
    return pd.DataFrame({
        "open":   [100.0, 101, 102, 103, 104, 105, 106, 107, 108, 109],
        "high":   [102.0, 103, 104, 105, 106, 107, 108, 109, 110, 111],
        "low":    [99.0,  100, 101, 102, 103, 104, 105, 106, 107, 108],
        "close":  [101.0, 102, 103, 104, 105, 106, 107, 108, 109, 110],
        "volume": [1e6] * 10,
    }, index=idx)


@pytest.fixture
def ohlcv_with_missing(sample_ohlcv) -> pd.DataFrame:
    """OHLCV avec 2 valeurs manquantes."""
    df = sample_ohlcv.copy()
    df.loc[df.index[3], ["open", "high", "low", "close"]] = np.nan
    df.loc[df.index[4], ["open", "high", "low", "close"]] = np.nan
    return df


@pytest.fixture
def ohlcv_with_anomaly() -> pd.DataFrame:
    """OHLCV avec 50 barres normales puis un spike brutal (×5) détectable."""
    idx = pd.date_range("2024-01-01", periods=51, freq="D", tz="UTC")
    closes = [100.0 + i * 0.1 for i in range(51)]  # progression linéaire douce
    closes[40] = 500.0                              # spike ×5 — z-score >> 5
    df = pd.DataFrame({
        "open":   [c - 0.5 for c in closes],
        "high":   [c + 1.0 for c in closes],
        "low":    [c - 1.0 for c in closes],
        "close":  closes,
        "volume": [1e6] * 51,
    }, index=idx)
    return df


@pytest.fixture
def tmp_cache_dir(tmp_path):
    return str(tmp_path / "cache")


# ── Tests DataCache ────────────────────────────────────────────────────────────

class TestDataCache:

    def test_write_and_read(self, tmp_cache_dir, sample_ohlcv):
        cache = DataCache(tmp_cache_dir)
        cache.write("test_ticker", sample_ohlcv)
        result = cache.read("test_ticker")
        assert result is not None
        assert len(result) == len(sample_ohlcv)

    def test_is_fresh_after_write(self, tmp_cache_dir, sample_ohlcv):
        cache = DataCache(tmp_cache_dir)
        cache.write("fresh_test", sample_ohlcv)
        assert cache.is_fresh("fresh_test", ttl_hours=1.0) is True

    def test_is_not_fresh_expired(self, tmp_cache_dir, sample_ohlcv):
        """TTL de 0 heure → toujours expiré."""
        cache = DataCache(tmp_cache_dir)
        cache.write("expired_test", sample_ohlcv)
        assert cache.is_fresh("expired_test", ttl_hours=0.0) is False

    def test_read_nonexistent_returns_none(self, tmp_cache_dir):
        cache = DataCache(tmp_cache_dir)
        assert cache.read("does_not_exist") is None

    def test_is_fresh_nonexistent_returns_false(self, tmp_cache_dir):
        cache = DataCache(tmp_cache_dir)
        assert cache.is_fresh("does_not_exist", ttl_hours=24) is False

    def test_invalidate(self, tmp_cache_dir, sample_ohlcv):
        cache = DataCache(tmp_cache_dir)
        cache.write("to_invalidate", sample_ohlcv)
        assert cache.read("to_invalidate") is not None
        cache.invalidate("to_invalidate")
        assert cache.read("to_invalidate") is None


# ── Tests normalize_ohlcv ──────────────────────────────────────────────────────

class TestNormalizeOhlcv:

    def test_standard_columns(self):
        """Les colonnes en majuscules sont converties en minuscules."""
        df = pd.DataFrame({
            "Open":   [100.0],
            "High":   [105.0],
            "Low":    [99.0],
            "Close":  [102.0],
            "Volume": [1e6],
        }, index=pd.to_datetime(["2024-01-01"]))
        result = normalize_ohlcv(df)
        assert "open" in result.columns
        assert "close" in result.columns

    def test_index_becomes_utc(self):
        df = pd.DataFrame({
            "open": [100.0], "high": [105.0], "low": [99.0],
            "close": [102.0], "volume": [1e6],
        }, index=pd.to_datetime(["2024-01-01"]))
        result = normalize_ohlcv(df)
        assert result.index.tzinfo is not None
        assert str(result.index.tzinfo) == "UTC"

    def test_empty_returns_empty(self):
        result = normalize_ohlcv(pd.DataFrame())
        assert result.empty

    def test_none_returns_empty(self):
        result = normalize_ohlcv(None)
        assert result.empty

    def test_extra_columns_dropped(self):
        df = pd.DataFrame({
            "open": [100.0], "high": [105.0], "low": [99.0],
            "close": [102.0], "volume": [1e6], "dividends": [0.5],
        }, index=pd.to_datetime(["2024-01-01"]))
        result = normalize_ohlcv(df)
        assert "dividends" not in result.columns


# ── Tests handle_missing ───────────────────────────────────────────────────────

class TestHandleMissing:

    def test_no_missing_quality_all_ones(self, sample_ohlcv):
        result = handle_missing(sample_ohlcv)
        assert (result["data_quality"] == 1.0).all()

    def test_ffill_fills_missing(self, ohlcv_with_missing):
        result = handle_missing(ohlcv_with_missing)
        assert result["close"].isna().sum() == 0

    def test_imputed_rows_flagged(self, ohlcv_with_missing):
        result = handle_missing(ohlcv_with_missing)
        imputed = result[result["data_quality"] < 1.0]
        assert len(imputed) >= 1

    def test_respects_max_ffill(self):
        """Plus de max_ffill NaN consécutifs → lignes supprimées."""
        idx = pd.date_range("2024-01-01", periods=5, freq="D", tz="UTC")
        df = pd.DataFrame({
            "open": [100, np.nan, np.nan, np.nan, 105],
            "high": [101, np.nan, np.nan, np.nan, 106],
            "low":  [99,  np.nan, np.nan, np.nan, 104],
            "close":[100, np.nan, np.nan, np.nan, 105],
            "volume": [1e6] * 5,
        }, index=idx)
        result = handle_missing(df, max_ffill=2)
        # La 4e barre (3 NaN consécutifs) devrait être supprimée
        assert result["close"].isna().sum() == 0

    def test_empty_returns_empty(self):
        assert handle_missing(pd.DataFrame()).empty


# ── Tests detect_anomalies ─────────────────────────────────────────────────────

class TestDetectAnomalies:

    def test_no_anomaly_clean_data(self, sample_ohlcv):
        result = detect_anomalies(sample_ohlcv)
        assert "anomaly" in result.columns
        assert result["anomaly"].sum() == 0

    def test_detects_spike(self, ohlcv_with_anomaly):
        result = detect_anomalies(ohlcv_with_anomaly, zscore_threshold=3.0)
        assert result["anomaly"].any()

    def test_return_1d_column_added(self, sample_ohlcv):
        result = detect_anomalies(sample_ohlcv)
        assert "return_1d" in result.columns
        assert result["return_1d"].isna().sum() == 1   # première valeur NaN

    def test_empty_returns_empty(self):
        assert detect_anomalies(pd.DataFrame()).empty

    def test_custom_threshold(self, ohlcv_with_anomaly):
        """Seuil très élevé → aucune anomalie détectée."""
        result = detect_anomalies(ohlcv_with_anomaly, zscore_threshold=100.0)
        assert result["anomaly"].sum() == 0


# ── Tests DataPipeline (avec mocks) ───────────────────────────────────────────

class TestDataPipeline:

    @pytest.fixture
    def pipeline(self, tmp_path):
        """Pipeline avec cache temporaire et config mockée."""
        with patch("ml.data_pipeline.load_config") as mock_cfg:
            mock_cfg.return_value = {
                "data": {
                    "cache_dir": str(tmp_path / "cache"),
                    "cache_ttl_hours": 4,
                    "macro_ttl_hours": 24,
                    "anomaly_zscore": 5.0,
                },
                "universes": {
                    "test_universe": ["AAPL", "MSFT"],
                },
                "fred_series": {"T10Y2Y": "Spread"},
            }
            return DataPipeline()

    def _make_yf_df(self, ticker="AAPL") -> pd.DataFrame:
        """DataFrame yfinance typique (colonnes correctement nommées)."""
        idx = pd.date_range("2024-01-01", periods=20, freq="D", tz="UTC")
        return pd.DataFrame({
            "open":   np.random.uniform(150, 160, 20),
            "high":   np.random.uniform(160, 170, 20),
            "low":    np.random.uniform(140, 150, 20),
            "close":  np.random.uniform(150, 165, 20),
            "volume": np.random.uniform(1e7, 2e7, 20),
        }, index=idx)

    def test_fetch_ohlcv_returns_dataframe(self, pipeline):
        with patch("yfinance.download", return_value=self._make_yf_df()):
            df = pipeline.fetch_ohlcv("AAPL", period="1mo")
        assert isinstance(df, pd.DataFrame)
        assert not df.empty
        assert "close" in df.columns

    def test_fetch_ohlcv_uses_cache_on_second_call(self, pipeline):
        with patch("yfinance.download", return_value=self._make_yf_df()) as mock_dl:
            pipeline.fetch_ohlcv("AAPL", period="1mo")
            pipeline.fetch_ohlcv("AAPL", period="1mo")
        # yfinance.download ne doit être appelé qu'une seule fois
        assert mock_dl.call_count == 1

    def test_fetch_ohlcv_empty_on_yfinance_error(self, pipeline):
        with patch("yfinance.download", side_effect=Exception("API down")):
            df = pipeline.fetch_ohlcv("BADTICKER")
        assert isinstance(df, pd.DataFrame)

    def test_fetch_multiple_returns_dict(self, pipeline):
        with patch("yfinance.download", return_value=self._make_yf_df()):
            result = pipeline.fetch_multiple(["AAPL", "MSFT"], period="1mo")
        assert isinstance(result, dict)

    def test_fetch_universe_unknown_raises(self, pipeline):
        with pytest.raises(ValueError, match="inconnu"):
            pipeline.fetch_universe("nonexistent_universe")

    def test_quality_report_columns(self, pipeline):
        data = {
            "AAPL": detect_anomalies(handle_missing(self._make_yf_df())),
            "EMPTY": pd.DataFrame(),
        }
        report = pipeline.quality_report(data)
        assert "status" in report.columns
        assert report.loc["EMPTY", "status"] == "VIDE"
        assert report.loc["AAPL", "status"] == "OK"

    def test_quality_report_counts_anomalies(self, pipeline):
        df = self._make_yf_df()
        df.loc[df.index[5], "close"] = 999.0   # anomalie
        df = detect_anomalies(handle_missing(df), zscore_threshold=3.0)
        report = pipeline.quality_report({"AAPL": df})
        assert report.loc["AAPL", "anomalies"] >= 1


# ── Intégration légère (sans API réelle) ──────────────────────────────────────

class TestIntegration:

    def test_full_pipeline_single_ticker(self, tmp_path):
        """Pipeline bout en bout avec mock yfinance."""
        idx = pd.date_range("2023-01-01", periods=50, freq="D", tz="UTC")
        mock_df = pd.DataFrame({
            "open":   np.random.uniform(100, 110, 50),
            "high":   np.random.uniform(110, 120, 50),
            "low":    np.random.uniform(90, 100, 50),
            "close":  np.random.uniform(100, 115, 50),
            "volume": np.random.uniform(1e6, 5e6, 50),
        }, index=idx)

        with patch("ml.data_pipeline.load_config") as mock_cfg, \
             patch("yfinance.download", return_value=mock_df):

            mock_cfg.return_value = {
                "data": {
                    "cache_dir": str(tmp_path / "cache"),
                    "cache_ttl_hours": 4,
                    "macro_ttl_hours": 24,
                    "anomaly_zscore": 5.0,
                },
                "universes": {"test": ["AAPL"]},
                "fred_series": {},
            }

            pipeline = DataPipeline()
            df = pipeline.fetch_ohlcv("AAPL", period="3mo")

        # Vérifications bout en bout
        assert not df.empty
        assert df.index.tzinfo is not None           # UTC
        assert "return_1d" in df.columns             # feature calculée
        assert "anomaly" in df.columns               # détection
        assert "data_quality" in df.columns          # qualité
        assert df["close"].isna().sum() == 0         # pas de NaN


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
