"""
market_data.py — Sources de données externes (NewsAPI, FRED, FMP)
==================================================================
Module central pour les données d'enrichissement du dashboard :

  - get_market_news()    : actualités multi-sources NewsAPI (fallback yfinance)
  - get_ticker_news()    : actualités d'un titre précis (NewsAPI + yfinance)
  - get_macro_snapshot() : indicateurs macro FRED (taux, spread, CPI, chômage)
  - get_fundamentals()   : profil + quote FMP d'un titre (cap, PE, beta, secteur…)

Règles :
  - Dégradation propre : sans clé ou en cas d'erreur réseau → résultat vide ou
    fallback, JAMAIS d'exception qui remonte au dashboard.
  - Cache TTL en mémoire par fonction (les plans gratuits sont limités :
    NewsAPI 100 req/j, FMP 250 req/j, FRED illimité mais lent).
  - ⚠️ FMP : les comptes récents n'ont accès QU'AUX endpoints /stable/
    (les /api/v3/ historiques renvoient 403 Forbidden).
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import http_client

from api_keys import get, is_configured

log = logging.getLogger("market_data")

TIMEOUT = 12

# ── Cache TTL simple (thread-safe) ───────────────────────────────────────────
_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()
_CACHE_MAX = 256          # borne le cache (les recherches news libres créent des clés uniques)


def _cached(key: str, ttl: float):
    with _cache_lock:
        item = _cache.get(key)
        if item and time.monotonic() - item[0] < ttl:
            return item[1]
    return None


def _store(key: str, value) -> None:
    with _cache_lock:
        _cache[key] = (time.monotonic(), value)
        if len(_cache) > _CACHE_MAX:
            # purge les entrées les plus anciennes (clés de recherche news qui
            # s'accumuleraient sinon sans jamais être réécrites)
            oldest = sorted(_cache.items(), key=lambda kv: kv[1][0])
            for k, _ in oldest[: len(_cache) - _CACHE_MAX]:
                _cache.pop(k, None)


# ── Sentiment (même lexique que le dashboard historique) ─────────────────────
_BULLISH = {
    "surge", "soar", "rally", "beat", "record", "upgrade", "buy", "strong",
    "growth", "profit", "bullish", "gain", "rises", "jumps", "boom", "positive",
    "hausse", "rebond", "achat", "croissance", "bénéfice", "haussier",
}
_BEARISH = {
    "crash", "plunge", "drop", "fall", "miss", "downgrade", "sell", "weak",
    "loss", "decline", "bearish", "cut", "slump", "warning", "risk", "fear",
    "chute", "baisse", "perte", "vente", "risque", "avertissement", "baissier",
}


def sentiment_score(text: str) -> float:
    """+1 haussier, -1 baissier, 0 neutre (lexique simple)."""
    words = set(text.lower().split())
    bull, bear = len(words & _BULLISH), len(words & _BEARISH)
    total = bull + bear
    return round((bull - bear) / total, 2) if total else 0.0


# ═════════════════════════════════════════════════════════════════════════════
# NewsAPI — actualités multi-sources
# ═════════════════════════════════════════════════════════════════════════════

def _newsapi_get(endpoint: str, params: dict) -> list[dict]:
    """Appel NewsAPI brut → liste d'articles normalisés. Lève en cas d'erreur."""
    r = http_client.get(
        f"https://newsapi.org/v2/{endpoint}",
        params=params,
        headers={"X-Api-Key": get("NEWSAPI_KEY")},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("status") != "ok":
        raise RuntimeError(j.get("message", "réponse NewsAPI inattendue"))
    out = []
    for a in j.get("articles", []):
        title = a.get("title") or ""
        if not title or title == "[Removed]":
            continue
        desc = a.get("description") or ""
        out.append({
            "title":     title,
            "publisher": (a.get("source") or {}).get("name", ""),
            "link":      a.get("url", "#"),
            "date":      a.get("publishedAt", ""),
            "summary":   desc,
            "image":     a.get("urlToImage") or "",
            "sentiment": sentiment_score(f"{title} {desc}"),
            "source":    "newsapi",
        })
    return out


def _yf_news(ticker: str, limit: int = 15) -> list[dict]:
    """Fallback yfinance (gratuit, sans clé)."""
    import yfinance as yf
    out = []
    for n in (yf.Ticker(ticker).news or [])[:limit]:
        content = n.get("content", {})
        title   = content.get("title", "")
        if not title:
            continue
        summary = content.get("summary", "")
        out.append({
            "title":     title,
            "publisher": content.get("provider", {}).get("displayName", ""),
            "link":      content.get("canonicalUrl", {}).get("url", "#"),
            "date":      content.get("pubDate", ""),
            "summary":   summary,
            "image":     "",
            "sentiment": sentiment_score(f"{title} {summary}"),
            "source":    "yahoo",
        })
    return out


def get_market_news(query: str = "", limit: int = 30) -> dict:
    """
    Actualités générales de marché (ou recherche libre si `query`).
    NewsAPI si configurée, sinon fallback yfinance sur SPY.
    Cache 10 min par requête (plan gratuit : 100 req/jour).
    """
    key = f"news_market_{query.lower()}_{limit}"
    hit = _cached(key, 600)
    if hit is not None:
        return hit

    articles: list[dict] = []
    provider = "yahoo"
    if is_configured("NEWSAPI_KEY"):
        try:
            if query:
                articles = _newsapi_get("everything", {
                    "q": query, "language": "en", "sortBy": "publishedAt",
                    "pageSize": min(limit, 50),
                    "from": (datetime.now(timezone.utc) - timedelta(days=7)).date().isoformat(),
                })
            else:
                articles = _newsapi_get("top-headlines", {
                    "category": "business", "language": "en",
                    "pageSize": min(limit, 50),
                })
            provider = "newsapi"
        except Exception as e:
            log.warning(f"NewsAPI indisponible ({e}) — fallback yfinance")
    if not articles:
        try:
            articles = _yf_news(query or "SPY", limit)
        except Exception as e:
            log.warning(f"yfinance news indisponible : {e}")

    result = {"articles": articles[:limit], "provider": provider, "query": query}
    _store(key, result)
    return result


def get_ticker_news(ticker: str, limit: int = 10) -> dict:
    """
    Actualités d'UN titre : yfinance (ciblé, gratuit) complété par NewsAPI.
    Cache 10 min.
    """
    key = f"news_ticker_{ticker.upper()}_{limit}"
    hit = _cached(key, 600)
    if hit is not None:
        return hit

    articles: list[dict] = []
    try:
        articles = _yf_news(ticker, limit)
    except Exception as e:
        log.debug(f"yfinance news {ticker} : {e}")

    # Complément NewsAPI si on manque d'articles (requête sur le symbole "nu")
    if len(articles) < limit and is_configured("NEWSAPI_KEY"):
        base = ticker.split(".")[0].split("=")[0]
        try:
            seen = {a["link"] for a in articles}
            for a in _newsapi_get("everything", {
                "q": base, "language": "en", "sortBy": "publishedAt",
                "pageSize": limit,
                "from": (datetime.now(timezone.utc) - timedelta(days=7)).date().isoformat(),
            }):
                if a["link"] not in seen:
                    articles.append(a)
        except Exception as e:
            log.debug(f"NewsAPI {ticker} : {e}")

    result = {"articles": articles[:limit], "ticker": ticker}
    _store(key, result)
    return result


# ═════════════════════════════════════════════════════════════════════════════
# FRED — indicateurs macro
# ═════════════════════════════════════════════════════════════════════════════

# Séries affichées dans le bandeau macro du dashboard
_FRED_SERIES = {
    "DGS10":    {"label": "Taux 10 ans US",    "unit": "%"},
    "DGS2":     {"label": "Taux 2 ans US",     "unit": "%"},
    "T10Y2Y":   {"label": "Spread 10Y-2Y",     "unit": "%"},
    "FEDFUNDS": {"label": "Taux Fed",          "unit": "%"},
    "UNRATE":   {"label": "Chômage US",        "unit": "%"},
    "CPIAUCSL": {"label": "Inflation CPI",     "unit": "% an", "yoy": True},
}


def _fred_series(series_id: str, limit: int = 16) -> list[tuple[str, float]]:
    """Dernières observations valides (date, valeur) d'une série FRED."""
    r = http_client.get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={
            "series_id": series_id, "api_key": get("FRED_API_KEY"),
            "file_type": "json", "limit": limit, "sort_order": "desc",
        },
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for obs in r.json().get("observations", []):
        try:
            out.append((obs["date"], float(obs["value"])))
        except (TypeError, ValueError):
            continue  # valeur "." = trou de données FRED
    return out


