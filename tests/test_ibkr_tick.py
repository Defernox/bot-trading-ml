"""Tests de l'arrondi au tick Euronext (IBKRBroker._round_to_tick) — mocké, sans IB Gateway."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    from ml.execution_engine import IBKRBroker, IB_AVAILABLE
    _OK = IB_AVAILABLE
except Exception:
    _OK = False

pytestmark = pytest.mark.skipif(not _OK, reason="ib_insync indisponible")


# Table d'incréments réelle d'Euronext (extrait, rule 1874)
_EURONEXT_RULE = [
    SimpleNamespace(lowEdge=0.0,    increment=0.0001),
    SimpleNamespace(lowEdge=50.0,   increment=0.01),
    SimpleNamespace(lowEdge=100.0,  increment=0.02),
    SimpleNamespace(lowEdge=200.0,  increment=0.05),
    SimpleNamespace(lowEdge=500.0,  increment=0.1),
    SimpleNamespace(lowEdge=1000.0, increment=0.2),
]


class _FakeIB:
    """Mock minimal d'ib_insync pour tester la logique d'arrondi."""
    def reqContractDetails(self, contract):
        return [SimpleNamespace(marketRuleIds="1874,1874,1943")]
    def reqMarketRule(self, rid):
        return list(_EURONEXT_RULE)


@pytest.fixture
def broker():
    b = IBKRBroker()
    b.ib = _FakeIB()           # remplace la connexion réelle
    b._tick_rules_cache = {}
    return b


def test_round_200_500_band_tick_005(broker):
    # 452.916 dans le palier 200-500 (tick 0.05) → 452.90
    assert broker._round_to_tick(None, 452.916) == 452.9


def test_round_500_1000_band_tick_01(broker):
    # 571.068 dans le palier 500-1000 (tick 0.1) → 571.1
    assert broker._round_to_tick(None, 571.068) == 571.1


def test_round_100_200_band_tick_002(broker):
    # 161.6808 dans le palier 100-200 (tick 0.02) → 161.68
    assert broker._round_to_tick(None, 161.6808) == 161.68


def test_round_50_100_band_tick_001(broker):
    # 70.8768 dans le palier 50-100 (tick 0.01) → 70.88
    assert broker._round_to_tick(None, 70.8768) == 70.88


def test_rounded_prices_conform_to_tick(broker):
    # Tout prix arrondi doit être un multiple exact du tick de son palier
    for p in [452.916, 571.068, 161.6808, 70.8768, 305.33, 489.97]:
        r = broker._round_to_tick(None, p)
        # retrouver le tick du palier
        tick = 0.0001
        for pi in _EURONEXT_RULE:
            if r >= pi.lowEdge:
                tick = pi.increment
        assert abs(round(r / tick) * tick - r) < 1e-9, f"{r} non conforme au tick {tick}"


def test_fallback_on_error(broker):
    # Si reqContractDetails échoue → fallback round(2 décimales), pas de crash
    broker.ib = SimpleNamespace(reqContractDetails=lambda c: (_ for _ in ()).throw(RuntimeError("boom")))
    assert broker._round_to_tick(None, 123.4567) == 123.46
