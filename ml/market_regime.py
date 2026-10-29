"""
market_regime.py — Filtre de régime de marché basé sur le VIX
==============================================================
Adapte automatiquement l'agressivité du bot au niveau de stress du marché :

  VIX < vix_stress (21)         → NORMAL : comportement standard
  vix_stress ≤ VIX < vix_crise  → STRESS : seuil de probabilité relevé
                                   (+stress_prob_bonus) + tailles réduites
                                   (×stress_size_mult) — on ne prend que les
                                   signaux à forte conviction, plus petits.
  VIX ≥ vix_crise (28)          → CRISE  : AUCUNE nouvelle entrée, le bot
                                   gère uniquement les stops des positions.

Rationale (analyse 10/06/2026) : VIX 22 (+23% sur 1 mois), CPI en
réaccélération (4.17% YoY) avec publication imminente — le bot doit se
mettre en prudence tout seul autour des événements macro, sans intervention.

Usage :
    from ml.market_regime import get_regime
    reg = get_regime()
    # {"vix": 22.2, "regime": "stress", "prob_bonus": 0.05,
    #  "size_mult": 0.6, "allow_new": True}
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("market_regime")

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.yaml"

# Défauts si la section `regime:` est absente de config.yaml
DEFAULTS = {
    "vix_stress":        21.0,   # seuil régime STRESS
    "vix_crise":         28.0,   # seuil régime CRISE
    "stress_prob_bonus": 0.05,   # +5 pts sur le seuil de probabilité en stress
    "stress_size_mult":  0.60,   # tailles réduites à 60% en stress
}

_VIX_CACHE_TTL = 600.0           # 10 min — le régime n'a pas besoin du tick près
_vix_cache: dict = {"value": None, "ts": 0.0}


def _load_cfg() -> dict:
    try:
        import yaml
        cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
        return {**DEFAULTS, **(cfg.get("regime") or {})}
    except Exception:
        return dict(DEFAULTS)


def get_vix(force: bool = False) -> Optional[float]:
    """VIX spot via yfinance, cache 10 min. None si indisponible."""
    now = time.monotonic()
    if not force and _vix_cache["value"] is not None \
            and now - _vix_cache["ts"] < _VIX_CACHE_TTL:
        return _vix_cache["value"]
    try:
        import yfinance as yf
        vix = float(yf.Ticker("^VIX").fast_info.last_price)
        if vix <= 0:
            raise ValueError("VIX <= 0")
        _vix_cache.update(value=round(vix, 2), ts=now)
        return _vix_cache["value"]
    except Exception as e:
        log.debug(f"VIX indisponible : {e}")
        return _vix_cache["value"]   # dernière valeur connue (peut être None)


def classify(vix: Optional[float], cfg: Optional[dict] = None) -> str:
    """Classe le VIX en régime. VIX inconnu → 'normal' (pas de blocage aveugle)."""
    c = cfg or _load_cfg()
    if vix is None:
        return "normal"
    if vix >= c["vix_crise"]:
        return "crise"
    if vix >= c["vix_stress"]:
        return "stress"
    return "normal"


_TREND_CACHE_TTL = 600.0   # même logique que le VIX : 10 min suffisent
_trend_cache: dict = {"value": None, "ts": 0.0}

# Régime momentum (tendance SPX + VIX + hystérésis 3 j) → régime ml_bot
_TREND_MAP = {"BULL": "normal", "NEUTRE": "stress", "RISK_OFF": "crise"}


def _trend_regime() -> Optional[dict]:
    """
    Régime « tendance » via momentum.regime (Close/SMA200, SMA50/200, VIX,
    hystérésis 3 j — validé par walk-forward 2015-2026). None si indisponible
    ou désactivé (regime.use_trend_filter: false) → repli VIX-seul.
    """
    cfg = _load_cfg()
    if not cfg.get("use_trend_filter", True):
        return None
    now = time.monotonic()
    if _trend_cache["value"] is not None and now - _trend_cache["ts"] < _TREND_CACHE_TTL:
        return _trend_cache["value"]
    try:
        from momentum.cfg import load_config as _mom_cfg
        from momentum.regime import current_regime
        # Barres TERMINÉES : le bot décide en séance sur la clôture de la veille
        reg = current_regime(_mom_cfg(), completed_only=True)
        if reg.get("regime") not in _TREND_MAP:
            return None
        _trend_cache.update(value=reg, ts=now)
        return reg
    except Exception as e:
        log.debug(f"Filtre tendance indisponible ({e}) → VIX seul")
        return None


def get_regime(vix: Optional[float] = None) -> dict:
    """
    Régime courant + paramètres de prudence à appliquer par le bot.
      prob_bonus : à AJOUTER au seuil de probabilité minimal
      size_mult  : multiplicateur du capital passé au sizing
      allow_new  : False = aucune nouvelle entrée (crise)

    vix explicite → classification VIX-seul (déterministe, tests/simulation).
    Sans argument → régime TENDANCE+VIX de momentum.regime (BULL→normal,
    NEUTRE→stress, RISK_OFF→crise), repli VIX-seul si indisponible.
    """
    cfg = _load_cfg()
    source = "vix_only"
    if vix is not None:
        v = vix
        regime = classify(v, cfg)
    else:
        trend = _trend_regime()
        if trend is not None:
            v = trend.get("vix") or get_vix()
            regime = _TREND_MAP[trend["regime"]]
            source = f"trend+vix ({trend['regime']})"
        else:
            v = get_vix()
            regime = classify(v, cfg)
    params = {
        "normal": {"prob_bonus": 0.0,                      "size_mult": 1.0,                      "allow_new": True},
        "stress": {"prob_bonus": cfg["stress_prob_bonus"], "size_mult": cfg["stress_size_mult"], "allow_new": True},
        "crise":  {"prob_bonus": 1.0,                      "size_mult": 0.0,                      "allow_new": False},
    }[regime]
    return {"vix": v, "regime": regime, "source": source, **params}


if __name__ == "__main__":
    import json
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(json.dumps(get_regime(), indent=2, ensure_ascii=False))
