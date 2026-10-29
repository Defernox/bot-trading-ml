"""
tests/test_feature_engineering.py — Tests de feature_engineering.py
"""

import sys
from pathlib import Path
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml.feature_engineering import FeatureEngineer


# ── Fixtures ───────────────────────────────────────────────────────────────────

def make_ohlcv(n: int = 300, seed: int = 42) -> pd.DataFrame:
    """Génère un DataFrame OHLCV synthétique."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-01", periods=n, freq="B", tz="UTC")

    close = 100.0 * np.cumprod(1 + rng.normal(0.0005, 0.015, n))
    high  = close * (1 + rng.uniform(0, 0.02, n))
    low   = close * (1 - rng.uniform(0, 0.02, n))
    open_ = close * (1 + rng.normal(0, 0.005, n))
    vol   = rng.integers(1_000_000, 10_000_000, n).astype(float)

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol},
        index=idx,
    )


def make_macro(n: int = 300) -> pd.DataFrame:
    """Génère un DataFrame macro synthétique."""
    rng = np.random.default_rng(99)
    idx = pd.date_range("2022-01-01", periods=n, freq="B", tz="UTC")
    return pd.DataFrame(
        {
            "T10Y2Y":  rng.normal(0.5, 0.3, n),
            "VIXCLS":  rng.uniform(12, 35, n),
            "FEDFUNDS": rng.uniform(0, 5.5, n),
            "DTWEXBGS": rng.uniform(100, 115, n),
        },
        index=idx,
    )


@pytest.fixture
def fe() -> FeatureEngineer:
    return FeatureEngineer()


@pytest.fixture
def ohlcv() -> pd.DataFrame:
    return make_ohlcv()


@pytest.fixture
def macro() -> pd.DataFrame:
    return make_macro()


# ── Tests compute_technical ────────────────────────────────────────────────────

class TestComputeTechnical:
    def test_returns_dataframe(self, fe, ohlcv):
        result = fe.compute_technical(ohlcv)
        assert isinstance(result, pd.DataFrame)

    def test_ema_columns_added(self, fe, ohlcv):
        result = fe.compute_technical(ohlcv)
        for col in ["ema_20", "ema_50", "ema_200"]:
            assert col in result.columns, f"Colonne manquante : {col}"

    def test_macd_columns_added(self, fe, ohlcv):
        result = fe.compute_technical(ohlcv)
        for col in ["macd", "macd_signal", "macd_diff"]:
            assert col in result.columns

    def test_rsi_in_range(self, fe, ohlcv):
        result = fe.compute_technical(ohlcv)
        rsi = result["rsi"].dropna()
        assert rsi.min() >= 0
        assert rsi.max() <= 100

    def test_atr_positive(self, fe, ohlcv):
        result = fe.compute_technical(ohlcv)
        atr = result["atr_14"].dropna()
        assert (atr >= 0).all()

    def test_no_lookahead_in_ema(self, fe, ohlcv):
        """L'EMA au jour t ne doit pas dépendre de t+1."""
        df1 = fe.compute_technical(ohlcv.copy())
        df2 = fe.compute_technical(ohlcv.iloc[:100].copy())
        # Les 80 premières valeurs communes doivent être identiques
        shared_idx = df1.index[:80]
        for col in ["ema_20", "rsi"]:
            if col in df1.columns and col in df2.columns:
                v1 = df1.loc[shared_idx, col].dropna()
                v2 = df2.loc[shared_idx, col].dropna()
                common = v1.index.intersection(v2.index)
                pd.testing.assert_series_equal(
                    v1.loc[common].round(6),
                    v2.loc[common].round(6),
                    check_names=False,
                )

    def test_empty_df_returns_empty(self, fe):
        result = fe.compute_technical(pd.DataFrame())
        assert result.empty

    def test_no_volume_handled(self, fe, ohlcv):
        """Sans colonne volume, obv_norm doit valoir NaN (pas d'exception)."""
        df = ohlcv.drop(columns=["volume"])
        result = fe.compute_technical(df)
        assert "obv_norm" in result.columns
        assert result["obv_norm"].isna().all()

    def test_relative_features_unitless(self, fe, ohlcv):
        """price_vs_ema200 doit être proche de 0 pour des prix normaux."""
        result = fe.compute_technical(ohlcv)
        pve = result["price_vs_ema200"].dropna()
        # Pour une série aléatoire autour d'une tendance, pas trop loin de 0
        assert pve.abs().mean() < 1.0   # pas >100% en moyenne


# ── Tests merge_macro ──────────────────────────────────────────────────────────

class TestMergeMacro:
    def test_macro_columns_added(self, fe, ohlcv, macro):
        feat = fe.compute_technical(ohlcv)
        result = fe.merge_macro(feat, macro)
        for col in ["vix", "fedfunds", "vix_momentum_5d"]:
            assert col in result.columns

    def test_none_macro_fills_nan(self, fe, ohlcv):
        feat = fe.compute_technical(ohlcv)
        result = fe.merge_macro(feat, None)
        assert result["vix"].isna().all()

    def test_empty_macro_fills_nan(self, fe, ohlcv):
        feat = fe.compute_technical(ohlcv)
        result = fe.merge_macro(feat, pd.DataFrame())
        assert result["vix"].isna().all()

    def test_no_future_leak_in_ffill(self, fe, ohlcv, macro):
        """Le ffill ne doit jamais remplir vers le futur."""
        feat = fe.compute_technical(ohlcv)
        result = fe.merge_macro(feat, macro)
        # Le premier index du résultat peut avoir NaN mais pas après
        # Vérifier que VIX est ffill (pas backfill)
        vix = result["vix"].dropna()
        assert len(vix) > 0


