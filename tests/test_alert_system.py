"""
tests/test_alert_system.py — Tests de alert_system.py
(Tous les tests tournent sans webhook réel — pas de requêtes réseau)
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import ml.alert_system as alert_module
from ml.alert_system import MLAlertSystem, _send_embed, _send_plain


# ── Helpers ────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def no_real_requests(monkeypatch):
    """Intercepte toutes les requêtes HTTP — pas d'appels Discord réels."""
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    monkeypatch.setattr("requests.post", MagicMock(return_value=mock_response))
    monkeypatch.setattr(alert_module, "WEBHOOK_URL", "https://discord.fake/webhook")
    return mock_response


@pytest.fixture
def alerts() -> MLAlertSystem:
    return MLAlertSystem(webhook_url="https://discord.fake/webhook")


# ── Tests _send_embed ─────────────────────────────────────────────────────────

class TestSendEmbed:
    def test_returns_true_on_success(self):
        result = _send_embed({"title": "Test", "color": 0xFFFFFF})
        assert result is True

    def test_returns_false_without_webhook(self, monkeypatch):
        monkeypatch.setattr(alert_module, "WEBHOOK_URL", "")
        result = _send_embed({"title": "Test"})
        assert result is False

    def test_returns_false_on_network_error(self, monkeypatch):
        import requests
        monkeypatch.setattr(
            "requests.post",
            MagicMock(side_effect=requests.RequestException("connection error"))
        )
        result = _send_embed({"title": "Test"})
        assert result is False

    def test_payload_contains_embed(self):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            embed = {"title": "Test", "color": 0x58A6FF}
            _send_embed(embed)
            args, kwargs = mock_post.call_args
            payload = kwargs.get("json", {})
            assert "embeds" in payload
            assert len(payload["embeds"]) == 1
            assert payload["embeds"][0]["title"] == "Test"


# ── Tests signal ──────────────────────────────────────────────────────────────

