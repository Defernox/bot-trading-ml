"""
model.py — Entraînement XGBoost + validation temporelle stricte (§13).

Splits par DATE de signal (aucune fuite) :
  train ≤ ml_filter.train_end (2021) · validation → val_end (2022-2023) · test ensuite (2024+)
Purge : on retire de chaque split les signaux dont la fenêtre de label
(45 j de bourse ≈ 65 j calendaires) chevauche le split suivant.

Rapport : AUC val/test, précision par décile de probabilité (test), et
amélioration de l'expectancy en R sur le test set avec le filtre vs sans.
Modèle sauvegardé : data/momentum/ml_model.json (+ ml_meta.json).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np
import pandas as pd

from momentum.cfg import get
from momentum.ml.dataset import FEATURES

log = logging.getLogger("momentum.ml.model")

OUT_DIR = Path(__file__).parent.parent.parent / "data" / "momentum"


def temporal_split(df: pd.DataFrame, cfg: dict
                   ) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Split temporel strict avec purge anti-chevauchement de labels."""
    train_end = pd.Timestamp(get(cfg, "ml_filter.train_end", "2021-12-31"))
    val_end = pd.Timestamp(get(cfg, "ml_filter.val_end", "2023-12-31"))
    purge = pd.Timedelta(days=int(get(cfg, "ml_filter.purge_days", 65)))
    d = df["date"]
    train = df[d <= train_end - purge]
    val = df[(d > train_end) & (d <= val_end - purge)]
    test = df[d > val_end]
    return train, val, test


def train_model(df: pd.DataFrame, cfg: dict) -> dict:
    """Entraîne, évalue et sauvegarde le modèle. Retourne le rapport complet."""
    import xgboost as xgb
    from sklearn.metrics import roc_auc_score

    train, val, test = temporal_split(df, cfg)
    log.info(f"Splits : train {len(train)} · val {len(val)} · test {len(test)}")
    if min(len(train), len(val), len(test)) < 100:
        raise RuntimeError("Pas assez de signaux par split — élargir l'historique")

    X_tr, y_tr = train[FEATURES], train["label"]
    X_va, y_va = val[FEATURES], val["label"]
    X_te, y_te = test[FEATURES], test["label"]

    model = xgb.XGBClassifier(
        n_estimators=400, max_depth=4, learning_rate=0.05,
        subsample=0.8, colsample_bytree=0.8, min_child_weight=20,
        eval_metric="auc", early_stopping_rounds=40,
        random_state=int(get(cfg, "backtest.seed", 42)),
    )
    model.fit(X_tr, y_tr, eval_set=[(X_va, y_va)], verbose=False)

    p_va = model.predict_proba(X_va)[:, 1]
    p_te = model.predict_proba(X_te)[:, 1]
    auc_va = float(roc_auc_score(y_va, p_va))
    auc_te = float(roc_auc_score(y_te, p_te))

    # Précision par décile de probabilité (test)
    test = test.copy()
    test["proba"] = p_te
    test["decile"] = pd.qcut(test["proba"], 10, labels=False, duplicates="drop")
    deciles = test.groupby("decile").agg(
        proba_moy=("proba", "mean"), taux_win=("label", "mean"),
        r_moyen=("realized_r", "mean"), n=("label", "size")).round(3)

    # Expectancy en R avec/sans filtre sur le TEST set
    thr = float(get(cfg, "ml_filter.min_proba", 0.55))
    kept = test[test["proba"] >= thr]
    base_r = float(test["realized_r"].mean())
    filt_r = float(kept["realized_r"].mean()) if len(kept) else float("nan")

    # Sauvegarde
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    model_path = OUT_DIR / "ml_model.json"
    model.save_model(model_path)
    meta = {
        "features": FEATURES, "min_proba": thr,
        "train_end": str(get(cfg, "ml_filter.train_end")),
        "val_end": str(get(cfg, "ml_filter.val_end")),
        "auc_val": round(auc_va, 4), "auc_test": round(auc_te, 4),
        "expectancy_r_test_sans_filtre": round(base_r, 3),
        "expectancy_r_test_avec_filtre": round(filt_r, 3) if not np.isnan(filt_r) else None,
        "signaux_test": len(test), "signaux_gardes": int(len(kept)),
        "best_iteration": int(model.best_iteration or 0),
    }
    (OUT_DIR / "ml_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info(f"Modèle → {model_path}")

    importance = pd.Series(model.feature_importances_, index=FEATURES) \
        .sort_values(ascending=False).round(3)
    return {"meta": meta, "deciles": deciles, "importance": importance}


def render_report(report: dict) -> str:
    meta = report["meta"]
    keep_pct = meta["signaux_gardes"] / max(meta["signaux_test"], 1)
    lines = [
        "=" * 58,
        "  ML v2 — Filtre de probabilité (triple barrière +2R/−1R/45j)",
        "=" * 58,
        f"  AUC validation (2022-23) : {meta['auc_val']:.3f}",
        f"  AUC test (2024+)         : {meta['auc_test']:.3f}",
        f"  Expectancy R test SANS   : {meta['expectancy_r_test_sans_filtre']:+.3f}",
        f"  Expectancy R test AVEC   : "
        + (f"{meta['expectancy_r_test_avec_filtre']:+.3f}"
           if meta['expectancy_r_test_avec_filtre'] is not None else "n/a"),
        f"  Signaux gardés (≥ {meta['min_proba']}) : "
        f"{meta['signaux_gardes']}/{meta['signaux_test']} ({keep_pct:.0%})",
        "-" * 58,
        "  Précision par décile (test) :",
        report["deciles"].to_string(),
        "-" * 58,
        "  Importance des features :",
        report["importance"].to_string(),
        "=" * 58,
    ]
    return "\n".join(lines)
