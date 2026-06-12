"""
filter.py — Scoring des signaux au runtime (PUR FILTRE, §13).

Le moteur (backtester/paper) appelle filter_signals() après le scan : seuls
les signaux avec probabilité ≥ ml_filter.min_proba sont conservés. Le ML ne
crée jamais de trade et ne touche jamais aux stops. Modèle absent ou erreur
→ AUCUN filtrage (la v1 règles pures reste le comportement de référence).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from momentum.cfg import get
from momentum.ml.dataset import FEATURES, compute_features

log = logging.getLogger("momentum.ml.filter")

_MODEL_CACHE: dict = {}


def _load_model(cfg: dict):
    path = Path(__file__).parent.parent.parent / get(
        cfg, "ml_filter.model_file", "data/momentum/ml_model.json")
    key = str(path)
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    if not path.exists():
        log.warning(f"Modèle ML absent ({path}) → filtre inactif")
        _MODEL_CACHE[key] = None
        return None
    try:
        import xgboost as xgb
        model = xgb.XGBClassifier()
        model.load_model(path)
        _MODEL_CACHE[key] = model
        log.info(f"Filtre ML chargé : {path}")
        return model
    except Exception as e:
        log.error(f"Chargement modèle ML impossible : {e} → filtre inactif")
        _MODEL_CACHE[key] = None
        return None


def filter_signals(signals: list, data: dict[str, pd.DataFrame],
                   date: pd.Timestamp, regime: str, cfg: dict) -> list:
    """Garde les signaux avec proba ≥ min_proba. Dégradation : liste intacte."""
    if not signals or not get(cfg, "ml_filter.enabled", False):
        return signals
    model = _load_model(cfg)
    if model is None:
        return signals
    thr = float(get(cfg, "ml_filter.min_proba", 0.55))
    kept = []
    for sig in signals:
        feats = compute_features(sig.ticker, sig.setup, data[sig.ticker],
                                 date, regime, data)
        if feats is None:
            continue
        proba = float(model.predict_proba(
            pd.DataFrame([feats])[FEATURES])[:, 1][0])
        if proba >= thr:
            kept.append(sig)
        else:
            log.debug(f"{date.date()} {sig.ticker}: rejeté par filtre ML ({proba:.2f})")
    return kept
