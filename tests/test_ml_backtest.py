"""tests/test_ml_backtest.py — logique pure du backtester ML.

On teste les briques déterministes (filtre de régime, verdict d'acceptation).
Le walk-forward anti-look-ahead repose sur `WalkForwardValidator` (testé par
ailleurs) ; la simulation complète est vérifiée par un run manuel, pas en CI
(elle entraîne des centaines de modèles → trop lente pour la suite).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml import backtest as bt


# ── Filtre de régime VIX ──────────────────────────────────────────────────────

def test_regime_normal():
    allowed, bonus, mult = bt._regime(15.0)
    assert allowed and bonus == 0.0 and mult == 1.0


def test_regime_stress():
    allowed, bonus, mult = bt._regime(24.0)         # 21 ≤ VIX < 28
    assert allowed and bonus == 0.05 and mult == 0.6


def test_regime_crisis_blocks_entries():
    allowed, bonus, mult = bt._regime(31.0)         # VIX ≥ 28
    assert allowed is False and mult == 0.0


def test_regime_nan_defaults_normal():
    allowed, bonus, mult = bt._regime(float("nan"))
    assert allowed and bonus == 0.0 and mult == 1.0


# ── Verdict d'acceptation ─────────────────────────────────────────────────────

def _metrics(sharpe, max_dd, pf, cagr, bench):
    return {"sharpe": sharpe, "max_dd": max_dd, "profit_factor": pf,
            "cagr": cagr, "benchmark_cagr": bench}


def test_acceptance_all_pass():
    checks = bt.acceptance(_metrics(1.2, 0.15, 1.5, 0.18, 0.14))
    assert checks["ALL_PASS"] is True


def test_acceptance_fails_on_low_sharpe():
    checks = bt.acceptance(_metrics(0.6, 0.15, 1.5, 0.18, 0.14))
    assert checks["sharpe >= 1.0"] is False
    assert checks["ALL_PASS"] is False


def test_acceptance_fails_if_below_benchmark():
    checks = bt.acceptance(_metrics(1.2, 0.15, 1.5, 0.10, 0.14))
    assert checks["bat le benchmark"] is False
    assert checks["ALL_PASS"] is False


def test_acceptance_no_benchmark_is_ok():
    checks = bt.acceptance(_metrics(1.2, 0.15, 1.5, 0.18, None))
    assert checks["bat le benchmark"] is True
