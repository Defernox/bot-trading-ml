"""Tests de la surveillance de connexion IB Gateway (ibkr_account)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import ibkr_account


@pytest.fixture
def capture(monkeypatch):
    """Capture les alertes de changement d'état sans rien envoyer à Discord."""
    calls = []
    monkeypatch.setattr(ibkr_account, "_notify_connection_change",
                        lambda connected, data: calls.append(connected))
    return calls


def _set_query(monkeypatch, connected):
    monkeypatch.setattr(ibkr_account, "_query_ibkr",
                        lambda: {"connected": connected, "net_liquidation": 1e6,
                                 "cash": 0, "available": 0, "currency": "BASE",
                                 "positions": [], "n_positions": 0})


def test_no_alert_first_refresh(monkeypatch, capture):
    ibkr_account._last_connected = None
    _set_query(monkeypatch, True)
    ibkr_account._refresh_once()
    assert capture == []                  # 1er passage : pas d'alerte


def test_alert_on_disconnect(monkeypatch, capture):
    ibkr_account._last_connected = True
    _set_query(monkeypatch, False)
    ibkr_account._refresh_once()
    assert capture == [False]             # connecté → déconnecté


def test_alert_on_reconnect(monkeypatch, capture):
    ibkr_account._last_connected = False
    _set_query(monkeypatch, True)
    ibkr_account._refresh_once()
    assert capture == [True]              # déconnecté → connecté


def test_no_alert_when_stable_connected(monkeypatch, capture):
    ibkr_account._last_connected = True
    _set_query(monkeypatch, True)
    ibkr_account._refresh_once()
    assert capture == []                  # pas de changement


def test_no_alert_when_stable_disconnected(monkeypatch, capture):
    ibkr_account._last_connected = False
    _set_query(monkeypatch, False)
    ibkr_account._refresh_once()
    assert capture == []


def test_state_updated_after_refresh(monkeypatch, capture):
    ibkr_account._last_connected = None
    _set_query(monkeypatch, True)
    ibkr_account._refresh_once()
    assert ibkr_account._last_connected is True


def test_single_alert_per_transition(monkeypatch, capture):
    # Une déconnexion suivie de 2 refresh "down" → une seule alerte
    ibkr_account._last_connected = True
    _set_query(monkeypatch, False)
    ibkr_account._refresh_once()
    ibkr_account._refresh_once()
    assert capture == [False]            # pas de spam
