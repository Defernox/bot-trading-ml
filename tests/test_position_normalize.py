"""Tests de la normalisation des positions Alpaca/IBKR (ml_bot._normalize_positions)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    from ml_bot import MLBot
    _OK = True
except Exception:
    _OK = False

pytestmark = pytest.mark.skipif(not _OK, reason="ml_bot non importable")

norm = MLBot._normalize_positions if _OK else None


def test_alpaca_position_with_current_price():
    # Alpaca fournit current_price → pas de fetch réseau
    pos = [{"symbol": "NVDA", "qty": "10", "avg_entry_price": "100",
            "current_price": "110", "market_value": "1100"}]
    out = norm(pos, "alpaca")
    assert len(out) == 1
    p = out[0]
    assert p["symbol"] == "NVDA"
    assert p["qty"] == 10.0
    assert p["avg_entry_price"] == 100.0
    assert p["current_price"] == 110.0
    assert p["market_value"] == 1100.0       # 10 × 110
    assert p["unrealized_pl"] == 100.0        # (110-100) × 10
    assert p["broker"] == "alpaca"


def test_market_value_recomputed_from_current():
    # market_value doit refléter le prix COURANT (pas la valeur d'entrée IBKR)
    pos = [{"symbol": "AAPL", "qty": "5", "avg_entry_price": "200", "current_price": "180"}]
    out = norm(pos, "ibkr")
    assert out[0]["market_value"] == 900.0    # 5 × 180 (courant), pas 5×200
    assert out[0]["unrealized_pl"] == -100.0  # (180-200) × 5
    assert out[0]["broker"] == "ibkr"


def test_all_positions_have_current_price():
    # Garantit que toute position normalisée a current_price (→ stops vérifiables)
    pos = [{"symbol": "MSFT", "qty": "3", "avg_entry_price": "300", "current_price": "310"}]
    out = norm(pos, "alpaca")
    assert all(p.get("current_price", 0) > 0 for p in out)


def test_empty_symbol_skipped():
    pos = [{"symbol": "", "qty": "1", "avg_entry_price": "10", "current_price": "10"},
           {"symbol": "TSLA", "qty": "1", "avg_entry_price": "200", "current_price": "210"}]
    out = norm(pos, "alpaca")
    assert len(out) == 1 and out[0]["symbol"] == "TSLA"


def test_negative_qty_short():
    pos = [{"symbol": "SPY", "qty": "-2", "avg_entry_price": "400", "current_price": "390"}]
    out = norm(pos, "alpaca")
    assert out[0]["market_value"] == 780.0    # abs(-2) × 390
    assert out[0]["unrealized_pl"] == 20.0    # (390-400) × -2 = +20 (gain sur short)


def test_empty_list():
    assert norm([], "alpaca") == []
