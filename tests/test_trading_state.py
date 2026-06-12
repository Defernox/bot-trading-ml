"""Tests trading_engine — état persistant (trade log, flag auto-trade)."""

import json

import pytest

import trading_engine as te


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "TRADE_LOG_FILE", str(tmp_path / "trade_log.json"))
    monkeypatch.setattr(te, "AUTO_TRADE_FILE", str(tmp_path / "auto_trade.json"))
    return tmp_path


def test_log_trade_writes_entry(tmp_state):
    te.log_trade("NVDA", "buy", 5000.0, score=75,
                 order={"id": "abc123", "status": "filled"},
                 ia_reason="Bot ML (alpaca)")
    data = json.loads((tmp_state / "trade_log.json").read_text(encoding="utf-8"))
    assert len(data) == 1
    t = data[0]
    assert t["ticker"] == "NVDA" and t["side"] == "buy"
    assert t["notional"] == 5000.0 and t["score"] == 75
    assert t["order_id"] == "abc123" and t["ia_reason"] == "Bot ML (alpaca)"


def test_log_trade_newest_first_and_capped(tmp_state):
    for i in range(105):
        te.log_trade(f"T{i}", "buy", 100.0, score=0, order={}, ia_reason="x")
    data = json.loads((tmp_state / "trade_log.json").read_text(encoding="utf-8"))
    assert len(data) == 100              # plafonné aux 100 derniers
    assert data[0]["ticker"] == "T104"   # plus récent en tête


def test_auto_trade_roundtrip(tmp_state):
    assert te.is_auto_trade_enabled() is False   # fichier absent → OFF
    te.set_auto_trade(True)
    assert te.is_auto_trade_enabled() is True
    te.set_auto_trade(False)
    assert te.is_auto_trade_enabled() is False


def test_get_trade_log_empty(tmp_state):
    assert te.get_trade_log() == []
