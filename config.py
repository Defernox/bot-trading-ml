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
