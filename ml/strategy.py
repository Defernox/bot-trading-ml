"""
ml/strategy.py — Règles de la stratégie ML (SOURCE UNIQUE live + backtest)
=========================================================================
Tout ce qui définit la STRATÉGIE est ici et dans la section `strategy:` de
config/config.yaml. ml_bot.py (live) et ml/backtest.py appellent les mêmes
fonctions : changer la stratégie = changer ce fichier ou la config, jamais la
plomberie (données, exécution, brokers, journaux).

Avant le 28/10/2026, le live et le backtest appliquaient des règles différentes
(seuil de stress sans effet, taille sur le cash au lieu du capital, aucune sortie
au bout de 20 jours en live, coupe-circuit de perte inactif) : le backtest ne
mesurait donc pas ce que le bot faisait.

Cycle d'une position :
  1. Signal à la clôture J (barres terminées) : proba ≥ entry_threshold(régime)
  2. Entrée à l'ouverture J+1, taille = position_capital(capital, régime) passée
     au RiskManager (Kelly fractionné, stop −8 %, objectif 2:1)
  3. Sortie : stop, objectif, ou max_hold_days jours calendaires (exit_reason)
  4. Plus aucune entrée si le drawdown du portefeuille ≥ max_drawdown_stop
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "config.yaml"


@dataclass(frozen=True)
class StrategyParams:
    # Cible du modèle
    forward_days:         int   = 5       # horizon (séances)
    target_threshold:     float = 0.01    # rendement à l'horizon pour y=1
    history_period:       str   = "2y"    # historique pour entraîner / calculer
    retrain_interval_h:   float = 24.0    # âge max d'un modèle avant ré-entraînement
    # Entrées
    min_probability:      float = 0.65    # seuil de proba (régime normal)
    max_positions:        int   = 12      # positions ML simultanées
    max_orders_per_cycle: int   = 3       # anti-rafale
    min_cash_reserve:     float = 0.10    # cash gardé, en fraction du capital
    min_order_notional:   float = 200.0   # ordre plus petit → non passé
    # Sorties
    max_hold_days:        int   = 20      # time-stop (jours calendaires)
    # Coupe-circuit
    max_drawdown_stop:    float = 0.15    # plus d'entrée si drawdown ≥ 15 %
    # Régime (section regime: de la config)
    vix_stress:           float = 21.0
    vix_crise:            float = 28.0
    stress_prob_bonus:    float = 0.05
    stress_size_mult:     float = 0.60

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "StrategyParams":
        cfg = cfg or {}
        merged = {**(cfg.get("regime") or {}), **(cfg.get("strategy") or {})}
        known = {f.name: f.type for f in fields(cls)}
        kwargs = {}
        for k, v in merged.items():
            if k in known and v is not None:
                default = getattr(cls, k)
                kwargs[k] = type(default)(v)
        return cls(**kwargs)


def load_params(config_path: Path | str = CONFIG_PATH) -> StrategyParams:
    """Paramètres de stratégie depuis config.yaml (défauts si absent/illisible)."""
    try:
        with open(config_path, encoding="utf-8") as f:
            return StrategyParams.from_config(yaml.safe_load(f) or {})
    except (OSError, yaml.YAMLError):
        return StrategyParams()


# ── Régime ────────────────────────────────────────────────────────────────────

def regime_rules(regime: str, p: StrategyParams) -> dict:
    """Effet d'un régime de marché sur les entrées.
    normal : standard · stress : seuil relevé + tailles réduites · crise : aucune entrée."""
    if regime == "crise":
        return {"regime": regime, "allow_new": False, "prob_bonus": 0.0, "size_mult": 0.0}
    if regime == "stress":
        return {"regime": regime, "allow_new": True,
                "prob_bonus": p.stress_prob_bonus, "size_mult": p.stress_size_mult}
    return {"regime": "normal", "allow_new": True, "prob_bonus": 0.0, "size_mult": 1.0}


def regime_from_vix(vix: Optional[float], p: StrategyParams) -> str:
    """Classement VIX seul (backtest historique ; le live ajoute la tendance)."""
    if vix is None or vix != vix:          # None ou NaN
        return "normal"
    if vix >= p.vix_crise:
        return "crise"
    if vix >= p.vix_stress:
        return "stress"
    return "normal"


# ── Entrées ───────────────────────────────────────────────────────────────────

def entry_threshold(p: StrategyParams, rules: dict) -> float:
    """Proba minimale pour entrer. Le bonus de stress S'AJOUTE au seuil (avant le
    28/10 il était absorbé par un second seuil interne au modèle → sans effet)."""
    return p.min_probability + float(rules.get("prob_bonus", 0.0))


def wants_entry(prob: Optional[float], p: StrategyParams, rules: dict) -> bool:
    if prob is None or prob != prob or not rules.get("allow_new", True):
        return False
    return prob >= entry_threshold(p, rules)


def position_capital(capital: float, rules: dict) -> float:
    """Capital servant au calcul de taille (Kelly) : le CAPITAL du compte
    (et non le cash restant), réduit en stress."""
    return max(0.0, float(capital)) * float(rules.get("size_mult", 1.0))


def entry_budget(cash: float, capital: float, p: StrategyParams) -> float:
    """Cash engageable en gardant la réserve minimale (fraction du capital)."""
    return float(cash) - p.min_cash_reserve * max(0.0, float(capital))


def kill_switch(drawdown: float, p: StrategyParams) -> bool:
    """True = plus aucune entrée (drawdown négatif, ex. −0.16 ≥ 15 %)."""
    return drawdown <= -abs(p.max_drawdown_stop)


# ── Sorties ───────────────────────────────────────────────────────────────────

def _as_date(x) -> date:
    if isinstance(x, str):                 # registre : "YYYY-MM-DD" ou ISO complet
        return date.fromisoformat(x[:10])
    if isinstance(x, datetime):
        return x.date()
    if hasattr(x, "date") and not isinstance(x, date):
        return x.date()
    return x


def held_days(entry_date, today) -> int:
    return (_as_date(today) - _as_date(entry_date)).days


def exit_reason(*, stop: float, take: float, entry_date, today,
                low: float, high: float, p: StrategyParams) -> Optional[str]:
    """Raison de sortie d'une position sur une barre (ou un prix : low=high=prix).
    Ordre : stop d'abord (prudent si stop et objectif sont tous deux touchés)."""
    if stop and low <= stop:
        return "stop_loss"
    if take and high >= take:
        return "take_profit"
    if held_days(entry_date, today) >= p.max_hold_days:
        return "time"
    return None
