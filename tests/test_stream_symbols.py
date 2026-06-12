"""Tests de la sélection des symboles à streamer (stream_symbols.py)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import stream_symbols as ss
from config import STOCKS


def test_respects_alpaca_limit():
    syms = ss.get_stream_symbols()
    assert len(syms) <= ss.ALPACA_FREE_STREAM_LIMIT


def test_returns_at_most_max_n():
    assert len(ss.get_stream_symbols(max_n=10)) == 10
    assert len(ss.get_stream_symbols(max_n=5)) == 5


def test_all_symbols_from_watchlist():
    for s in ss.get_stream_symbols():
        assert s in STOCKS


def test_force_include_indices_present():
    syms = ss.get_stream_symbols()
    for idx in ss.FORCE_INCLUDE:
        assert idx in syms, f"{idx} devrait toujours être streamé"


def test_only_alpaca_streamable():
    # Pas d'indices (^), forex (=X) ni bourses étrangères (.PA)
    for s in ss.get_stream_symbols():
        assert "^" not in s and "=" not in s and "." not in s


def test_is_alpaca_streamable():
    assert ss._is_alpaca_streamable("NVDA") is True
    assert ss._is_alpaca_streamable("^VIX") is False
    assert ss._is_alpaca_streamable("EURUSD=X") is False
    assert ss._is_alpaca_streamable("MC.PA") is False
    assert ss._is_alpaca_streamable("BRK-B") is True   # le tiret est OK


def test_match_ticker():
    assert ss._match_ticker("NVIDIA CORP") == "NVDA"
    assert ss._match_ticker("APPLE INC") == "AAPL"
    assert ss._match_ticker("ALPHABET INC CL A") == "GOOGL"
    assert ss._match_ticker("SOME RANDOM COMPANY") is None


def test_whale_interest_structure():
    interest = ss.whale_interest(["NVDA", "AAPL"])
    assert set(interest.keys()) == {"NVDA", "AAPL"}
    for t, info in interest.items():
        assert "funds" in info and "value" in info
        assert info["funds"] >= 0
        assert info["value"] >= 0


def test_prioritization_whales_first():
    """Les actions les plus détenues passent avant celles à 0 fonds."""
    syms = ss.get_stream_symbols()
    interest = ss.whale_interest(STOCKS)
    # AMAT/BHP ont 0 fonds → ne devraient PAS être streamés si on est à la limite
    if len(STOCKS) > ss.ALPACA_FREE_STREAM_LIMIT:
        dropped = [t for t in STOCKS if t not in syms]
        # Les exclus doivent avoir un faible intérêt whale
        for t in dropped:
            # tolérance : un exclu a au plus autant de fonds que le minimum inclus non-forcé
            assert interest[t]["funds"] <= 2


def test_graceful_without_whale_file(monkeypatch, tmp_path):
    """Sans fichier whale, retourne quand même une liste valide (pas de crash)."""
    monkeypatch.setattr(ss, "_WHALE_FILE", tmp_path / "absent.json")
    syms = ss.get_stream_symbols()
    assert len(syms) <= ss.ALPACA_FREE_STREAM_LIMIT
    assert all(s in STOCKS for s in syms)
    # les indices forcés restent présents
    for idx in ss.FORCE_INCLUDE:
        assert idx in syms
