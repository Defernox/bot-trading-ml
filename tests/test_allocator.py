"""tests/test_allocator.py — logique pure de l'allocateur (Phase 1).

On teste régime, cibles et ordres de rééquilibrage (déterministe, sans réseau).
Le réseau (VIX, Alpaca) n'est pas testé en CI.
"""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import allocator as al


# ── Régime VIX ────────────────────────────────────────────────────────────────

def test_regime_thresholds():
    assert al.regime_from_vix(15.0) == "NORMAL"
    assert al.regime_from_vix(20.9) == "NORMAL"
    assert al.regime_from_vix(21.0) == "STRESS"
    assert al.regime_from_vix(27.9) == "STRESS"
    assert al.regime_from_vix(28.0) == "CRISIS"
    assert al.regime_from_vix(None) == "NORMAL"       # prudence
    assert al.regime_from_vix(float("nan")) == "NORMAL"


# ── Cibles ────────────────────────────────────────────────────────────────────
# Depuis le 07/07/2026, l'allocateur ne gère que sa poche : BUDGET_FRACTION (50 %)
# de l'equity — le reste du compte appartient au bot ML et au DCA.

def test_target_full_exposure_sums_to_half_equity():
    t = al.target_dollars(100_000, "NORMAL")
    assert t == {"SPY": 20_000, "IEF": 15_000, "GLD": 7_500, "DBC": 7_500}
    assert round(sum(t.values()), 2) == 100_000 * al.BUDGET_FRACTION


def test_target_stress_reduces_exposure():
    t = al.target_dollars(100_000, "STRESS")          # exposition 60 % de la poche
    assert round(sum(t.values()), 2) == 30_000        # 100k × 0.50 × 0.60
    assert t["SPY"] == 12_000                          # … × 0.40


def test_target_crisis_minimal():
    t = al.target_dollars(100_000, "CRISIS")          # exposition 25 % de la poche
    assert round(sum(t.values()), 2) == 12_500


# ── Ordres de rééquilibrage ───────────────────────────────────────────────────

def test_orders_from_empty_portfolio():
    target = al.target_dollars(100_000, "NORMAL")
    orders = al.rebalance_orders({}, target, 100_000)
    assert {o["ticker"] for o in orders} == {"SPY", "IEF", "GLD", "DBC"}
    assert all(o["side"] == "buy" for o in orders)
    assert sum(o["notional"] for o in orders) == 100_000 * al.BUDGET_FRACTION


def test_no_orders_within_drift_band():
    # portefeuille déjà à la cible → aucun ordre
    target = al.target_dollars(100_000, "NORMAL")
    assert al.rebalance_orders(dict(target), target, 100_000) == []


def test_small_drift_ignored():
    # SPY 1 000 $ sous la cible (1 % de l'equity < bande 3 %) → on ne touche pas
    target = al.target_dollars(100_000, "NORMAL")
    cur = dict(target)
    cur["SPY"] = target["SPY"] - 1_000
    assert al.rebalance_orders(cur, target, 100_000) == []


def test_large_drift_triggers_order():
    # SPY 10 000 $ sous la cible (10 % > bande) → ordre d'achat
    target = al.target_dollars(100_000, "NORMAL")
    cur = dict(target)
    cur["SPY"] = target["SPY"] - 10_000
    orders = al.rebalance_orders(cur, target, 100_000)
    assert len(orders) == 1
    assert orders[0]["ticker"] == "SPY" and orders[0]["side"] == "buy"
    assert orders[0]["notional"] == 10_000


def test_offuniverse_holding_never_touched():
    # Les positions HORS univers (bot ML, DCA…) ne sont JAMAIS liquidées :
    # elles appartiennent aux autres stratégies du même compte. (Inversé le
    # 07/07/2026 — avant, tout actif hors cible était vendu.)
    target = al.target_dollars(100_000, "NORMAL")     # seulement SPY/IEF/GLD/DBC
    cur = dict(target)
    cur["NVDA"] = 25_000.0                             # position du bot ML
    cur["VT"]   = 5_000.0                              # ETF du DCA
    orders = al.rebalance_orders(cur, target, 100_000)
    assert not [o for o in orders if o["ticker"] in ("NVDA", "VT")]


def test_overweight_triggers_sell():
    # un actif de l'univers au-dessus de sa cible (CRISIS → cibles réduites)
    # → vendre l'excédent seulement
    target = al.target_dollars(100_000, "CRISIS")     # 12,5 % investi
    cur = {"SPY": 40_000}                              # surexposé
    orders = al.rebalance_orders(cur, target, 100_000)
    spy = [o for o in orders if o["ticker"] == "SPY"][0]
    assert spy["side"] == "sell" and spy["notional"] == 40_000 - 5_000  # cible SPY=5k


# ── Déclencheur de rééquilibrage (Phase 2) ────────────────────────────────────

def test_rebalance_first_time():
    go, _ = al.should_rebalance({}, "NORMAL", date(2026, 6, 22))
    assert go is True


def test_rebalance_on_regime_change():
    st = {"last_rebalance": "2026-06-20", "last_regime": "NORMAL"}
    go, why = al.should_rebalance(st, "STRESS", date(2026, 6, 22))
    assert go is True and "régime" in why


def test_no_rebalance_same_regime_recent():
    st = {"last_rebalance": "2026-06-20", "last_regime": "NORMAL"}
    go, _ = al.should_rebalance(st, "NORMAL", date(2026, 6, 22))     # 2 jours
    assert go is False


def test_rebalance_after_min_days():
    st = {"last_rebalance": "2026-05-01", "last_regime": "NORMAL"}
    go, why = al.should_rebalance(st, "NORMAL", date(2026, 6, 22))   # ~52 jours
    assert go is True and "périodique" in why


# ── Hystérésis du régime (anti flip-flop) ─────────────────────────────────────

def test_hysteresis_holds_regime_in_buffer():
    assert al.regime_from_vix(20.0, "STRESS") == "STRESS"   # 19 ≤ 20 < 21 → reste STRESS
    assert al.regime_from_vix(20.0) == "NORMAL"             # sans prev → seuil net


def test_hysteresis_downgrades_past_buffer():
    assert al.regime_from_vix(18.0, "STRESS") == "NORMAL"   # < 19 → redescend
    assert al.regime_from_vix(27.0, "CRISIS") == "CRISIS"   # ≥ 26 → reste CRISIS
    assert al.regime_from_vix(25.0, "CRISIS") == "STRESS"   # < 26 → redescend en STRESS


def test_hysteresis_upgrades_immediately():
    assert al.regime_from_vix(29.0, "STRESS") == "CRISIS"   # montée nette, pas de buffer
    assert al.regime_from_vix(22.0, "NORMAL") == "STRESS"
