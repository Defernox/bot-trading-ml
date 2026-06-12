"""
Detection de volumes anormaux (whales) via yfinance.
(Les candles historiques sont une fonctionnalite payante sur Finnhub)
"""

import time
import yfinance as yf
from config import THRESHOLDS

# ── Cache TTL ────────────────────────────────────────────────
# Evite de re-télécharger 30j d'historique à chaque cycle (~40s).
# Les données de volume journalières ne changent pas à la seconde.
_CACHE: dict[str, tuple] = {}   # ticker → (result_or_None, timestamp)
_CACHE_TTL = 300   # 5 minutes


def check_volume_spike(ticker: str) -> dict | None:
    # Retourner le résultat en cache si encore valide
    now = time.monotonic()
    if ticker in _CACHE:
        cached_result, ts = _CACHE[ticker]
        if now - ts < _CACHE_TTL:
            return cached_result

    result = _fetch_volume_spike(ticker)
    _CACHE[ticker] = (result, now)
    return result


def _fetch_volume_spike(ticker: str) -> dict | None:
    try:
        hist = yf.Ticker(ticker).history(period="25d", interval="1d")

        if len(hist) < 5:
            return None

        current_volume = float(hist["Volume"].iloc[-1])
        avg_volume     = float(hist["Volume"].iloc[-21:-1].mean())
        current_price  = float(hist["Close"].iloc[-1])

        if avg_volume == 0:
            return None

        volume_ratio = current_volume / avg_volume

        if volume_ratio < THRESHOLDS["volume_multiplier"]:
            return None

        return {
            "type":            "VOLUME_WHALE",
            "ticker":          ticker,
            "current_volume":  int(current_volume),
            "avg_volume":      int(avg_volume),
            "volume_ratio":    round(volume_ratio, 2),
            "estimated_value": round(current_volume * current_price, 0),
            "current_price":   round(current_price, 2),
        }
    except Exception as e:
        print(f"[VOLUME ERROR] {ticker}: {e}")
        return None
