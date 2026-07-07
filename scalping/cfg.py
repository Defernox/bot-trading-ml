"""
cfg.py — Chargement de scalping/config.yaml.

Toute la stratégie est paramétrée ici ; le code ne contient aucun nombre
magique. `load_config()` retourne un dict ; `get(cfg, "a.b.c")` accède aux
clés imbriquées avec un défaut optionnel. (Même convention que momentum/.)
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

CONFIG_PATH = Path(__file__).parent / "config.yaml"


def load_config(path: Path | str | None = None) -> dict:
    """Charge le YAML de config (UTF-8). Lève si absent : pas de stratégie sans config."""
    p = Path(path) if path else CONFIG_PATH
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"Config invalide : {p}")
    return cfg


def get(cfg: dict, dotted: str, default: Any = None) -> Any:
    """Accès `get(cfg, 'risk.daily_stop_pct')` avec défaut."""
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def set_(cfg: dict, dotted: str, value: Any) -> dict:
    """Copie de la config avec `dotted` remplacé (tests de robustesse)."""
    out = copy.deepcopy(cfg)
    parts = dotted.split(".")
    node = out
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
    return out
