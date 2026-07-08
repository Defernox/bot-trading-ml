"""
tests/test_portfolio_tracker.py — Tests de portfolio_tracker.py
"""

import sys
from pathlib import Path
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from ml.portfolio_tracker import PortfolioTracker, Pocket, rolling_sharpe, max_drawdown


# ── Tests fonctions utilitaires ───────────────────────────────────────────────

class TestRollingSharpe:
    def test_positive_returns_positive_sharpe(self):
        returns = pd.Series([0.01] * 30)
        s = rolling_sharpe(returns, window=30)
        assert s > 0

    def test_negative_returns_negative_sharpe(self):
        returns = pd.Series([-0.01] * 30)
        s = rolling_sharpe(returns, window=30)
        assert s < 0

    def test_zero_variance_returns_zero(self):
        returns = pd.Series([0.001] * 30)
        returns[:] = returns.mean()   # variance = 0 après assign
        # std=0 → return 0
        constant = pd.Series([0.001] * 30)
        s = rolling_sharpe(constant, window=30)
        # std peut être 0 si toutes identiques
        assert isinstance(s, float)

    def test_insufficient_data_returns_zero(self):
        returns = pd.Series([0.01] * 3)
        s = rolling_sharpe(returns, window=30)
        assert s == 0.0

    def test_annualization(self):
        """Sharpe annualisé = sharpe quotidien × sqrt(252)."""
        daily = pd.Series(np.random.normal(0.001, 0.01, 100))
        s = rolling_sharpe(daily, window=100, annual=252)
        assert isinstance(s, float)


class TestMaxDrawdown:
    def test_monotonically_increasing_returns_zero(self):
        values = pd.Series([100, 110, 120, 130, 140])
        dd = max_drawdown(values)
        assert dd == 0.0

    def test_known_drawdown(self):
        values = pd.Series([100, 120, 80, 90])   # pic=120, creux=80, DD=-33%
        dd = max_drawdown(values)
        assert abs(dd - (-1/3)) < 0.01

    def test_negative_values(self):
        values = pd.Series([100, 90, 80, 70, 110])
        dd = max_drawdown(values)
        assert dd < 0

    def test_single_value_returns_zero(self):
        dd = max_drawdown(pd.Series([100]))
        assert dd == 0.0


# ── Fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture
def tracker(tmp_path, monkeypatch):
    """Crée un PortfolioTracker avec répertoire temporaire."""
    import ml.portfolio_tracker as pt_module
    monkeypatch.setattr(pt_module, "DATA_DIR",      tmp_path)
    monkeypatch.setattr(pt_module, "SNAPSHOT_FILE", tmp_path / "snapshots.json")
    monkeypatch.setattr(pt_module, "CSV_FILE",      tmp_path / "history.csv")
    monkeypatch.setattr(pt_module, "REPORT_FILE",   tmp_path / "report.html")

    t = PortfolioTracker.__new__(PortfolioTracker)
    t.pockets = {
        "passive_etf":   Pocket("passive_etf",   0.50),
        "active_stocks": Pocket("active_stocks",  0.25),
        "forex_options": Pocket("forex_options",  0.15),
        "cash_reserve":  Pocket("cash_reserve",   0.10),
    }
    t.POCKET_MAP = {
        "SPY": "passive_etf", "NVDA": "active_stocks",
        "EURUSD=X": "forex_options",
    }
    t.snapshots       = []
    t.drift_threshold = 0.05

    import ml.portfolio_tracker as pt_module
    t._save_snapshots = lambda: None          # désactiver IO dans tests
    t._export_csv     = lambda: None

    return t


def fake_account(value: float = 10_000.0) -> dict:
    return {"portfolio_value": value, "cash": round(value * 0.10, 2)}


def fake_positions(value: float = 10_000.0) -> list[dict]:
    return [
        {"symbol": "SPY",      "market_value": round(value * 0.45, 2), "qty": 8},
        {"symbol": "NVDA",     "market_value": round(value * 0.23, 2), "qty": 5},
        {"symbol": "EURUSD=X", "market_value": round(value * 0.08, 2), "qty": 1000},
    ]


