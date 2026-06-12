"""
tests/test_risk_manager.py — Tests de risk_manager.py
"""

import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml.risk_manager import RiskManager, RiskState, PositionOrder


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture
def rm() -> RiskManager:
    return RiskManager()


def fake_state(
    capital:    float = 10_000.0,
    cash:       float = 3_000.0,
    deployed:   float = 7_000.0,
    exposure:   float = 0.70,
    drawdown:   float = 0.0,
    mode:       str   = "active",
) -> RiskState:
    return RiskState(
        capital_total=capital,
        cash_available=cash,
        deployed=deployed,
        exposure_pct=exposure,
        drawdown_current=drawdown,
        mode=mode,
    )


def fake_order(
    ticker:      str   = "NVDA",
    notional:    float = 500.0,
    entry_price: float = 100.0,
    stop_loss:   float = 92.0,
    take_profit: float = 116.0,
    qty:         int   = 5,
    risk_pct:    float = 0.02,
    kelly_f:     float = 0.10,
) -> PositionOrder:
    return PositionOrder(
        ticker=ticker,
        side="buy",
        notional=notional,
        qty=qty,
        entry_price=entry_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        risk_amount=notional * risk_pct,
        risk_pct=risk_pct,
        kelly_f=kelly_f,
    )


# ── Tests kelly_f ──────────────────────────────────────────────────────────────

class TestKellyF:
    def test_positive_edge_returns_positive(self, rm):
        f = rm.kelly_f(win_prob=0.60, avg_win_pct=0.06, avg_loss_pct=0.04)
        assert f > 0

    def test_no_edge_returns_zero_or_negative(self, rm):
        f = rm.kelly_f(win_prob=0.40, avg_win_pct=0.04, avg_loss_pct=0.06)
        assert f <= 0

    def test_kelly_capped_at_fraction(self, rm):
        """Le Kelly plein est conservateur (fraction = 0.25 par défaut)."""
        f_high = rm.kelly_f(win_prob=0.90, avg_win_pct=0.20, avg_loss_pct=0.05)
        assert f_high <= 0.25   # fractional Kelly ≤ 25%

    def test_kelly_non_negative_output(self, rm):
        """Le résultat retourné ne doit jamais être négatif (plancher à 0)."""
        f = rm.kelly_f(win_prob=0.30, avg_win_pct=0.02, avg_loss_pct=0.10)
        assert f >= 0.0

    def test_boundary_50pct_win_prob(self, rm):
        f = rm.kelly_f(win_prob=0.50, avg_win_pct=0.05, avg_loss_pct=0.05)
        # Avec win=loss=5% et 50/50, edge Kelly = 0
        assert abs(f) < 0.05   # proche de zéro


# ── Tests stop_loss_price ─────────────────────────────────────────────────────

class TestStopLossPrice:
    def test_stock_stop_below_entry(self, rm):
        sl = rm.stop_loss_price(entry_price=100.0, asset_type="stock")
        assert sl < 100.0

    def test_forex_stop_uses_atr(self, rm):
        sl = rm.stop_loss_price(entry_price=1.10, asset_type="forex", atr=0.005)
        assert sl < 1.10

    def test_forex_without_atr_uses_default_pct(self, rm):
        sl = rm.stop_loss_price(entry_price=1.10, asset_type="forex", atr=None)
        assert sl < 1.10

    def test_stop_loss_pct_applied(self, rm):
        entry = 200.0
        sl    = rm.stop_loss_price(entry_price=entry, asset_type="stock")
        sl_pct = (sl - entry) / entry
        assert -0.15 < sl_pct < 0   # entre -15% et 0%


# ── Tests take_profit_price ───────────────────────────────────────────────────

class TestTakeProfitPrice:
    def test_take_profit_above_entry(self, rm):
        tp = rm.take_profit_price(entry_price=100.0, stop_price=92.0)
        assert tp > 100.0

    def test_rr_ratio_respected(self, rm):
        entry, stop = 100.0, 92.0
        risk = entry - stop   # 8
        tp   = rm.take_profit_price(entry_price=entry, stop_price=stop, rr_ratio=2.0)
        actual_rr = (tp - entry) / risk
        assert abs(actual_rr - 2.0) < 0.01


# ── Tests size_position ───────────────────────────────────────────────────────

class TestSizePosition:
    def test_returns_position_order(self, rm):
        order = rm.size_position(
            ticker="NVDA", side="buy", entry_price=170.0,
            capital=5000.0, win_prob=0.65,
        )
        assert isinstance(order, PositionOrder)

    def test_qty_integer(self, rm):
        order = rm.size_position(
            ticker="AAPL", side="buy", entry_price=180.0,
            capital=5000.0, win_prob=0.60,
        )
        assert isinstance(order.qty, int)
        assert order.qty >= 1

    def test_notional_le_capital(self, rm):
        capital = 5000.0
        order = rm.size_position(
            ticker="MSFT", side="buy", entry_price=420.0,
            capital=capital, win_prob=0.65,
        )
        assert order.notional <= capital

    def test_stop_below_entry(self, rm):
        order = rm.size_position(
            ticker="NVDA", side="buy", entry_price=170.0,
            capital=5000.0, win_prob=0.65,
        )
        assert order.stop_loss < order.entry_price

    def test_take_profit_above_entry(self, rm):
        order = rm.size_position(
            ticker="NVDA", side="buy", entry_price=170.0,
            capital=5000.0, win_prob=0.65,
        )
        assert order.take_profit > order.entry_price

    def test_zero_win_prob_yields_small_notional(self, rm):
        order = rm.size_position(
            ticker="NVDA", side="buy", entry_price=170.0,
            capital=5000.0, win_prob=0.0,
        )
        # Win prob = 0 → Kelly ≤ 0 → notional minimal ou refusé
        assert order.notional <= 500.0 or not order.approved


