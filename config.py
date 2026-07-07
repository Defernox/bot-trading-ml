"""
config.py — API Python de la configuration.

SOURCE DE VÉRITÉ UNIQUE : config/config.yaml (sections watchlists, thresholds,
notify, etf_no_insider, surveillance — migrées le 12/06/2026).
Ce module ne fait que charger le YAML et exposer les mêmes noms qu'avant :

    from config import WATCHLISTS, STOCKS, THRESHOLDS, NOTIFY, ...

Échec de chargement → exception immédiate et explicite (fail fast : un bot de
trading ne doit jamais démarrer avec une config partielle ou devinée).
"""

from pathlib import Path

import yaml

_CFG_PATH = Path(__file__).parent / "config" / "config.yaml"

try:
    _cfg = yaml.safe_load(_CFG_PATH.read_text(encoding="utf-8"))
except Exception as e:
    raise RuntimeError(f"config/config.yaml illisible : {e}") from e

_MISSING = [k for k in ("watchlists", "thresholds", "notify",
                        "etf_no_insider", "surveillance") if k not in _cfg]
if _MISSING:
    raise RuntimeError(f"config/config.yaml : sections manquantes {_MISSING}")

# ── Watchlists par secteur ───────────────────────────────────
WATCHLISTS: dict[str, list[str]] = {k: list(v) for k, v in _cfg["watchlists"].items()}

# Liste plate pour monitoring prix/volume/technique
STOCKS: list[str] = [t for tickers in WATCHLISTS.values() for t in tickers]

# Tickers sans insiders (ETFs et indices)
ETF_NO_INSIDER: set[str] = set(_cfg["etf_no_insider"])

# ── Seuils d'alerte ──────────────────────────────────────────
THRESHOLDS: dict = dict(_cfg["thresholds"])

# ── Notifications Discord (anti-spam) ────────────────────────
NOTIFY: dict = dict(_cfg["notify"])

# ── Paramètres généraux ──────────────────────────────────────
INSIDER_LOOKBACK_DAYS: int = int(_cfg["surveillance"]["insider_lookback_days"])

# ── Surcharge utilisateur (dashboard) ────────────────────────
# user_config.json est écrit par les pages Config & Watchlist du dashboard.
# Avant le 07/07/2026 ce fichier n'était lu par PERSONNE (réglages cosmétiques).
# Désormais, s'il existe, ses watchlists/seuils REMPLACENT ceux du YAML au
# démarrage du process — les réglages du dashboard deviennent effectifs après
# redémarrage du bot. Fichier corrompu → on l'ignore (repli sur le YAML),
# une config utilisateur cassée ne doit pas empêcher le bot de démarrer.
_USER_CFG_PATH = Path(__file__).parent / "user_config.json"
USER_INTERVALS: dict = {}   # {"fast_interval": min, "slow_interval": min} si définis
try:
    if _USER_CFG_PATH.exists():
        import json as _json
        _user = _json.loads(_USER_CFG_PATH.read_text(encoding="utf-8"))
        _wl = _user.get("watchlists")
        if isinstance(_wl, dict) and _wl:
            WATCHLISTS = {k: [str(t).upper() for t in v] for k, v in _wl.items()}
            STOCKS = [t for tickers in WATCHLISTS.values() for t in tickers]
        _th = _user.get("thresholds")
        if isinstance(_th, dict):
            THRESHOLDS.update(_th)
        USER_INTERVALS = {k: _user[k] for k in ("fast_interval", "slow_interval")
                          if isinstance(_user.get(k), (int, float)) and _user[k] > 0}
except Exception as _e:
    print(f"[config] user_config.json illisible — ignoré : {_e}")