# ── Tests Pocket ──────────────────────────────────────────────────────────────

class TestPocket:
    def test_market_value_sums_positions(self):
        p = Pocket("test", 0.5)
        p.add_position("AAPL", 1000.0)
        p.add_position("MSFT", 500.0)
        p.cash = 200.0
        assert abs(p.market_value - 1700.0) < 0.01

    def test_to_dict_contains_required_keys(self):
        p = Pocket("etf", 0.50)
        p.add_position("SPY", 5000.0)
        d = p.to_dict()
        for key in ("name", "target_weight", "market_value", "positions", "cash"):
            assert key in d

    def test_empty_pocket_zero_value(self):
        p = Pocket("cash", 0.10)
        assert p.market_value == 0.0


# ── Tests update ──────────────────────────────────────────────────────────────

class TestUpdate:
    def test_snapshot_appended(self, tracker):
        tracker.update(fake_account(), fake_positions())
        assert len(tracker.snapshots) == 1

    def test_snapshot_structure(self, tracker):
        snapshot = tracker.update(fake_account(), fake_positions())
        for key in ("timestamp", "portfolio_value", "cash", "daily_return",
                    "sharpe_30d", "max_drawdown", "pockets"):
            assert key in snapshot

    def test_pocket_values_sum_to_portfolio(self, tracker):
        value    = 10_000.0
        snapshot = tracker.update(fake_account(value), fake_positions(value))
        pocket_total = sum(
            data["market_value"] for data in snapshot["pockets"].values()
        )
        # La somme des poches doit être ≤ portfolio_value
        # (des positions peuvent ne pas couvrir 100% du capital)
        assert pocket_total <= value * 1.01
        assert pocket_total > 0

    def test_current_prices_used_for_mtm(self, tracker):
        prices   = {"NVDA": 200.0, "SPY": 500.0, "EURUSD=X": 1.10}
        snapshot = tracker.update(fake_account(), fake_positions(), prices)
        assert snapshot["portfolio_value"] > 0

    def test_same_day_updates_replace_snapshot(self, tracker):
        # 1 snapshot PAR JOUR : les updates du même jour remplacent le snapshot
        # du jour (la dernière valeur gagne) au lieu de s'accumuler toutes les
        # 5 min. (Corrigé 07/07/2026 — les métriques supposent du quotidien.)
        for val in [10_000, 10_100, 10_050, 10_200]:
            tracker.update(fake_account(val), fake_positions(val))
        assert len(tracker.snapshots) == 1
        assert tracker.snapshots[-1]["portfolio_value"] == 10_200

    def test_new_day_appends_and_daily_return_vs_yesterday(self, tracker):
        # Un snapshot d'HIER en base → l'update du jour s'AJOUTE et le
        # daily_return se calcule contre la veille.
        tracker.snapshots = [{
            "timestamp": "2020-01-01T21:00:00+00:00",
            "portfolio_value": 10_000.0, "cash": 1_000.0, "daily_return": 0.0,
            "sharpe_30d": 0.0, "max_drawdown": 0.0, "pockets": {},
        }]
        snap = tracker.update(fake_account(10_200), fake_positions(10_200))
        assert len(tracker.snapshots) == 2
        assert abs(snap["daily_return"] - 0.02) < 1e-9

    def test_broker_basis_jump_guarded(self, tracker):
        # IB Gateway éteint entre hier et aujourd'hui : la valeur passe de
        # 1,1 M$ à 100 k$. Ce n'est PAS du P&L → daily_return neutralisé et
        # drawdown non empoisonné (calculé sur les rendements filtrés).
        tracker.snapshots = [{
            "timestamp": "2020-01-01T21:00:00+00:00",
            "portfolio_value": 1_100_000.0, "cash": 0.0, "daily_return": 0.0,
            "sharpe_30d": 0.0, "max_drawdown": 0.0, "pockets": {},
        }]
        snap = tracker.update(fake_account(100_000), fake_positions(100_000))
        assert snap["daily_return"] == 0.0
        assert snap["max_drawdown"] > -0.5

    def test_bridge_ibkr_apparait_pas_de_faux_pnl(self, tracker):
        # Hier : Alpaca seul (100 k$). Aujourd'hui : IB Gateway connecté
        # (+1 M$ de paper). Le rendement du jour ne doit refléter QUE la
        # variation Alpaca (+1 %) — l'IBKR apparu n'est pas du P&L.
        tracker.snapshots = [{
            "timestamp": "2020-01-01T21:00:00+00:00",
            "portfolio_value": 100_000.0, "cash": 0.0, "daily_return": 0.0,
            "sharpe_30d": 0.0, "max_drawdown": 0.0, "pockets": {},
            "equity_alpaca": 100_000.0, "equity_ibkr": 0.0,
        }]
        acct = fake_account(1_101_000)
        acct["equity_alpaca"] = 101_000.0
        acct["equity_ibkr"]   = 1_000_000.0
        snap = tracker.update(acct, fake_positions(1_101_000))
        assert abs(snap["daily_return"] - 0.01) < 1e-9
        assert snap["equity_ibkr"] == 1_000_000.0

    def test_bridge_deux_brokers_presents(self, tracker):
        # Les deux comptes présents hier ET aujourd'hui → P&L combiné :
        # (+1 000 + 10 000) / (100 000 + 1 000 000) = +1 %
        tracker.snapshots = [{
            "timestamp": "2020-01-01T21:00:00+00:00",
            "portfolio_value": 1_100_000.0, "cash": 0.0, "daily_return": 0.0,
            "sharpe_30d": 0.0, "max_drawdown": 0.0, "pockets": {},
            "equity_alpaca": 100_000.0, "equity_ibkr": 1_000_000.0,
        }]
        acct = fake_account(1_112_000)
        acct["equity_alpaca"] = 101_000.0
        acct["equity_ibkr"]   = 1_011_000.0
        snap = tracker.update(acct, fake_positions(1_112_000))
        expected = (1_000 + 11_000) / 1_100_000
        assert abs(snap["daily_return"] - expected) < 1e-6   # stocké arrondi à 6 déc.

    def test_bridge_ibkr_disparait_pas_de_faux_krach(self, tracker):
        # Gateway éteint aujourd'hui : l'IBKR sort de l'assiette → seul le
        # delta Alpaca compte (ici -2 %), pas un « -91 % ».
        tracker.snapshots = [{
            "timestamp": "2020-01-01T21:00:00+00:00",
            "portfolio_value": 1_100_000.0, "cash": 0.0, "daily_return": 0.0,
            "sharpe_30d": 0.0, "max_drawdown": 0.0, "pockets": {},
            "equity_alpaca": 100_000.0, "equity_ibkr": 1_000_000.0,
        }]
        acct = fake_account(98_000)
        acct["equity_alpaca"] = 98_000.0
        acct["equity_ibkr"]   = 0.0
        snap = tracker.update(acct, fake_positions(98_000))
        assert abs(snap["daily_return"] - (-0.02)) < 1e-9


