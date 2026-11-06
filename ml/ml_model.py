"""
ml/ml_model.py — Modèle ML pour les signaux de trading
=======================================================
Modèles : Random Forest (baseline) + XGBoost (production)
Validation : Walk-forward cross-validation (sans data leakage)
Sortie : signal (0/1) + probabilité de confiance + feature importance

Métriques calculées :
  - Précision directionnelle (accuracy sur les signaux)
  - Sharpe ratio sur backtest simulé
  - Max drawdown sur backtest
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.feature_selection import SelectKBest, f_classif
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, precision_score, recall_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

try:
    import xgboost as xgb
    XGB_AVAILABLE = True
except ImportError:
    XGB_AVAILABLE = False
    logging.getLogger("ml_model").warning("xgboost non disponible — RF uniquement")

log = logging.getLogger("ml_model")

from exploitation import chemins as _chemins  # noqa: E402
MODELS_DIR = _chemins.MODELES
MODELS_DIR.mkdir(parents=True, exist_ok=True)


# ── Métriques de backtest ──────────────────────────────────────────────────────

def sharpe_from_signals(
    signals: np.ndarray,
    forward_returns: np.ndarray,
    risk_free: float = 0.04,
) -> float:
    """
    Calcule le Sharpe ratio d'une stratégie long-only basée sur les signaux ML.

    Hypothèse simple : on investit 1 unité sur chaque signal=1,
    on ne fait rien sur signal=0.
    """
    strategy_returns = np.where(signals == 1, forward_returns, 0.0)
    if len(strategy_returns) < 2 or strategy_returns.std() == 0:
        return 0.0
    annual_factor = np.sqrt(252)
    excess = strategy_returns.mean() - risk_free / 252
    return float((excess / strategy_returns.std()) * annual_factor)


def max_drawdown_from_signals(
    signals: np.ndarray,
    forward_returns: np.ndarray,
) -> float:
    """Calcule le max drawdown cumulé de la stratégie."""
    strategy_returns = np.where(signals == 1, forward_returns, 0.0)
    cumulative = np.cumprod(1 + strategy_returns)
    peak = np.maximum.accumulate(cumulative)
    drawdown = (cumulative - peak) / peak
    return float(drawdown.min())


# ── Walk-Forward Validator ─────────────────────────────────────────────────────

class WalkForwardValidator:
    """
    Validation walk-forward temporelle avec fenêtre d'entraînement glissante.

    Principe :
      - Fenêtre d'entraînement : train_window barres
      - Fenêtre de test        : test_window barres
      - Gap anti-lookahead     : forward_days barres (= horizon de prédiction)
      - Pas de glissement      : step barres

    Exemple avec 5 ans de données daily, forward=5j :
      Fold 1 : train[0:504] → gap(5) → test[509:572]
      Fold 2 : train[21:525] → gap(5) → test[530:593]
      ...
    """

    def __init__(
        self,
        train_window: int = 504,   # 2 ans
        test_window:  int = 63,    # 3 mois
        step:         int = 21,    # avance mensuelle
        gap:          int = 5,     # séparation anti-lookahead
        n_folds:      int = 12,
    ):
        self.train_window = train_window
        self.test_window  = test_window
        self.step         = step
        self.gap          = gap
        self.n_folds      = n_folds

    def split(
        self, X: pd.DataFrame, y: pd.Series
    ) -> list[tuple[np.ndarray, np.ndarray]]:
        """
        Génère les indices train/test pour chaque fold.

        Returns:
            Liste de (train_indices, test_indices)
        """
        n = len(X)
        splits = []

        # Trouver le début de la première fenêtre de test
        test_start = self.train_window + self.gap

        for fold in range(self.n_folds):
            train_end   = test_start - self.gap
            train_start = max(0, train_end - self.train_window)
            test_end    = min(n, test_start + self.test_window)

            if test_end > n or train_end <= train_start or train_end > n:
                break

            train_idx = np.arange(train_start, train_end)
            test_idx  = np.arange(test_start, test_end)

            splits.append((train_idx, test_idx))
            test_start += self.step

        log.info(f"Walk-forward : {len(splits)} folds générés")
        return splits


# ── Modèle ML ─────────────────────────────────────────────────────────────────

class MLModel:
    """
    Encapsule Random Forest + XGBoost avec pipeline sklearn.

    Usage :
        model = MLModel(model_type="xgb")
        metrics = model.walk_forward_validate(X, y, forward_returns)
        model.train(X, y)
        signals, probas = model.predict(X_new)
        model.save("NVDA")
    """

    def __init__(
        self,
        model_type: str = "xgb",    # "xgb", "logit" ou "rf"
        n_features:  int = 20,       # SelectKBest
        signal_threshold: float = 0.65,
    ):
        if model_type in ("rf", "logit"):
            self.model_type = model_type
        else:
            self.model_type = "xgb" if XGB_AVAILABLE else "rf"
        self.n_features        = n_features
        self.signal_threshold  = signal_threshold
        self.pipeline:  Optional[Pipeline]  = None
        self.feature_names_in: Optional[list[str]] = None
        self._trained = False

    # ── Construction du pipeline ───────────────────────────────────────────

    def _build_pipeline(self) -> Pipeline:
        if self.model_type == "logit":
            # Régression logistique du rejeu du mémoire (rejeu_memoire/signals.py) :
            # même pipeline scaler + SelectKBest(20) que XGBoost, mêmes réglages.
            estimator = LogisticRegression(max_iter=2000, C=1.0)
        elif self.model_type == "xgb" and XGB_AVAILABLE:
            estimator = xgb.XGBClassifier(
                n_estimators    = 300,
                max_depth       = 4,
                learning_rate   = 0.05,
                subsample       = 0.8,
                colsample_bytree= 0.8,
                eval_metric     = "logloss",
                random_state    = 42,
                n_jobs          = -1,
            )
        else:
            estimator = RandomForestClassifier(
                n_estimators = 300,
                max_depth    = 8,
                min_samples_leaf = 20,
                class_weight = "balanced",
                random_state = 42,
                n_jobs       = -1,
            )

        k = min(self.n_features, 999)   # SelectKBest ne peut pas dépasser n_features
        return Pipeline([
            ("scaler",   StandardScaler()),
            ("selector", SelectKBest(f_classif, k=k)),
            ("model",    estimator),
        ])

    # ── Entraînement ──────────────────────────────────────────────────────

    def train(self, X: pd.DataFrame, y: pd.Series) -> "MLModel":
        """
        Entraîne le modèle sur la totalité des données fournies.

        Args:
            X : DataFrame features (de FeatureEngineer.build_feature_matrix)
            y : Series 0/1

        Returns:
            self (chaînable)
        """
        if X.empty or y.empty:
            raise ValueError("Données d'entraînement vides")

        self.feature_names_in = list(X.columns)
        # Ajuster k au nombre de features disponibles
        n_avail = X.shape[1]
        self.pipeline = self._build_pipeline()
        self.pipeline.named_steps["selector"].k = min(self.n_features, n_avail)

        X_arr = X.values.astype(float)
        y_arr = y.values.astype(int)

        log.info(
            f"Entraînement {self.model_type.upper()} : "
            f"{X_arr.shape[0]} échantillons × {X_arr.shape[1]} features | "
            f"signal=1 : {y_arr.mean():.1%}"
        )
        import warnings
        with warnings.catch_warnings():
            # Colonnes constantes attendues (ex. volume absent sur le forex) :
            # SelectKBest les écarte, inutile de polluer la console à chaque fit.
            warnings.filterwarnings("ignore", message=".*are constant.*", category=UserWarning)
            warnings.filterwarnings("ignore", message="invalid value encountered in divide",
                                    category=RuntimeWarning)
            self.pipeline.fit(X_arr, y_arr)
        self._trained = True
        log.info("  ✓ Modèle entraîné")
        return self

    # ── Prédiction ────────────────────────────────────────────────────────

    def predict(
        self, X: pd.DataFrame
    ) -> tuple[np.ndarray, np.ndarray]:
        """
        Prédit les signaux pour de nouvelles données.

        Args:
            X : DataFrame features (mêmes colonnes qu'à l'entraînement)

        Returns:
            (signals, probas) :
              signals : array int 0/1 (1 = signal BUY)
              probas  : array float [0,1] (probabilité de confiance)
        """
        if not self._trained or self.pipeline is None:
            raise RuntimeError("Modèle non entraîné — appeler .train() d'abord")

        # Aligner les colonnes
        if self.feature_names_in:
            for col in self.feature_names_in:
                if col not in X.columns:
                    X = X.copy()
                    X[col] = 0.0
            X = X[self.feature_names_in]

        X_arr  = X.fillna(0).values.astype(float)
        probas = self.pipeline.predict_proba(X_arr)[:, 1]
        signals = (probas >= self.signal_threshold).astype(int)
        return signals, probas

    def predict_latest(
        self, X: pd.DataFrame
    ) -> tuple[int, float]:
        """Retourne le signal + probabilité pour la dernière ligne du DataFrame."""
        signals, probas = self.predict(X.iloc[[-1]])
        return int(signals[0]), float(probas[0])

    # ── Walk-Forward Validation ────────────────────────────────────────────

    def walk_forward_validate(
        self,
        X: pd.DataFrame,
        y: pd.Series,
        forward_returns: Optional[pd.Series] = None,
        validator: Optional[WalkForwardValidator] = None,
    ) -> dict:
        """
        Évalue le modèle par walk-forward cross-validation.

        Args:
            X               : features
            y               : cible 0/1
            forward_returns : rendements réels (pour Sharpe + drawdown)
            validator       : WalkForwardValidator personnalisé

        Returns:
            dict de métriques agrégées par fold + moyennes.
        """
        if validator is None:
            validator = WalkForwardValidator(n_folds=12)

        splits = validator.split(X, y)
        if not splits:
            return {"error": "Pas assez de données pour la validation walk-forward"}

        fold_metrics = []
        all_signals  = []
        all_fwd_ret  = []

        for fold_idx, (train_idx, test_idx) in enumerate(splits):
            X_train, X_test = X.iloc[train_idx], X.iloc[test_idx]
            y_train, y_test = y.iloc[train_idx], y.iloc[test_idx]

            if y_train.nunique() < 2:
                log.debug(f"Fold {fold_idx+1} : une seule classe en train — skipped")
                continue

            # Clone du pipeline pour ce fold
            fold_model = MLModel(
                model_type=self.model_type,
                n_features=self.n_features,
                signal_threshold=self.signal_threshold,
            )
            fold_model.train(X_train, y_train)
            signals_fold, probas_fold = fold_model.predict(X_test)

            acc  = accuracy_score(y_test, signals_fold)
            prec = precision_score(y_test, signals_fold, zero_division=0)
            rec  = recall_score(y_test, signals_fold, zero_division=0)

            fold_m: dict = {
                "fold":      fold_idx + 1,
                "n_train":   len(train_idx),
                "n_test":    len(test_idx),
                "accuracy":  round(acc,  4),
                "precision": round(prec, 4),
                "recall":    round(rec,  4),
            }

            if forward_returns is not None:
                fwd = forward_returns.iloc[test_idx].values
                sharpe = sharpe_from_signals(signals_fold, fwd)
                dd     = max_drawdown_from_signals(signals_fold, fwd)
                fold_m["sharpe"]   = round(sharpe, 3)
                fold_m["max_dd"]   = round(dd, 4)
                all_signals.extend(signals_fold.tolist())
                all_fwd_ret.extend(fwd.tolist())

            fold_metrics.append(fold_m)
            log.info(
                f"  Fold {fold_idx+1:02d} | acc={acc:.2%} | prec={prec:.2%} | rec={rec:.2%}"
                + (f" | Sharpe={fold_m.get('sharpe', '?')}" if forward_returns is not None else "")
            )

        if not fold_metrics:
            return {"error": "Aucun fold valide"}

        # Moyennes agrégées
        avg: dict = {"folds": fold_metrics, "n_folds": len(fold_metrics)}
        for key in ["accuracy", "precision", "recall", "sharpe", "max_dd"]:
            vals = [f[key] for f in fold_metrics if key in f]
            if vals:
                avg[f"mean_{key}"] = round(float(np.mean(vals)), 4)
                avg[f"std_{key}"]  = round(float(np.std(vals)), 4)

        # Sharpe global
        if all_signals and all_fwd_ret:
            avg["global_sharpe"] = round(
                sharpe_from_signals(np.array(all_signals), np.array(all_fwd_ret)), 3
            )
            avg["global_max_dd"] = round(
                max_drawdown_from_signals(np.array(all_signals), np.array(all_fwd_ret)), 4
            )

        log.info(
            f"\nWalk-forward ({len(fold_metrics)} folds) : "
            f"acc={avg.get('mean_accuracy','?'):.2%} | "
            f"Sharpe={avg.get('global_sharpe','N/A')}"
        )
        return avg

    # ── Feature importance ────────────────────────────────────────────────

    def feature_importance(self) -> dict[str, float]:
        """
        Retourne l'importance des features (après sélection SelectKBest).

        Returns:
            dict {feature_name: importance} trié par ordre décroissant.
        """
        if not self._trained or self.pipeline is None:
            return {}

        selector = self.pipeline.named_steps["selector"]
        model    = self.pipeline.named_steps["model"]

        # Indices des features sélectionnées
        selected_mask = selector.get_support()
        if self.feature_names_in:
            selected_names = [
                n for n, s in zip(self.feature_names_in, selected_mask) if s
            ]
        else:
            selected_names = [f"f{i}" for i, s in enumerate(selected_mask) if s]

        # Importances du modèle
        if hasattr(model, "feature_importances_"):
            importances = model.feature_importances_
        elif hasattr(model, "coef_"):            # logit : |coefficient| (variables standardisées)
            importances = np.abs(np.asarray(model.coef_)[0])
        else:
            return {}

        result = dict(zip(selected_names, importances.tolist()))
        return dict(sorted(result.items(), key=lambda x: x[1], reverse=True))

    # ── Sauvegarde / Chargement ────────────────────────────────────────────

    def save(self, ticker: str) -> Path:
        """
        Sauvegarde le modèle entraîné dans models/<ticker>_<type>.joblib
        et les métadonnées dans models/<ticker>_<type>_meta.json.

        Returns:
            Chemin du fichier sauvegardé.
        """
        if not self._trained:
            raise RuntimeError("Modèle non entraîné")

        path = MODELS_DIR / f"{ticker}_{self.model_type}.joblib"
        joblib.dump({
            "pipeline":          self.pipeline,
            "feature_names_in":  self.feature_names_in,
            "signal_threshold":  self.signal_threshold,
            "model_type":        self.model_type,
        }, path)

        # Métadonnées lisibles
        meta_path = MODELS_DIR / f"{ticker}_{self.model_type}_meta.json"
        meta_path.write_text(json.dumps({
            "ticker":            ticker,
            "model_type":        self.model_type,
            "signal_threshold":  self.signal_threshold,
            "n_features_in":     len(self.feature_names_in or []),
            "feature_names":     self.feature_names_in,
            "saved_at":          datetime.now(timezone.utc).isoformat(),
        }, indent=2))

        log.info(f"Modèle sauvegardé : {path}")
        return path

    @classmethod
    def load(cls, ticker: str, model_type: str = "xgb") -> "MLModel":
        """
        Charge un modèle préalablement sauvegardé.

        Args:
            ticker     : symbole (ex: "NVDA")
            model_type : "xgb" ou "rf"

        Returns:
            Instance MLModel prête à prédire.
        """
        path = MODELS_DIR / f"{ticker}_{model_type}.joblib"
        if not path.exists():
            raise FileNotFoundError(f"Modèle introuvable : {path}")

        data = joblib.load(path)
        obj  = cls(model_type=model_type, signal_threshold=data["signal_threshold"])
        obj.pipeline          = data["pipeline"]
        obj.feature_names_in  = data["feature_names_in"]
        obj._trained          = True

        log.info(f"Modèle chargé : {path}")
        return obj


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))

    from ml.data_pipeline import DataPipeline
    from ml.feature_engineering import FeatureEngineer

    print("=" * 60)
    print("  MLModel — Test Walk-Forward sur NVDA")
    print("=" * 60)

    pipeline = DataPipeline()
    fe       = FeatureEngineer()

    print("\n[1] Données NVDA 3 ans...")
    df = pipeline.fetch_ohlcv("NVDA", period="3y")
    print(f"  {len(df)} barres")

    print("\n[2] Feature engineering...")
    X, y = fe.build_feature_matrix(df, forward_days=5, threshold=0.01)
    # Récupérer les rendements forward pour Sharpe
    feat = fe.compute_technical(df)
    feat = fe.compute_target(feat)
    fwd_ret = feat["forward_return"].reindex(X.index)
    print(f"  X={X.shape}, y balance={y.mean():.1%}")

    print("\n[3] Walk-forward validation (XGBoost)...")
    model = MLModel(model_type="xgb" if XGB_AVAILABLE else "rf", signal_threshold=0.55)
    metrics = model.walk_forward_validate(X, y, forward_returns=fwd_ret)
    print("\n  Résultats :")
    for k, v in metrics.items():
        if not isinstance(v, list):
            print(f"    {k}: {v}")

    print("\n[4] Entraînement final + prédiction...")
    model.train(X, y)
    signal, proba = model.predict_latest(X)
    print(f"  Dernier signal : {signal} | Probabilité : {proba:.3f}")

    print("\n[5] Feature importance (top 10)...")
    imp = model.feature_importance()
    for feat_name, score in list(imp.items())[:10]:
        print(f"    {feat_name:<25} {score:.4f}")

    print("\n[6] Sauvegarde...")
    path = model.save("NVDA_test")
    print(f"  Sauvegardé : {path}")

    print("\n✅ MLModel OK")
