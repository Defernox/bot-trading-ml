"""Tests price_monitor — sources stream/REST et seuils d'alerte."""

from types import SimpleNamespace
from unittest.mock import patch

import price_monitor as pm


def _snap(price=105.0, pct=2.5, prev=102.4):
    return SimpleNamespace(price=price, pct_change=pct, prev_close=prev)


def test_get_pct_change_from_stream():
    with patch("alpaca_stream.get_price", return_value=_snap(pct=1.23)):
        assert pm.get_pct_change("NVDA") == 1.23


def test_check_price_change_below_threshold():
    # variation 1.5 % < seuil 2 % → pas d'alerte
    with patch("alpaca_stream.get_price", return_value=_snap(pct=1.5)):
        assert pm.check_price_change("NVDA") is None


def test_check_price_change_above_threshold():
    with patch("alpaca_stream.get_price", return_value=_snap(pct=-3.2)):
        alert = pm.check_price_change("NVDA")
    assert alert is not None
    assert alert["type"] == "PRIX" and alert["direction"] == "BAISSE"
    assert alert["pct_change"] == -3.2 and alert["source"] == "alpaca_stream"


def test_get_pct_change_none_when_no_source():
    with patch("alpaca_stream.get_price", return_value=None), \
         patch.object(pm.finnhub_cb, "call", side_effect=RuntimeError("breaker open")):
        assert pm.get_pct_change("NVDA") is None
