"""Tests risk manager momentum — sizing, plafonds, kill-switch, interdictions."""

import pandas as pd
import pytest

from momentum.cfg import load_config
from momentum.portfolio import Portfolio, Position
from momentum.regime import BULL, NEUTRE, RISK_OFF
from momentum.risk import (KillSwitchState, RiskViolation, check_caps,
                           entries_allowed, max_positions, position_size,
                           update_kill_switch)


@pytest.fixture
def cfg():
    """Config avec les paramètres testés PINNÉS — les tests vérifient les
    mécanismes, pas les valeurs tunées de config.yaml (qui peuvent évoluer)."""
    from momentum.cfg import set_
    c = load_config()
    for k, v in {"risk.risk_per_trade": 0.008, "risk.max_positions": 8,
                 "risk.max_positions_bull": 10, "risk.max_position_pct": 0.12,
                 "risk.max_sector_pct": 0.30, "risk.bull_extra_dd_max": 0.05,
                 "kill_switch.dd_half": 0.12, "kill_switch.dd_flat": 0.18,
                 "kill_switch.daily_loss_limit": 0.03}.items():
        c = set_(c, k, v)
    return c


def _pos(ticker="AAA", entry=100.0, shares=10, stop=90.0, sector="tech"):
    return Position(ticker=ticker, setup="A", entry_date="2024-01-02",
                    entry_price=entry, shares=shares, stop=stop,
                    initial_risk=entry - stop, highest_close=entry, sector=sector)


# ---------- sizing ----------

def test_sizing_formula(cfg):
    # equity 100k, risque 0.8% = 800 $, distance au stop 8 $ → 100 actions (10k < plafond 12k)
    assert position_size(100_000, 100.0, 92.0, cfg) == 100


def test_sizing_caps_at_12_pct(cfg):
    # stop très serré → la formule donnerait une position énorme → plafond 12 %
    shares = position_size(100_000, 100.0, 99.9, cfg)
    assert shares * 100.0 <= 100_000 * 0.12 + 1e-6


def test_sizing_neutral_mult(cfg):
    full = position_size(100_000, 100.0, 92.0, cfg, size_mult=1.0)
    reduced = position_size(100_000, 100.0, 92.0, cfg, size_mult=0.75)
    assert reduced == int(full * 0.75)


def test_sizing_rejects_short(cfg):
    with pytest.raises(RiskViolation):
        position_size(100_000, 100.0, 105.0, cfg)   # stop > entrée = short interdit


# ---------- plafonds ----------

def test_max_positions_by_regime(cfg):
    assert max_positions(NEUTRE, 0.0, cfg) == 8
    assert max_positions(BULL, 0.02, cfg) == 10     # BULL + DD < 5 %
    assert max_positions(BULL, 0.08, cfg) == 8      # BULL mais DD > 5 %


def test_no_leverage(cfg):
    pf = Portfolio(cash=5_000.0)
    pf.equity_peak = 5_000.0
    # achat de 10k avec 5k de cash → refusé (pas de levier)
    assert not check_caps(pf, "AAA", 10_000.0, "tech", {}, 1.0, cfg)


def test_sector_cap(cfg):
    pf = Portfolio(cash=70_000.0)
    pf.positions["AAA"] = _pos("AAA", shares=300)   # 30k tech
    prices = {"AAA": 100.0}
    pf.equity_peak = pf.equity(prices)
    # 30 % tech atteint → un nouvel achat tech de 10k dépasse le plafond secteur
    assert not check_caps(pf, "BBB", 10_000.0, "tech", prices, 1.0, cfg)
    # mais OK dans un autre secteur
    assert check_caps(pf, "CCC", 10_000.0, "energy", prices, 1.0, cfg)


def test_exposure_cap_regime(cfg):
    pf = Portfolio(cash=80_000.0)
    pf.positions["AAA"] = _pos("AAA", shares=200)   # 20k investis sur 100k
    prices = {"AAA": 100.0}
    pf.equity_peak = pf.equity(prices)
    # cap RISK_OFF 25 % : +10k → 30 % > 25 % → refus
    assert not check_caps(pf, "BBB", 10_000.0, "energy", prices, 0.25, cfg)
    # cap BULL 100 % : OK
    assert check_caps(pf, "BBB", 10_000.0, "energy", prices, 1.0, cfg)


# ---------- portes d'entrée ----------

def test_no_entries_in_riskoff(cfg):
    ok, why = entries_allowed(pd.Timestamp("2024-06-03"), RISK_OFF,
                              KillSwitchState(), cfg)
    assert not ok and why == "regime_risk_off"


def test_event_blackout(cfg):
    cfg2 = dict(cfg)
    cfg2["kill_switch"] = {**cfg["kill_switch"],
                           "event_blackout_dates": ["2024-06-04"]}
    # la veille de l'événement → bloqué
    ok, why = entries_allowed(pd.Timestamp("2024-06-03"), BULL,
                              KillSwitchState(), cfg2)
    assert not ok and "event_blackout" in why
    # deux jours avant → OK
    ok, _ = entries_allowed(pd.Timestamp("2024-05-31"), BULL,
                            KillSwitchState(), cfg2)
    assert ok


# ---------- kill-switch ----------

def test_kill_switch_flat_at_18(cfg):
    pf = Portfolio(cash=80_000.0)
    pf.equity_peak = 100_000.0
    ks = KillSwitchState(last_day_equity=81_000.0)
    actions = update_kill_switch(ks, pf, pd.Timestamp("2024-06-03"), NEUTRE, {}, cfg)
    assert "liquidate_all" in actions and ks.flat


def test_kill_switch_half_at_12(cfg):
    pf = Portfolio(cash=87_000.0)
    pf.equity_peak = 100_000.0
    ks = KillSwitchState(last_day_equity=87_500.0)
    actions = update_kill_switch(ks, pf, pd.Timestamp("2024-06-03"), NEUTRE, {}, cfg)
    assert "half_exposure" in actions and ks.half_until
    ok, why = entries_allowed(pd.Timestamp("2024-06-04"), BULL, ks, cfg)
    assert not ok and why == "kill_switch_half"


def test_daily_loss_stop(cfg):
    pf = Portfolio(cash=96_000.0)
    pf.equity_peak = 100_000.0
    ks = KillSwitchState(last_day_equity=100_000.0)   # -4 % aujourd'hui
    update_kill_switch(ks, pf, pd.Timestamp("2024-06-03"), BULL, {}, cfg)
    assert ks.no_entry_until is not None
    ok, why = entries_allowed(pd.Timestamp("2024-06-04"), BULL, ks, cfg)
    assert not ok and why == "daily_loss_cooldown"


def test_flat_resume_needs_bull_plus_wait(cfg):
    pf = Portfolio(cash=82_000.0)
    pf.equity_peak = 100_000.0
    ks = KillSwitchState(flat=True, last_day_equity=82_000.0)
    # 1er jour BULL : pas encore de reprise
    update_kill_switch(ks, pf, pd.Timestamp("2024-06-03"), BULL, {}, cfg)
    assert ks.flat
    # 15 jours de bourse plus tard, toujours BULL → reprise
    update_kill_switch(ks, pf, pd.Timestamp("2024-06-24"), BULL, {}, cfg)
    assert not ks.flat