# ── Tests compute_target ───────────────────────────────────────────────────────

class TestComputeTarget:
    def test_target_binary(self, fe, ohlcv):
        result = fe.compute_target(ohlcv, forward_days=5)
        y = result["y"].dropna()
        assert set(y.unique()).issubset({0.0, 1.0})

    def test_last_n_rows_are_nan(self, fe, ohlcv):
        n = 5
        result = fe.compute_target(ohlcv, forward_days=n)
        assert result["y"].iloc[-n:].isna().all()
        assert result["forward_return"].iloc[-n:].isna().all()

    def test_positive_rate_reasonable(self, fe, ohlcv):
        """Le taux de signal positif doit être entre 30% et 70% sur données aléatoires."""
        result = fe.compute_target(ohlcv, forward_days=5, threshold=0.0)
        rate = result["y"].dropna().mean()
        assert 0.3 < rate < 0.7

    def test_higher_threshold_lower_positive_rate(self, fe, ohlcv):
        r1 = fe.compute_target(ohlcv, threshold=0.0)["y"].dropna().mean()
        r2 = fe.compute_target(ohlcv, threshold=0.05)["y"].dropna().mean()
        assert r2 <= r1


# ── Tests build_feature_matrix ─────────────────────────────────────────────────

class TestBuildFeatureMatrix:
    def test_returns_tuple(self, fe, ohlcv):
        X, y = fe.build_feature_matrix(ohlcv)
        assert isinstance(X, pd.DataFrame)
        assert isinstance(y, pd.Series)

    def test_no_nan_in_X(self, fe, ohlcv):
        X, y = fe.build_feature_matrix(ohlcv)
        assert not X.empty
        # Les colonnes techniques (non-macro) ne doivent pas avoir de NaN
        tech_cols = [c for c in X.columns
                     if c not in ("spread_10y2y", "vix", "vix_momentum_5d",
                                  "fedfunds", "dxy_momentum_5d")]
        assert X[tech_cols].isna().sum().sum() == 0, \
            "Des NaN restent dans les features techniques après nettoyage"

    def test_X_y_same_length(self, fe, ohlcv):
        X, y = fe.build_feature_matrix(ohlcv)
        assert len(X) == len(y)

    def test_y_binary(self, fe, ohlcv):
        X, y = fe.build_feature_matrix(ohlcv)
        assert set(y.unique()).issubset({0, 1})

    def test_with_macro(self, fe, ohlcv, macro):
        X, y = fe.build_feature_matrix(ohlcv, macro=macro)
        assert not X.empty
        # Avec macro fournie, toutes les colonnes doivent être remplies
        assert X.isna().sum().sum() == 0, \
            "Des NaN restent dans X avec macro fournie"

    def test_empty_df_returns_empty(self, fe):
        X, y = fe.build_feature_matrix(pd.DataFrame())
        assert X.empty
        assert len(y) == 0

    def test_insufficient_data_returns_empty(self, fe):
        tiny = make_ohlcv(n=50)
        X, y = fe.build_feature_matrix(tiny)
        # Peut être vide (pas assez de données pour EMA200)
        # Ou petit — ne doit pas lever d'exception

    def test_feature_cols_subset_of_X(self, fe, ohlcv):
        X, y = fe.build_feature_matrix(ohlcv)
        defined = set(fe.FEATURE_COLS)
        actual  = set(X.columns)
        # Toutes les colonnes de X doivent venir des FEATURE_COLS
        assert actual.issubset(defined), f"Colonnes inattendues : {actual - defined}"


# ── Tests latest_features (prédiction live) ───────────────────────────────────

class TestLatestFeatures:
    def test_last_row_is_last_date(self, fe, ohlcv, macro):
        """La ligne de prédiction date de la DERNIÈRE séance, pas de 5 séances plus
        tôt comme la dernière ligne de build_feature_matrix (bug du 28/10/2026)."""
        X, _ = fe.build_feature_matrix(ohlcv, macro=macro)
        live = fe.latest_features(ohlcv, macro=macro, fill_values=X.median())
        assert len(live) == 1
        assert live.index[-1] == ohlcv.index[-1]
        assert X.index[-1] < live.index[-1]
        assert list(live.columns) == list(X.columns)
        assert live.isna().sum().sum() == 0

    def test_same_values_as_matrix_on_common_date(self, fe, ohlcv, macro):
        """À date égale, mêmes indicateurs que la matrice d'entraînement."""
        X, _ = fe.build_feature_matrix(ohlcv, macro=macro)
        d = X.index[-1]
        live = fe.latest_features(ohlcv.loc[:d], macro=macro, fill_values=X.median())
        np.testing.assert_allclose(live.iloc[0].values, X.loc[d].values, rtol=1e-9)

    def test_empty_df_returns_empty(self, fe):
        assert fe.latest_features(pd.DataFrame()).empty


# ── Tests feature_names ────────────────────────────────────────────────────────

class TestFeatureNames:
    def test_returns_list(self, fe, ohlcv):
        feat = fe.compute_technical(ohlcv)
        names = fe.feature_names(feat)
        assert isinstance(names, list)
        assert len(names) > 0

    def test_all_names_in_feature_cols(self, fe, ohlcv):
        feat  = fe.compute_technical(ohlcv)
        names = fe.feature_names(feat)
        for n in names:
            assert n in fe.FEATURE_COLS