def get_macro_snapshot() -> dict:
    """
    Bandeau macro : valeur actuelle + delta de chaque série FRED.
    CPI exprimé en glissement annuel (YoY). Cache 30 min (données quotidiennes).
    Sans clé FRED → {"available": False}.
    """
    hit = _cached("macro_snapshot", 1800)
    if hit is not None:
        return hit

    if not is_configured("FRED_API_KEY"):
        return {"available": False, "indicators": []}

    indicators = []
    for sid, meta in _FRED_SERIES.items():
        try:
            obs = _fred_series(sid)
            if not obs:
                continue
            if meta.get("yoy"):
                # CPI : niveau d'indice → inflation = variation sur 12 mois.
                # Match par DATE (les séries FRED peuvent avoir des trous,
                # ex. oct. 2025 manquant → l'index 12 serait faux).
                def _yoy(idx: int, obs=obs) -> float | None:
                    ref_date, ref_val = obs[idx]
                    target = f"{int(ref_date[:4]) - 1}{ref_date[4:]}"
                    base = next((v for d, v in obs if d == target), None)
                    return round((ref_val / base - 1) * 100, 2) if base else None

                if len(obs) < 13:
                    continue
                latest_date = obs[0][0]
                value = _yoy(0)
                if value is None:
                    continue
                prev = _yoy(1)
                if prev is None:
                    prev = value
            else:
                latest_date, value = obs[0]
                prev = obs[1][1] if len(obs) > 1 else value
            indicators.append({
                "id":     sid,
                "label":  meta["label"],
                "value":  round(value, 2),
                "prev":   round(prev, 2),
                "delta":  round(value - prev, 2),
                "unit":   meta["unit"],
                "date":   latest_date,
            })
        except Exception as e:
            log.debug(f"FRED {sid} : {e}")

    result = {
        "available": bool(indicators),
        "indicators": indicators,
        "updated": datetime.now(timezone.utc).isoformat(),
    }
    if indicators:           # ne pas cacher un échec total 30 min
        _store("macro_snapshot", result)
    return result


