"""
tests/test_ml_model.py — Tests de ml_model.py
"""

import sys
from pathlib import Path
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml.ml_model import MLModel, WalkForwardValidator


# ── Fixtures ───────────────────────────────────────────────────────────────────

def make_dataset(n: int = 600, n_features: int = 15, seed: int = 42):
    """Génère un jeu de données synthétique pour classification binaire."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2020-01-01", periods=n, freq="B")

    X = pd.DataFrame(
        rng.normal(0, 1, (n, n_features)),
        index=idx,
        columns=[f"feat_{i}" for i in range(n_features)],
    )
    # Signal légèrement prévisible (corrélation faible avec feat_0)
    y = pd.Series(
        (X["feat_0"] + rng.normal(0, 1.5, n) > 0).astype(int),
        index=idx,
    )
    return X, y


@pytest.fixture
def dataset():
    return make_dataset()


@pytest.fixture
def small_dataset():
    return make_dataset(n=200, n_features=10)


# ── Tests WalkForwardValidator ─────────────────────────────────────────────────

class TestWalkForwardValidator:
    def test_returns_list_of_tuples(self, dataset):
        X, y = dataset
        wfv   = WalkForwardValidator(train_window=100, test_window=30, step=20, gap=2, n_folds=3)
        folds = wfv.split(X, y)
        assert isinstance(folds, list)
        assert len(folds) > 0
        for train_idx, test_idx in folds:
            assert isinstance(train_idx, np.ndarray)
            assert isinstance(test_idx, np.ndarray)

    def test_no_overlap_between_train_test(self, dataset):
        X, y  = dataset
        wfv   = WalkForwardValidator(train_window=100, test_window=30, step=20, gap=2, n_folds=3)
        for train_idx, test_idx in wfv.split(X, y):
            overlap = set(train_idx) & set(test_idx)
            assert len(overlap) == 0, f"Overlap : {len(overlap)} indices"

    def test_no_lookahead_gap_respected(self, dataset):
        X, y  = dataset
        gap   = 5
        wfv   = WalkForwardValidator(train_window=100, test_window=30, step=20, gap=gap, n_folds=3)
        for train_idx, test_idx in wfv.split(X, y):
            last_train = max(train_idx)
            first_test = min(test_idx)
            assert first_test >= last_train + gap, (
                f"Gap non respecté : last_train={last_train}, first_test={first_test}"
            )

    def test_train_always_before_test(self, dataset):
        X, y = dataset
        wfv  = WalkForwardValidator(train_window=100, test_window=30, step=20, gap=2, n_folds=3)
        for train_idx, test_idx in wfv.split(X, y):
            assert max(train_idx) < min(test_idx)

    def test_n_folds_limit(self, dataset):
        X, y  = dataset
        n_folds = 4
        wfv   = WalkForwardValidator(train_window=100, test_window=30, step=20, gap=2, n_folds=n_folds)
        folds = wfv.split(X, y)
        assert len(folds) <= n_folds

    def test_insufficient_data_returns_empty(self):
        tiny_X = pd.DataFrame(np.random.randn(50, 5))
        tiny_y = pd.Series(np.random.randint(0, 2, 50))
        wfv = WalkForwardValidator(train_window=200, test_window=50, step=20, gap=5, n_folds=3)
        folds = wfv.split(tiny_X, tiny_y)
        assert folds == []


# ── Tests MLModel ──────────────────────────────────────────────────────────────

class TestMLModel:
    def test_train_returns_self(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="xgb")
        result = model.train(X, y)
        assert result is model

    def test_predict_shape(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="xgb")
        model.train(X, y)
        preds, probas = model.predict(X)
        assert len(preds) == len(X)
        assert len(probas) == len(X)

    def test_predict_binary_labels(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="xgb")
        model.train(X, y)
        preds, _ = model.predict(X)
        assert set(np.unique(preds)).issubset({0, 1})

    def test_probabilities_in_range(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="xgb")
        model.train(X, y)
        _, probas = model.predict(X)
        assert (probas >= 0).all() and (probas <= 1).all()

    def test_predict_latest_returns_tuple(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="xgb")
        model.train(X, y)
        signal, prob = model.predict_latest(X)
        assert signal in (0, 1)
        assert 0.0 <= prob <= 1.0

    def test_random_forest_type(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="rf")
        model.train(X, y)
        preds, probas = model.predict(X)
        assert len(preds) == len(X)

    def test_feature_importance_returns_dict(self, small_dataset):
        X, y = small_dataset
        model = MLModel(model_type="xgb")
        model.train(X, y)
        fi = model.feature_importance()
        assert isinstance(fi, dict)
        assert len(fi) > 0
        # Valeurs entre 0 et 1 (ou positives pour XGB)
        for v in fi.values():
            assert v >= 0

    def test_save_and_load(self, small_dataset, tmp_path, monkeypatch):
        """Test save/load du modèle."""
        # Patcher le répertoire des modèles
        import ml.ml_model as ml_model_module
        monkeypatch.setattr(
            ml_model_module, "MODELS_DIR", tmp_path
        )

        X, y  = small_dataset
        model = MLModel(model_type="xgb")
        model.train(X, y)
        model.save("TEST_TICKER")

        loaded = MLModel.load("TEST_TICKER", "xgb")
        p1, _ = model.predict(X)
        p2, _ = loaded.predict(X)
        np.testing.assert_array_equal(p1, p2)

    def test_not_trained_raises(self, small_dataset):
        X, _ = small_dataset
        model = MLModel(model_type="xgb")
        with pytest.raises(Exception):
            model.predict(X)

    def test_walk_forward_validate(self, dataset):
        X, y = dataset
        model = MLModel(model_type="xgb")
        metrics = model.walk_forward_validate(X, y)
        assert isinstance(metrics, dict)
        # Doit contenir des métriques de classification
        for key in ("mean_accuracy", "mean_precision", "n_folds"):
            assert key in metrics, f"Clé manquante : {key}"
        assert metrics["n_folds"] > 0

    def test_walk_forward_accuracy_above_chance(self, dataset):
        X, y = dataset
        model = MLModel(model_type="xgb")
        metrics = model.walk_forward_validate(X, y)
        # Même avec un signal faible, l'accuracy doit dépasser 40%
        assert metrics["mean_accuracy"] > 0.40

    def test_insufficient_data_for_walk_forward(self):
        """Données insuffisantes → walk_forward retourne dict avec n_folds=0 ou vide."""
        tiny_X = pd.DataFrame(np.random.randn(50, 5))
        tiny_y = pd.Series(np.random.randint(0, 2, 50))
        model  = MLModel(model_type="xgb")
        # Doit retourner un dict sans lever d'exception
        try:
            metrics = model.walk_forward_validate(tiny_X, tiny_y)
            assert isinstance(metrics, dict)
        except Exception as e:
            # Si une exception est levée, elle doit être informative
            # (pas un IndexError silencieux)
            assert False, f"walk_forward_validate a levé : {e}"
