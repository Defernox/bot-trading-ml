"""
Surveillance des variations de prix.

Stratégie double-source :
  1. Alpaca WebSocket (alpaca_stream.py) — latence < 100 ms, temps réel
     → utilisé si le stream est actif ET que le snapshot est frais (< 60 s)
  2. Finnhub REST /quote — fallback, rate-limité (60 req/min, 1 s/ticker)
     → protégé par un circuit breaker (5 échecs → OPEN pendant 60 s)

La source utilisée est transparente pour l'appelant.
"""

from finnhub_client import client, finnhub_cb
from config import THRESHOLDS
import alpaca_stream


def get_pct_change(ticker: str) -> float | None:
    """Variation % du jour, SANS seuil (sert de référence marché, ex. SPY)."""
    snap = alpaca_stream.get_price(ticker)
    if snap is not None:
        return round(snap.pct_change, 2)
    try:
        quote = finnhub_cb.call(client.quote, ticker)
        if quote and quote.get("c", 0):
            return round(quote.get("dp") or 0.0, 2)
    except Exception:
        pass
    return None


def check_price_change(ticker: str) -> dict | None:
    """
    Vérifie si le ticker a bougé au-delà du seuil configuré.
    Retourne un dict alerte ou None.
    """
    # ── Source 1 : Alpaca WebSocket (temps réel) ─────────────
    snap = alpaca_stream.get_price(ticker)
    if snap is not None:
        pct_change = round(snap.pct_change, 2)
        if abs(pct_change) < THRESHOLDS["price_change_pct"]:
            return None
        return {
            "type":         "PRIX",
            "ticker":       ticker,
            "direction":    "HAUSSE" if pct_change > 0 else "BAISSE",
            "pct_change":   pct_change,
            "price_now":    round(snap.price, 2),
            "price_before": round(snap.prev_close, 2),
            "source":       "alpaca_stream",
        }

    # ── Source 2 : Finnhub REST (fallback) ───────────────────
    try:
        quote = finnhub_cb.call(client.quote, ticker)

        # Finnhub renvoie 0 si le marché est fermé ou ticker inconnu
        if not quote or quote.get("c", 0) == 0:
            return None

        price_now    = round(quote["c"],  2)
        price_before = round(quote["pc"], 2)
        pct_change   = round(quote.get("dp", 0.0), 2)

        if price_before == 0:
            return None
        if abs(pct_change) < THRESHOLDS["price_change_pct"]:
            return None

        return {
            "type":         "PRIX",
            "ticker":       ticker,
            "direction":    "HAUSSE" if pct_change > 0 else "BAISSE",
            "pct_change":   pct_change,
            "price_now":    price_now,
            "price_before": price_before,
            "source":       "finnhub",
        }

    except RuntimeError as e:
        # Circuit breaker ouvert — on logue une seule fois
        print(f"[PRIX] {ticker}: {e}")
        return None
    except Exception as e:
        print(f"[PRIX ERROR] {ticker}: {e}")
        return None
