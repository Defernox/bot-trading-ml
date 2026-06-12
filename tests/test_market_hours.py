"""Tests des heures de marché IBKR (Euronext + forex 24/5)."""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from ml.execution_engine import IBKRBroker

mo = IBKRBroker.is_market_open


def _utc(y, m, d, h, mn=0):
    return datetime(y, m, d, h, mn, tzinfo=timezone.utc)


# ── Forex 24/5 ────────────────────────────────────────────────

def test_forex_open_weekday():
    # Mardi 12h UTC → forex ouvert
    assert mo("EURUSD=X", _utc(2026, 6, 9, 12)) is True


def test_forex_closed_saturday():
    assert mo("EURUSD=X", _utc(2026, 6, 13, 12)) is False   # samedi


def test_forex_closed_sunday_morning():
    assert mo("EURUSD=X", _utc(2026, 6, 14, 10)) is False   # dimanche avant 22h


def test_forex_open_sunday_evening():
    assert mo("EURUSD=X", _utc(2026, 6, 14, 23)) is True    # dimanche après 22h → ouvre


def test_forex_closed_friday_night():
    assert mo("USDJPY=X", _utc(2026, 6, 12, 23)) is False   # vendredi après 22h


# ── Actions EU (Euronext, heures de Paris) ────────────────────
# Juin → CEST (UTC+2). 10h Paris = 8h UTC ; 18h Paris = 16h UTC.

def test_eu_open_midday():
    # Mardi 12h Paris = 10h UTC → ouvert
    assert mo("MC.PA", _utc(2026, 6, 9, 10)) is True


def test_eu_closed_before_open():
    # 8h Paris = 6h UTC → avant 9h, fermé
    assert mo("MC.PA", _utc(2026, 6, 9, 6)) is False


def test_eu_closed_after_close():
    # 18h Paris = 16h UTC → après 17h30, fermé
    assert mo("MC.PA", _utc(2026, 6, 9, 16)) is False


def test_eu_closed_weekend():
    assert mo("AIR.PA", _utc(2026, 6, 13, 10)) is False     # samedi


def test_eu_open_at_9h_paris():
    # 9h00 Paris = 7h UTC (CEST) → ouvre pile
    assert mo("OR.PA", _utc(2026, 6, 9, 7)) is True