class TestSignal:
    def test_send_buy_signal(self, alerts):
        result = alerts.signal(
            ticker="NVDA", side="buy", prob=0.75, model="XGBoost",
            features={"rsi": 32.1, "macd": 0.5}, kelly_f=0.15, notional=850.0
        )
        assert result is True

    def test_send_sell_signal(self, alerts):
        result = alerts.signal(ticker="AAPL", side="sell", prob=0.65)
        assert result is True

    def test_embed_color_green_for_buy(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.signal(ticker="NVDA", side="buy", prob=0.75)
            payload = mock_post.call_args[1]["json"]
            embed   = payload["embeds"][0]
            assert embed["color"] == 0x3FB950   # vert

    def test_embed_color_red_for_sell(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.signal(ticker="NVDA", side="sell", prob=0.70)
            payload = mock_post.call_args[1]["json"]
            embed   = payload["embeds"][0]
            assert embed["color"] == 0xF85149   # rouge

    def test_ticker_in_title(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.signal(ticker="TSLA", side="buy", prob=0.80)
            payload = mock_post.call_args[1]["json"]
            assert "TSLA" in payload["embeds"][0]["title"]

    def test_probability_in_fields(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.signal(ticker="NVDA", side="buy", prob=0.82)
            payload = mock_post.call_args[1]["json"]
            fields  = payload["embeds"][0].get("fields", [])
            prob_field = next((f for f in fields if "Prob" in f["name"]), None)
            assert prob_field is not None
            assert "82" in prob_field["value"]

    def test_features_in_fields(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.signal(
                ticker="NVDA", side="buy", prob=0.75,
                features={"rsi": 32.1, "vix": 18.0, "macd": 0.45}
            )
            payload = mock_post.call_args[1]["json"]
            fields  = payload["embeds"][0].get("fields", [])
            feat_field = next((f for f in fields if "Feature" in f["name"]), None)
            assert feat_field is not None


# ── Tests order_executed ──────────────────────────────────────────────────────

class TestOrderExecuted:
    def test_sends_successfully(self, alerts):
        result = alerts.order_executed({
            "ticker": "NVDA", "side": "buy", "broker": "alpaca",
            "qty": 5, "entry_price": 170.0,
            "stop_loss": 156.4, "take_profit": 200.0,
            "notional": 850.0, "dry_run": False,
        })
        assert result is True

    def test_dry_run_tag_in_title(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.order_executed({
                "ticker": "NVDA", "side": "buy", "broker": "alpaca",
                "qty": 5, "entry_price": 170.0,
                "stop_loss": 156.4, "take_profit": 200.0, "dry_run": True,
            })
            payload = mock_post.call_args[1]["json"]
            title   = payload["embeds"][0]["title"]
            assert "DRY" in title or "dry" in title.lower() or "🧪" in title

    def test_broker_in_fields(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.order_executed({
                "ticker": "MC.PA", "side": "buy", "broker": "ibkr",
                "qty": 2, "entry_price": 800.0,
                "stop_loss": 736.0, "take_profit": 936.0,
            })
            payload = mock_post.call_args[1]["json"]
            fields  = payload["embeds"][0].get("fields", [])
            values  = " ".join(f["value"] for f in fields)
            assert "IBKR" in values.upper()


# ── Tests stop_hit ────────────────────────────────────────────────────────────

class TestStopHit:
    def test_stop_loss_color_red(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.stop_hit("NVDA", "stop_loss", 170.0, 156.0, -0.082)
            payload = mock_post.call_args[1]["json"]
            assert payload["embeds"][0]["color"] == 0xF85149

    def test_take_profit_color_green(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.stop_hit("NVDA", "take_profit", 170.0, 200.0, 0.176)
            payload = mock_post.call_args[1]["json"]
            assert payload["embeds"][0]["color"] == 0x3FB950

    def test_pnl_in_fields(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.stop_hit("AAPL", "stop_loss", 180.0, 165.0, -0.083)
            payload = mock_post.call_args[1]["json"]
            fields  = payload["embeds"][0].get("fields", [])
            values  = " ".join(f["value"] for f in fields)
            assert "P&L" in " ".join(f["name"] for f in fields)


# ── Tests allocation_drift ────────────────────────────────────────────────────

class TestAllocationDrift:
    def test_no_alerts_returns_false(self, alerts):
        result = alerts.allocation_drift([])
        assert result is False

    def test_sends_with_alerts(self, alerts):
        drift_alerts = [{
            "pocket": "passive_etf", "current": 0.65,
            "target": 0.50, "drift": 0.15, "severity": "CRITIQUE",
            "message": "Poche 'passive_etf' : 65.0% (cible 50.0%, dérive +15.0%)",
        }]
        result = alerts.allocation_drift(drift_alerts)
        assert result is True

    def test_warning_color(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            drift_alerts = [{
                "pocket": "active_stocks", "current": 0.35,
                "target": 0.25, "drift": 0.10, "severity": "ATTENTION",
                "message": "Test",
            }]
            alerts.allocation_drift(drift_alerts)
            payload = mock_post.call_args[1]["json"]
            assert payload["embeds"][0]["color"] == 0xD29922   # orange


# ── Tests daily_report ────────────────────────────────────────────────────────

class TestDailyReport:
    def test_sends_report(self, alerts):
        result = alerts.daily_report(
            metrics={
                "portfolio_value": 11000.0, "daily_return": 0.005,
                "sharpe_30d": 1.2, "max_drawdown": -0.04,
                "total_return_pct": 10.0, "n_snapshots": 30,
            }
        )
        assert result is True

    def test_positive_day_green_color(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.daily_report(
                metrics={"portfolio_value": 10000, "daily_return": 0.01,
                         "sharpe_30d": 1.0, "max_drawdown": -0.02,
                         "total_return_pct": 5.0, "n_snapshots": 10}
            )
            payload = mock_post.call_args[1]["json"]
            assert payload["embeds"][0]["color"] == 0x3FB950

    def test_negative_day_red_color(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.daily_report(
                metrics={"portfolio_value": 9800, "daily_return": -0.02,
                         "sharpe_30d": 0.5, "max_drawdown": -0.05,
                         "total_return_pct": -2.0, "n_snapshots": 10}
            )
            payload = mock_post.call_args[1]["json"]
            assert payload["embeds"][0]["color"] == 0xF85149

    def test_allocation_in_report(self, alerts):
        with patch("requests.post") as mock_post:
            mock_post.return_value.raise_for_status = MagicMock()
            alerts.daily_report(
                metrics={"portfolio_value": 10000, "daily_return": 0.005,
                         "sharpe_30d": 1.0, "max_drawdown": -0.02,
                         "total_return_pct": 3.0, "n_snapshots": 20},
                allocation={
                    "passive_etf":   {"current_weight": 0.51, "target_weight": 0.50},
                    "active_stocks": {"current_weight": 0.24, "target_weight": 0.25},
                },
            )
            payload = mock_post.call_args[1]["json"]
            fields  = payload["embeds"][0].get("fields", [])
            names   = [f["name"] for f in fields]
            assert any("Allocation" in n or "poche" in n.lower() for n in names)


# ── Tests bot_started / bot_stopped ──────────────────────────────────────────

class TestBotStatus:
    def test_bot_started(self, alerts):
        result = alerts.bot_started({"dry_run": True, "scan_interval": "300s"})
        assert result is True

    def test_bot_stopped(self, alerts):
        result = alerts.bot_stopped("Arrêt test")
        assert result is True

    def test_system_error(self, alerts):
        result = alerts.system_error("data_pipeline", "FRED API timeout", "fetch_macro")
        assert result is True