# ═════════════════════════════════════════════════════════════════════════════
# FMP — fondamentaux d'un titre (endpoints /stable/ UNIQUEMENT)
# ═════════════════════════════════════════════════════════════════════════════

def _fmp_get(endpoint: str, symbol: str) -> dict:
    """GET /stable/{endpoint}?symbol=… → premier élément de la liste (ou {})."""
    r = http_client.get(
        f"https://financialmodelingprep.com/stable/{endpoint}",
        params={"symbol": symbol, "apikey": get("FMP_API_KEY")},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    j = r.json()
    if isinstance(j, list) and j:
        return j[0]
    return {}


def get_fundamentals(ticker: str) -> dict:
    """
    Profil + quote FMP d'un titre, normalisés pour la modal du dashboard.
    Cache 1 h (250 req/jour). Sans clé / titre inconnu → {"available": False}.
    NB : FMP couvre mal les suffixes EU (.PA) — on tente tel quel, puis symbole nu.
    """
    tick = ticker.upper()
    key = f"fundamentals_{tick}"
    hit = _cached(key, 3600)
    if hit is not None:
        return hit

    if not is_configured("FMP_API_KEY") or "=" in tick:   # pas de forex chez FMP
        return {"available": False, "ticker": tick}

    profile, quote = {}, {}
    for symbol in dict.fromkeys([tick, tick.split(".")[0]]):   # dédup, ordre gardé
        try:
            profile = _fmp_get("profile", symbol)
            if profile:
                quote = _fmp_get("quote", symbol)
                break
        except Exception as e:
            log.debug(f"FMP {symbol} : {e}")

    if not profile:
        result = {"available": False, "ticker": tick}
        _store(key, result)   # éviter de re-burn du quota sur les inconnus
        return result

    result = {
        "available":   True,
        "ticker":      tick,
        "name":        profile.get("companyName", ""),
        "sector":      profile.get("sector", ""),
        "industry":    profile.get("industry", ""),
        "exchange":    profile.get("exchange", ""),
        "currency":    profile.get("currency", "USD"),
        "market_cap":  profile.get("marketCap", 0),
        "beta":        profile.get("beta", 0),
        "price":       quote.get("price", profile.get("price", 0)),
        "change_pct":  quote.get("changePercentage", 0),
        "pe":          quote.get("pe", 0),
        "eps":         quote.get("eps", 0),
        "volume":      quote.get("volume", 0),
        "avg_volume":  quote.get("averageVolume", 0),
        "year_low":    quote.get("yearLow", 0),
        "year_high":   quote.get("yearHigh", 0),
        "dividend":    profile.get("lastDividend", 0),
        "website":     profile.get("website", ""),
        "description": (profile.get("description") or "")[:400],
        "ceo":         profile.get("ceo", ""),
        "employees":   profile.get("fullTimeEmployees", ""),
    }
    _store(key, result)
    return result


if __name__ == "__main__":
    import json
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print("— Macro FRED —")
    print(json.dumps(get_macro_snapshot(), indent=2, ensure_ascii=False))
    print("— Fondamentaux AAPL —")
    print(json.dumps(get_fundamentals("AAPL"), indent=2, ensure_ascii=False))
    print("— News marché —")
    arts = get_market_news(limit=5)
    print(f"  provider={arts['provider']}, {len(arts['articles'])} articles")
    for a in arts["articles"][:5]:
        print(f"  [{a['sentiment']:+.1f}] {a['title'][:70]}")
