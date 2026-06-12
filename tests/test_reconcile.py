"""Tests réconciliation broker — contrôles purs (sans réseau)."""

from datetime import datetime, timedelta, timezone

import reconcile


def _order(symbol="NVDA", hours_ago=1.0, side="buy"):
    ts = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return {"symbol": symbol, "side": side, "order_type": "limit",
            "submitted_at": ts.isoformat()}


def test_stale_orders_detected():
    orders = [_order("AAPL", hours_ago=72), _order("NVDA", hours_ago=2)]
    found = reconcile.check_stale_orders(orders)
    assert len(found) == 1 and "AAPL" in found[0]


def test_fresh_orders_ok():
    assert reconcile.check_stale_orders([_order(hours_ago=10)]) == []


def test_negative_cash():
    assert reconcile.check_cash(-512.0)
    assert reconcile.check_cash(1000.0) == []
    assert reconcile.check_cash(None) == []


def test_pockets_sum_coherent():
    snap = {"portfolio_value": 100_000.0,
            "pockets": {"a": {"market_value": 60_000}, "b": {"market_value": 41_000}}}
    assert reconcile.check_pockets_sum(snap) == []   # écart 1 % < tolérance 5 %


def test_pockets_sum_incoherent():
    snap = {"portfolio_value": 100_000.0,
            "pockets": {"a": {"market_value": 50_000}, "b": {"market_value": 20_000}}}
    found = reconcile.check_pockets_sum(snap)
    assert found and "somme des poches" in found[0]


def test_duplicate_positions():
    alpaca = [{"symbol": "NVDA"}, {"symbol": "AAPL"}]
    ibkr   = [{"symbol": "NVDA"}, {"symbol": "MC.PA"}]
    found = reconcile.check_duplicate_positions(alpaca, ibkr)
    assert found == ["position en double Alpaca+IBKR : NVDA"]


def test_no_duplicate_when_eu_only():
    found = reconcile.check_duplicate_positions(
        [{"symbol": "AAPL"}], [{"symbol": "MC.PA"}])
    assert found == []


def test_equity_drift():
    assert reconcile.check_equity_drift(100_000, 104_000)   # 3.8 % > 2 %
    assert reconcile.check_equity_drift(100_000, 101_000) == []
    assert reconcile.check_equity_drift(None, 100_000) == []
