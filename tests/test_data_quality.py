"""
tests/test_data_quality.py — Qualité des données du bot ML (refonte 28/10/2026)
==============================================================================
Calendrier de bourse, barres terminées uniquement, cache invalidé à la clôture,
macro « à la bonne date » (plus de VIX FRED figé en silence), santé des séries.
Aucun appel réseau : yfinance et FRED sont simulés.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from ml import market_calendar as mcal
from ml.data_pipeline import DataPipeline, data_health
from ml.feature_engineering import FeatureEngineer


def utc(*a) -> datetime:
    return datetime(*a, tzinfo=timezone.utc)


def _ohlcv(dates, close=100.0) -> pd.DataFrame:
    idx = pd.DatetimeIndex(pd.to_datetime(dates)).tz_localize("UTC")
    n = len(idx)
    c = np.full(n, close, dtype=float) + np.arange(n) * 0.1
    return pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c,
                         "volume": np.full(n, 1e6)}, index=idx)


def _yf_frame(dates, close=100.0) -> pd.DataFrame:
    """Forme renvoyée par yf.download (index naïf, colonnes capitalisées)."""
    df = _ohlcv(dates, close)
    df.index = df.index.tz_localize(None)
    df.columns = [c.capitalize() for c in df.columns]
    return df


# ── Calendrier ────────────────────────────────────────────────────────────────

class TestCalendar:
    def test_easter(self):
        assert mcal.easter_sunday(2026) == date(2026, 4, 5)
        assert mcal.easter_sunday(2025) == date(2025, 4, 20)

    @pytest.mark.parametrize("d", ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
                                   "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
                                   "2026-11-26", "2026-12-25"])
    def test_nyse_holidays_2026(self, d):
        assert not mcal.is_session_day(mcal.VENUES["XNYS"], date.fromisoformat(d))

    @pytest.mark.parametrize("d", ["2026-04-03", "2026-04-06", "2026-05-01", "2026-12-25"])
    def test_euronext_holidays_2026(self, d):
        assert not mcal.is_session_day(mcal.VENUES["XPAR"], date.fromisoformat(d))

    def test_regular_days_are_sessions(self):
        assert mcal.is_session_day(mcal.VENUES["XNYS"], date(2026, 10, 28))
        assert mcal.is_session_day(mcal.VENUES["XPAR"], date(2026, 7, 14))   # 14 juillet ouvré

    def test_venue_routing(self):
        assert mcal.venue_for("NVDA").code == "XNYS"
        assert mcal.venue_for("MC.PA").code == "XPAR"
        assert mcal.venue_for("IWDA.AS").code == "XAMS"
        assert mcal.venue_for("EURUSD=X").code == "FX"
        assert mcal.venue_for("^VIX").code == "IDX_US"
        assert mcal.venue_for("DX-Y.NYB").code == "ICE_US"

    def test_us_bar_incomplete_during_session(self):
        # 28/10/2026 15:49 UTC = 11:49 New York → la barre du 28 n'est pas finie
        now = utc(2026, 10, 28, 15, 49)
        assert not mcal.bar_is_complete("NVDA", date(2026, 10, 28), now)
        assert mcal.last_complete_session("NVDA", now) == date(2026, 10, 27)

    def test_us_bar_complete_after_close_buffer(self):
        now = utc(2026, 10, 28, 20, 25)       # 16:25 NY (EDT, UTC-4)
        assert mcal.bar_is_complete("NVDA", date(2026, 10, 28), now)
        assert mcal.last_complete_session("NVDA", now) == date(2026, 10, 28)

    def test_paris_complete_before_us(self):
        now = utc(2026, 10, 28, 17, 0)        # 18:00 Paris, 13:00 NY
        assert mcal.last_complete_session("MC.PA", now) == date(2026, 10, 28)
        assert mcal.last_complete_session("NVDA", now) == date(2026, 10, 27)

    def test_weekend_and_holiday(self):
        sat = utc(2026, 10, 31, 12, 0)
        assert mcal.last_complete_session("NVDA", sat) == date(2026, 10, 30)
        good_friday_eve = utc(2026, 4, 3, 21, 0)          # Vendredi saint : fermé
        assert mcal.last_complete_session("NVDA", good_friday_eve) == date(2026, 4, 2)

    def test_missing_sessions(self):
        now = utc(2026, 9, 29, 20, 40)        # 29/09 après la clôture US
        assert mcal.missing_sessions("SPY", pd.Timestamp("2026-09-29", tz="UTC"), now) == 0
        # Le cas du VIX FRED : dernière valeur réelle le 22/09
        assert mcal.missing_sessions("SPY", pd.Timestamp("2026-09-22", tz="UTC"), now) == 5

    def test_drop_incomplete(self):
        df = _ohlcv(["2026-10-26", "2026-10-27", "2026-10-28"])
        out = mcal.drop_incomplete(df, "NVDA", utc(2026, 10, 28, 15, 49))
        assert out.index[-1].date() == date(2026, 10, 27)
        out2 = mcal.drop_incomplete(df, "NVDA", utc(2026, 10, 28, 21, 0))
        assert len(out2) == 3

    def test_decision_time_is_next_open(self):
        # Barre US du vendredi 30/10 → décision à l'ouverture du lundi 02/11 (EST)
        d = mcal.decision_time("NVDA", date(2026, 10, 30))
        assert d == utc(2026, 11, 2, 14, 30)
        # Barre Paris → ouverture Paris suivante
        assert mcal.decision_time("MC.PA", date(2026, 10, 28)) == utc(2026, 10, 29, 8, 0)

    def test_is_open(self):
        assert mcal.is_open("NVDA", utc(2026, 10, 28, 15, 0))
        assert not mcal.is_open("NVDA", utc(2026, 10, 28, 21, 0))
        assert not mcal.is_open("NVDA", utc(2026, 11, 26, 16, 0))      # Thanksgiving
        assert mcal.is_open("EURUSD=X", utc(2026, 10, 28, 3, 0))
        assert not mcal.is_open("EURUSD=X", utc(2026, 10, 31, 12, 0))  # samedi


# ── Barres terminées + cache ──────────────────────────────────────────────────

@pytest.fixture
def dp(tmp_path):
    d = DataPipeline()
    d.cache.cache_dir = tmp_path
    return d


class TestCompletedBars:
    def test_fetch_drops_in_progress_bar(self, dp):
        raw = _yf_frame(["2026-10-26", "2026-10-27", "2026-10-28"])
        with patch("ml.data_pipeline.yf.download", return_value=raw):
            df = dp.fetch_ohlcv("NVDA", now=utc(2026, 10, 28, 15, 49))
        assert df.index[-1].date() == date(2026, 10, 27)
        # Le cache garde la donnée brute ; completed_only=False la rend
        raw_df = dp.fetch_ohlcv("NVDA", completed_only=False, now=utc(2026, 10, 28, 15, 50))
        assert raw_df.index[-1].date() == date(2026, 10, 28)

    def test_cache_written_before_close_is_refreshed(self, dp):
        raw = _yf_frame(["2026-10-27", "2026-10-28"])
        with patch("ml.data_pipeline.yf.download", return_value=raw) as dl:
            dp.fetch_ohlcv("NVDA", now=utc(2026, 10, 28, 15, 0))
            # Cache écrit « à 15h UTC » (barre partielle du 28)
            key = "ohlcv_NVDA_2y_1d"
            meta = dp.cache._meta_path(dp.cache._key(key))
            meta.write_text(str(utc(2026, 10, 28, 15, 0).timestamp()))
            with patch("ml.data_pipeline.time.time",
                       return_value=utc(2026, 10, 28, 20, 30).timestamp()):
                dp.fetch_ohlcv("NVDA", now=utc(2026, 10, 28, 20, 30))
        assert dl.call_count == 2           # rafraîchi après la clôture

    def test_cache_reused_within_same_session(self, dp):
        raw = _yf_frame(["2026-10-26", "2026-10-27"])
        with patch("ml.data_pipeline.yf.download", return_value=raw) as dl:
            dp.fetch_ohlcv("NVDA")
            dp.fetch_ohlcv("NVDA")
        assert dl.call_count == 1

    def test_stale_cache_is_flagged(self, dp):
        raw = _yf_frame(["2026-10-26", "2026-10-27"])
        with patch("ml.data_pipeline.yf.download", return_value=raw):
            dp.fetch_ohlcv("NVDA", now=utc(2026, 10, 27, 21, 0))
        with patch("ml.data_pipeline.yf.download", side_effect=RuntimeError("réseau")):
            df = dp.fetch_ohlcv("NVDA", force_refresh=True, now=utc(2026, 10, 28, 21, 0))
        assert df.attrs.get("stale_cache") is True
        h = data_health("NVDA", df, utc(2026, 10, 28, 21, 0))
        assert h["ok"] is False and h["stale_cache"] is True

    def test_data_health(self):
        df = _ohlcv(["2026-10-26", "2026-10-27"])
        assert data_health("NVDA", df, utc(2026, 10, 28, 15, 0))["ok"] is True
        late = data_health("NVDA", df, utc(2026, 10, 29, 21, 0))
        assert late["ok"] is False and late["missing"] == 2
        assert data_health("NVDA", pd.DataFrame(), utc(2026, 10, 28))["ok"] is False


# ── Macro à la bonne date ─────────────────────────────────────────────────────

def _bdays(start, end):
    return [d for d in pd.date_range(start, end, freq="B")]


class TestMacroPointInTime:
    def _pipeline(self, dp, vix_dates, fred_last):
        """yfinance : ^VIX et DX-Y.NYB jusqu'à vix_dates[-1] ; FRED : T10Y2Y et DFF
        jusqu'à fred_last."""
        def fake_download(ticker, **kw):
            dates = [d.strftime("%Y-%m-%d") for d in vix_dates]
            base = 15.0 if ticker == "^VIX" else 100.0
            f = _yf_frame(dates, base)
            return f

        fred_idx = pd.DatetimeIndex(_bdays("2026-08-03", fred_last))

        class FakeFred:
            def get_series(self, sid, observation_start=None):
                return pd.Series(np.linspace(0.2, 0.3, len(fred_idx)), index=fred_idx)

        dp._fred = FakeFred()
        return fake_download

    def test_values_indexed_by_availability(self, dp, monkeypatch):
        monkeypatch.setenv("FRED_API_KEY", "x")
        now = utc(2026, 9, 29, 21, 0)
        dl = self._pipeline(dp, _bdays("2026-08-03", "2026-09-29"), "2026-09-28")
        with patch("ml.data_pipeline.yf.download", side_effect=dl), \
             patch("ml.data_pipeline.time.sleep"):
            m = dp.fetch_macro_features(now=now)
        assert m.attrs["point_in_time"] is True
        for col in ["vix", "vix_momentum_5d", "dxy", "dxy_momentum_5d",
                    "spread_10y2y", "fedfunds"]:
            assert col in m.columns
        # VIX du 29/09 (19.1) disponible à 16:15 NY + 20 min = 20:35 UTC, pas avant
        assert m["vix"].asof(pd.Timestamp(utc(2026, 9, 29, 20, 34))) == pytest.approx(19.0)
        assert m["vix"].asof(pd.Timestamp(utc(2026, 9, 29, 20, 35))) == pytest.approx(19.1)
        assert all(not h["stale"] for h in m.attrs["health"].values())

    def test_lagging_series_is_reported_not_hidden(self, dp, monkeypatch):
        """Le cas du 29/09 : la dernière valeur VIX date du 22/09 → signalé."""
        monkeypatch.setenv("FRED_API_KEY", "x")
        now = utc(2026, 9, 29, 21, 0)
        dl = self._pipeline(dp, _bdays("2026-08-03", "2026-09-22"), "2026-09-28")
        with patch("ml.data_pipeline.yf.download", side_effect=dl), \
             patch("ml.data_pipeline.time.sleep"):
            m = dp.fetch_macro_features(now=now)
        h = m.attrs["health"]["vix"]
        assert h["stale"] is True and h["missing"] == 5 and h["last_obs"] == "2026-09-22"

    def test_fred_lag_respected(self, dp, monkeypatch):
        """T10Y2Y du 28/09 (lag 1) n'est utilisable qu'après la clôture du 29/09."""
        monkeypatch.setenv("FRED_API_KEY", "x")
        dl = self._pipeline(dp, _bdays("2026-08-03", "2026-09-29"), "2026-09-28")
        with patch("ml.data_pipeline.yf.download", side_effect=dl), \
             patch("ml.data_pipeline.time.sleep"):
            m = dp.fetch_macro_features(now=utc(2026, 9, 29, 21, 0))
        assert m["spread_10y2y"].first_valid_index() > utc(2026, 8, 3, 23, 0)
        assert not m.attrs["health"]["spread_10y2y"]["stale"]

    def test_no_fred_key_degrades_gracefully(self, dp, monkeypatch):
        monkeypatch.delenv("FRED_API_KEY", raising=False)
        dl = self._pipeline(dp, _bdays("2026-08-03", "2026-09-29"), "2026-09-28")
        with patch("ml.data_pipeline.yf.download", side_effect=dl):
            m = dp.fetch_macro_features(now=utc(2026, 9, 29, 21, 0))
        assert "vix" in m.columns and "spread_10y2y" not in m.columns
        assert m.attrs["health"]["spread_10y2y"]["stale"] is True