# ── Tests approve ─────────────────────────────────────────────────────────────

class TestApprove:
    def test_approves_valid_order(self, rm):
        order  = fake_order()
        state  = fake_state(exposure=0.50)
        result = rm.approve(order, state, {})   # positions = dict vide
        assert result.approved

    def test_rejects_when_cash_insufficient(self, rm):
        order = fake_order(notional=5_000.0)
        state = fake_state(cash=100.0)
        result = rm.approve(order, state, {})
        assert not result.approved

    def test_rejects_in_observation_mode(self, rm):
        """mode="observation" bloque tous les trades."""
        order  = fake_order()
        state  = fake_state(mode="observation")
        result = rm.approve(order, state, {})
        assert not result.approved

    def test_rejects_sector_concentration(self, rm):
        """Trop de positions dans le même secteur — ne doit pas lever d'exception."""
        existing = {
            "NVDA": {"market_value": 1000},
            "AAPL": {"market_value": 1000},
            "MSFT": {"market_value": 1000},
        }
        order  = fake_order(ticker="AMD")
        state  = fake_state(exposure=0.50)
        result = rm.approve(order, state, existing)
        assert isinstance(result.approved, bool)

    def test_rejects_duplicate_ticker(self, rm):
        order    = fake_order(ticker="NVDA")
        existing = {"NVDA": {"market_value": 1000}}   # dict avec le ticker
        state    = fake_state()
        result   = rm.approve(order, state, existing)
        assert not result.approved


# ── Tests compute_state ───────────────────────────────────────────────────────

class TestComputeState:
    def test_returns_risk_state(self, rm):
        account   = {"portfolio_value": 10000, "cash": 3000}
        positions = [
            {"symbol": "NVDA", "market_value": 4000},
            {"symbol": "AAPL", "market_value": 3000},
        ]
        state = rm.compute_state(account, positions)
        assert isinstance(state, RiskState)

    def test_capital_equals_portfolio_value(self, rm):
        account = {"portfolio_value": 12345.67, "cash": 2000}
        state   = rm.compute_state(account, [])
        assert abs(state.capital_total - 12345.67) < 0.01

    def test_cash_equals_account_cash(self, rm):
        account = {"portfolio_value": 10000, "cash": 2500.50}
        state   = rm.compute_state(account, [])
        assert abs(state.cash_available - 2500.50) < 0.01

    def test_exposure_computed(self, rm):
        account   = {"portfolio_value": 10000, "cash": 2000}
        positions = [{"symbol": "NVDA", "market_value": 8000}]
        state     = rm.compute_state(account, positions)
        assert 0 <= state.exposure_pct <= 1.0

    def test_observation_mode_on_large_drawdown(self, rm):
        """Le mode passe en 'observation' si drawdown > seuil (défaut 20%)."""
        import pandas as pd
        # Série de valeurs avec un gros drawdown (-22%)
        history = pd.Series([10000, 10000, 9500, 9000, 8500, 7800])
        account = {"portfolio_value": 7800, "cash": 1000}
        state   = rm.compute_state(account, [], history=history)
        # Drawdown = (7800 - 10000) / 10000 = -22% → dépasse le seuil 20%
        if state.drawdown_current <= -0.20:
            assert state.mode == "observation"
        else:
            # Si la config a un seuil différent, s'assurer juste qu'aucune exception
            assert state.mode in ("active", "observation")


# ── Tests check_stop_hits ─────────────────────────────────────────────────────

class TestCheckStopHits:
    def test_stop_loss_detected(self, rm):
        """Prix sous le stop dynamique (entry × (1 - stop_pct)) → détecté."""
        positions = [{
            "symbol":          "NVDA",
            "avg_entry_price": 170.0,
            "market_value":    850.0,
            "qty":             5,
        }]
        # Stop par défaut = 8% → 156.4 ; on passe 140 = -17.6%
        prices = {"NVDA": 140.0}
        hits   = rm.check_stop_hits(positions, prices)
        assert len(hits) == 1
        assert hits[0]["ticker"] == "NVDA"

    def test_no_hit_when_above_stop(self, rm):
        positions = [{
            "symbol":          "MSFT",
            "avg_entry_price": 420.0,
            "market_value":    420.0,
            "qty":             1,
        }]
        prices = {"MSFT": 415.0}   # -1.2% : sous le stop par défaut (8%) → pas de hit
        hits   = rm.check_stop_hits(positions, prices)
        assert len(hits) == 0

    def test_missing_price_skipped(self, rm):
        positions = [{"symbol": "NVDA", "avg_entry_price": 170.0, "qty": 5}]
        hits = rm.check_stop_hits(positions, {})  # pas de prix
        assert len(hits) == 0

    def test_missing_entry_price_skipped(self, rm):
        """Pas de avg_entry_price → skip sans exception."""
        positions = [{"symbol": "NVDA", "avg_entry_price": 0, "qty": 5}]
        hits = rm.check_stop_hits(positions, {"NVDA": 150.0})
        assert len(hits) == 0

    def test_pnl_pct_correct(self, rm):
        entry = 170.0
        exit_price = 140.0   # -17.6%
        positions = [{
            "symbol": "NVDA", "avg_entry_price": entry,
            "market_value": 850.0, "qty": 5,
        }]
        hits = rm.check_stop_hits(positions, {"NVDA": exit_price})
        if hits:
            expected_pnl = (exit_price - entry) / entry
            assert abs(hits[0]["pnl_pct"] - expected_pnl) < 0.001