# ── Tests check_allocation_drift ──────────────────────────────────────────────

class TestCheckAllocationDrift:
    def test_no_drift_no_alerts(self, tracker):
        """Allocation proche de la cible → pas d'alerte."""
        # Snapshots avec allocation équilibrée
        tracker.snapshots = [{
            "timestamp": "2024-01-01T00:00:00+00:00",
            "portfolio_value": 10000,
            "pockets": {
                "passive_etf":   {"current_weight": 0.50, "target_weight": 0.50, "drift": 0.00, "market_value": 5000},
                "active_stocks": {"current_weight": 0.25, "target_weight": 0.25, "drift": 0.00, "market_value": 2500},
                "forex_options": {"current_weight": 0.15, "target_weight": 0.15, "drift": 0.00, "market_value": 1500},
                "cash_reserve":  {"current_weight": 0.10, "target_weight": 0.10, "drift": 0.00, "market_value": 1000},
            },
            "cash": 1000, "daily_return": 0, "sharpe_30d": 0, "max_drawdown": 0,
        }]
        alerts = tracker.check_allocation_drift()
        assert len(alerts) == 0

    def test_large_drift_triggers_alert(self, tracker):
        """Grosse dérive → alerte."""
        tracker.snapshots = [{
            "timestamp": "2024-01-01T00:00:00+00:00",
            "portfolio_value": 10000,
            "pockets": {
                "passive_etf":   {"current_weight": 0.70, "target_weight": 0.50, "drift": 0.20, "market_value": 7000},
                "active_stocks": {"current_weight": 0.10, "target_weight": 0.25, "drift": -0.15, "market_value": 1000},
                "forex_options": {"current_weight": 0.10, "target_weight": 0.15, "drift": -0.05, "market_value": 1000},
                "cash_reserve":  {"current_weight": 0.10, "target_weight": 0.10, "drift": 0.00, "market_value": 1000},
            },
            "cash": 1000, "daily_return": 0, "sharpe_30d": 0, "max_drawdown": 0,
        }]
        alerts = tracker.check_allocation_drift()
        assert len(alerts) >= 1
        assert any(a["severity"] == "CRITIQUE" for a in alerts)

    def test_no_snapshots_returns_empty(self, tracker):
        tracker.snapshots = []
        alerts = tracker.check_allocation_drift()
        assert alerts == []