class TestMergeMacro:
    def _macro(self):
        # VIX disponible chaque jour à 20:35 UTC (clôture 16:15 NY + 20 min)
        days = pd.date_range("2026-09-21", "2026-09-29", freq="B")
        idx = pd.DatetimeIndex([pd.Timestamp(d.date()).tz_localize("UTC") + pd.Timedelta(hours=20, minutes=35)
                                for d in days])
        m = pd.DataFrame({"vix": np.arange(len(days), dtype=float) + 14.0}, index=idx)
        m["vix_momentum_5d"] = m["vix"].pct_change(5)
        m.attrs["point_in_time"] = True
        return m

    def test_us_bar_gets_same_day_vix(self):
        fe = FeatureEngineer()
        df = _ohlcv(["2026-09-24", "2026-09-25"])
        out = fe.merge_macro(df, self._macro(), ticker="NVDA")
        # 24/09 → décision 25/09 9:30 NY → VIX du 24/09 (14 + 3)
        assert out.loc[out.index[0], "vix"] == 17.0

    def test_paris_bar_uses_vix_known_at_next_paris_open(self):
        fe = FeatureEngineer()
        df = _ohlcv(["2026-09-24"])
        out = fe.merge_macro(df, self._macro(), ticker="MC.PA")
        # Décision 25/09 9:00 Paris (07:00 UTC) : VIX du 24/09 (publié 20:35 UTC) connu
        assert out["vix"].iloc[0] == 17.0

    def test_legacy_fred_frame_unchanged(self):
        """Ancien format (colonnes FRED) : même résultat qu'avant (rejeu figé)."""
        fe = FeatureEngineer()
        df = _ohlcv(["2026-09-24", "2026-09-25"])
        legacy = pd.DataFrame({"VIXCLS": [14.21, 14.21], "T10Y2Y": [0.3, 0.31]},
                              index=df.index)
        out = fe.merge_macro(df, legacy)
        assert list(out["vix"]) == [14.21, 14.21]
        assert list(out["spread_10y2y"]) == [0.3, 0.31]

    def test_missing_macro_gives_nan(self):
        fe = FeatureEngineer()
        out = fe.merge_macro(_ohlcv(["2026-09-24"]), None)
        assert out["vix"].isna().all()

    def test_target_threshold_zero_respected(self):
        fe = FeatureEngineer()
        df = _ohlcv(pd.date_range("2026-01-01", periods=30, freq="B").strftime("%Y-%m-%d"))
        out = fe.compute_target(df, forward_days=5, threshold=0.0)
        # cours croissants → tout rendement futur > 0 → y = 1 (avec seuil 1 % ce serait 0)
        assert out["y"].dropna().eq(1).all()

    def test_latest_features_is_last_completed_bar(self):
        fe = FeatureEngineer()
        days = pd.date_range("2025-01-01", periods=260, freq="B").strftime("%Y-%m-%d")
        df = _ohlcv(days)
        X, _ = fe.build_feature_matrix(df, self._macro(), ticker="NVDA")
        live = fe.latest_features(df, self._macro(), fill_values=X.median(), ticker="NVDA")
        assert live.index[-1] == df.index[-1]
        assert X.index[-1] < live.index[-1]          # X s'arrête 5 séances avant
        assert list(live.columns) == list(X.columns)


def test_data_cache_written_at(tmp_path):
    from ml.data_pipeline import DataCache
    c = DataCache(str(tmp_path))
    assert c.written_at("x") is None
    c.write("x", pd.DataFrame({"a": [1]}))
    assert abs(c.written_at("x") - time.time()) < 5
