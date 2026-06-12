"""
stream_symbols.py — Sélection des symboles à streamer en temps réel (Alpaca)
=============================================================================
Le plan Alpaca gratuit (IEX) limite le flux WebSocket à 30 symboles.
Notre watchlist en compte 34 → il faut prioriser.

Stratégie : on streame en priorité les actions les plus détenues par les
grands fonds ("whales", via les dépôts 13F) + les indices de référence
(SPY, QQQ) indispensables au contexte de marché. Les symboles non retenus
ne sont PAS perdus : ils basculent sur yfinance (latence ~1 s au lieu du
temps réel).

Usage :
    from stream_symbols import get_stream_symbols
    alpaca_stream.start(get_stream_symbols())   # ≤ 30 symboles, priorisés
"""

from __future__ import annotations

import json
from pathlib import Path

from config import STOCKS

# Limite du plan Alpaca gratuit (IEX) — flux WebSocket
ALPACA_FREE_STREAM_LIMIT = 30

# Indices toujours streamés (contexte de marché, même si peu détenus par les fonds)
FORCE_INCLUDE = ["SPY", "QQQ"]

_WHALE_FILE = Path(__file__).parent / "data" / "whale_holdings.json"

# Mapping nom d'émetteur SEC (13F) → ticker de notre watchlist
WATCHLIST_ALIASES: dict[str, list[str]] = {
    "NVDA": ["NVIDIA"],
    "MSFT": ["MICROSOFT"],
    "GOOGL": ["ALPHABET"],
    "AMZN": ["AMAZON"],
    "META": ["META PLATFORMS", "FACEBOOK"],
    "AAPL": ["APPLE"],
    "TSLA": ["TESLA"],
    "AMD": ["ADVANCED MICRO"],
    "AVGO": ["BROADCOM"],
    "ASML": ["ASML"],
    "TSM": ["TAIWAN SEMICON"],
    "AMAT": ["APPLIED MATERIALS"],
    "LRCX": ["LAM RESEARCH"],
    "KLAC": ["KLA CORP", "KLA-TENCOR"],
    "LMT": ["LOCKHEED"],
    "RTX": ["RTX", "RAYTHEON"],
    "NOC": ["NORTHROP"],
    "HII": ["HUNTINGTON INGALLS"],
    "CCJ": ["CAMECO"],
    "FCX": ["FREEPORT"],
    "ALB": ["ALBEMARLE"],
    "RIO": ["RIO TINTO"],
    "BHP": ["BHP"],
    "MP": ["MP MATERIALS"],
    "VRT": ["VERTIV"],
    "ETN": ["EATON"],
    "CEG": ["CONSTELLATION ENERGY"],
    "VST": ["VISTRA"],
    "NEE": ["NEXTERA"],
    "GEV": ["GE VERNOVA"],
    "SPY": ["SPDR S&P 500"],
    "RSP": ["INVESCO S&P 500 EQUAL"],
    "QQQ": ["INVESCO QQQ"],
    "BRK-B": ["BERKSHIRE"],
}


def _match_ticker(issuer: str) -> str | None:
    iss = issuer.upper()
    for tk, aliases in WATCHLIST_ALIASES.items():
        for a in aliases:
            if a in iss:
                return tk
    return None


def whale_interest(tickers: list[str]) -> dict[str, dict]:
    """
    Pour chaque ticker, calcule l'intérêt des whales :
      {ticker: {"funds": nb de fonds détenteurs, "value": valeur totale détenue}}
    Robuste : retourne des zéros si le fichier whale est absent.
    """
    interest = {t: {"funds": 0, "value": 0.0} for t in tickers}
    if not _WHALE_FILE.exists():
        return interest
    try:
        data = json.loads(_WHALE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return interest

    holders: dict[str, set] = {t: set() for t in tickers}
    for cik, fund in data.items():
        fund_id = fund.get("manager", cik)
        for h in fund.get("holdings", {}).values():
            tk = _match_ticker(h.get("issuer", ""))
            if tk in interest:
                interest[tk]["value"] += float(h.get("value", 0) or 0)
                holders[tk].add(fund_id)
    for t in tickers:
        interest[t]["funds"] = len(holders[t])
    return interest


def _is_alpaca_streamable(ticker: str) -> bool:
    """Actions/ETF US uniquement (pas d'indices ^, forex =X, ni bourses EU .PA…)."""
    return not any(c in ticker for c in ("^", "=", "."))


def get_stream_symbols(max_n: int = ALPACA_FREE_STREAM_LIMIT) -> list[str]:
    """
    Retourne la liste priorisée des symboles à streamer (≤ max_n).
    Tri : indices forcés d'abord, puis par nb de fonds whales, puis valeur détenue.
    """
    # Univers streamable (US equities only)
    universe = [t for t in STOCKS if _is_alpaca_streamable(t)]
    interest = whale_interest(universe)

    def sort_key(t: str):
        forced = 1 if t in FORCE_INCLUDE else 0
        info = interest.get(t, {"funds": 0, "value": 0.0})
        return (forced, info["funds"], info["value"])

    ranked = sorted(universe, key=sort_key, reverse=True)
    return ranked[:max_n]


if __name__ == "__main__":
    syms = get_stream_symbols()
    interest = whale_interest(STOCKS)
    print(f"Symboles streames en temps reel ({len(syms)}/{len(STOCKS)}, limite {ALPACA_FREE_STREAM_LIMIT}) :")
    for i, t in enumerate(syms, 1):
        info = interest.get(t, {})
        tag = "  [INDICE]" if t in FORCE_INCLUDE else ""
        print(f"  {i:2}. {t:<7} {info.get('funds',0)} fonds{tag}")
    dropped = [t for t in STOCKS if t not in syms]
    print(f"\nBascules sur yfinance (latence ~1s) : {', '.join(dropped) or 'aucun'}")