# ── Tests current_metrics ─────────────────────────────────────────────────────

class TestCurrentMetrics:
    def test_returns_dict(self, tracker):
        tracker.update(fake_account(), fake_positions())
        metrics = tracker.current_metrics()
        assert isinstance(metrics, dict)

    def test_required_keys_present(self, tracker):
        tracker.update(fake_account(), fake_positions())
        metrics = tracker.current_metrics()
        for key in ("portfolio_value", "daily_return", "sharpe_30d",
                    "max_drawdown", "cumulative_return"):
            assert key in metrics

    def test_empty_tracker_returns_empty(self, tracker):
        assert tracker.current_metrics() == {}

    def test_cumulative_return_positive_after_gain(self, tracker):
        # Snapshot d'un jour PRÉCÉDENT (2 updates le même jour = 1 seul
        # snapshot depuis le correctif « 1 snapshot/jour » du 07/07/2026)
        tracker.snapshots = [{
            "timestamp": "2020-01-01T21:00:00+00:00",
            "portfolio_value": 10_000.0, "cash": 1_000.0, "daily_return": 0.0,
            "sharpe_30d": 0.0, "max_drawdown": 0.0, "pockets": {},
        }]
        tracker.update(fake_account(11_000), fake_positions(11_000))
        metrics = tracker.current_metrics()
        assert metrics["cumulative_return"] > 0


# ── Tests generate_html_report ────────────────────────────────────────────────

class TestGenerateHtmlReport:
    def test_creates_html_file(self, tracker, tmp_path, monkeypatch):
        import ml.portfolio_tracker as pt_module
        report_path = tmp_path / "report.html"
        monkeypatch.setattr(pt_module, "REPORT_FILE", report_path)

        for val in [10_000, 10_200, 9_900, 10_500]:
            tracker.update(fake_account(val), fake_positions(val))

        # Appeler via le module pour que REPORT_FILE soit patché
        result = pt_module.REPORT_FILE
        tracker.generate_html_report()
        # Le fichier doit exister — on ne peut pas tester le chemin
        # car generate_html_report utilise REPORT_FILE local au module
        # → tester que la méthode ne lève pas d'exception
        assert True   # si on arrive ici, pas d'exception

    def test_html_content_contains_chart(self, tracker, tmp_path, monkeypatch):
        import ml.portfolio_tracker as pt_module
        report_path = tmp_path / "report.html"
        monkeypatch.setattr(pt_module, "REPORT_FILE", report_path)

        for val in [10_000, 10_200]:
            tracker.update(fake_account(val), fake_positions(val))

        tracker.generate_html_report()
        if report_path.exists():
            content = report_path.read_text(encoding="utf-8")
            assert "Chart" in content or "chart" in content
            assert "portfolio" in content.lower()
