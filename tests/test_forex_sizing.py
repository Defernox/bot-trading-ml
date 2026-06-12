"""Tests du sizing forex (risk-based, lots IBKR, marge)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from ml.risk_manager import RiskManager


@pytest.fixture
def rm():
    return RiskManager()


# ── Forex : unités en lots ────────────────────────────────────

def test_forex_qty_is_lot_rounded(rm):
    o = rm.size_position("EURUSD=X", "buy", entry_price=1.08, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.005)
    # qty doit être un multiple de 1000
    assert o.qty % 1000 == 0


def test_forex_min_lot_25000(rm):
    o = rm.size_position("EURUSD=X", "buy", entry_price=1.08, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.005)
    assert o.qty >= 25000


def test_forex_notional_is_margin_not_full_value(rm):
    # notional = marge (~4% de la valeur), bien < valeur notionnelle complète
    o = rm.size_position("EURUSD=X", "buy", entry_price=1.08, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.005)
    full_value = o.qty * 1.08
    assert o.notional < full_value * 0.1     # marge << valeur
    assert o.notional > 0


def test_forex_notional_passes_cash_check(rm):
    # La marge doit être finançable (pas rejetée pour cash insuffisant)
    o = rm.size_position("EURUSD=X", "buy", entry_price=1.08, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.005)
    assert o.notional < 94000 * 0.95


def test_forex_risk_bounded(rm):
    # Le risque (perte si stop touché) ne doit pas exploser le budget
    o = rm.size_position("EURUSD=X", "buy", entry_price=1.08, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.005)
    # risk_pct raisonnable (≤ ~5% même avec min-lot)
    assert 0 < o.risk_pct <= 0.05


def test_forex_atr_stop_tighter_than_stock(rm):
    # Stop forex (ATR) doit être plus proche du prix qu'un stop action 5%
    o = rm.size_position("EURUSD=X", "buy", entry_price=1.08, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.004)
    stop_dist_pct = (o.entry_price - o.stop_loss) / o.entry_price
    assert stop_dist_pct < 0.05    # plus serré que les 5% actions


def test_forex_jpy_pair(rm):
    # Paire JPY (prix ~150) : pas de crash, lots cohérents
    o = rm.size_position("USDJPY=X", "buy", entry_price=150.0, capital=94000,
                         win_prob=0.7, asset_type="forex", atr=0.5)
    assert o.qty >= 25000 and o.qty % 1000 == 0
    assert o.notional > 0


# ── Non-régression actions ────────────────────────────────────

def test_stock_sizing_unchanged(rm):
    o = rm.size_position("NVDA", "buy", entry_price=150.0, capital=10000,
                         win_prob=0.7, asset_type="stock")
    assert o.qty >= 1
    assert o.notional <= 10000     # action : notional = fraction du capital
    assert o.stop_loss < o.entry_price < o.take_profit


def test_default_asset_type_is_stock(rm):
    o1 = rm.size_position("NVDA", "buy", entry_price=150.0, capital=10000, win_prob=0.7)
    o2 = rm.size_position("NVDA", "buy", entry_price=150.0, capital=10000,
                         win_prob=0.7, asset_type="stock")
    assert o1.qty == o2.qty and o1.notional == o2.notional
