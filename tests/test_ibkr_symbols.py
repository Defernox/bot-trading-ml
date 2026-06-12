"""Tests de la reconstruction ticker depuis un contrat IBKR (dédup positions)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    from ml.execution_engine import IBKRBroker, IB_AVAILABLE
    _OK = IB_AVAILABLE
except Exception:
    _OK = False

pytestmark = pytest.mark.skipif(not _OK, reason="ib_insync/IBKRBroker indisponible")


class FakeContract:
    def __init__(self, secType="STK", symbol="", currency="USD",
                 primaryExchange="", exchange=""):
        self.secType = secType
        self.symbol = symbol
        self.currency = currency
        self.primaryExchange = primaryExchange
        self.exchange = exchange


@pytest.fixture
def broker():
    # __init__ ne se connecte pas → instanciation OK sans IB Gateway
    return IBKRBroker()


def test_forex_eurusd(broker):
    c = FakeContract(secType="CASH", symbol="EUR", currency="USD")
    assert broker._contract_to_ticker(c) == "EURUSD=X"


def test_forex_usdjpy(broker):
    c = FakeContract(secType="CASH", symbol="USD", currency="JPY")
    assert broker._contract_to_ticker(c) == "USDJPY=X"


def test_eu_paris_stock(broker):
    # MC sur SBF → MC.PA  (LE bug du rachat en boucle)
    c = FakeContract(secType="STK", symbol="MC", primaryExchange="SBF")
    assert broker._contract_to_ticker(c) == "MC.PA"


def test_eu_amsterdam_stock(broker):
    c = FakeContract(secType="STK", symbol="ASML", primaryExchange="AEB")
    assert broker._contract_to_ticker(c) == "ASML.AS"


def test_us_stock_unchanged(broker):
    c = FakeContract(secType="STK", symbol="NVDA", exchange="SMART")
    assert broker._contract_to_ticker(c) == "NVDA"


def test_exchange_fallback_to_exchange_field(broker):
    # Si primaryExchange vide, utiliser exchange
    c = FakeContract(secType="STK", symbol="SAN", primaryExchange="", exchange="SBF")
    assert broker._contract_to_ticker(c) == "SAN.PA"


def test_roundtrip_matches_trading_ticker(broker):
    # Le ticker reconstruit doit correspondre au ticker tradé (dédup OK)
    for tk, c in [
        ("MC.PA",    FakeContract("STK", "MC",  primaryExchange="SBF")),
        ("AIR.PA",   FakeContract("STK", "AIR", primaryExchange="SBF")),
        ("EURUSD=X", FakeContract("CASH", "EUR", currency="USD")),
        ("NVDA",     FakeContract("STK", "NVDA", exchange="SMART")),
    ]:
        assert broker._contract_to_ticker(c) == tk
