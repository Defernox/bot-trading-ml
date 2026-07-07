"""Tests market_data.py — NewsAPI / FRED / FMP (tout est mocké, zéro requête réelle)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import market_data


@pytest.fixture(autouse=True)
def _clear_cache():
    """Chaque test part d'un cache vide."""
    market_data._cache.clear()
    yield
    market_data._cache.clear()


def test_cache_bounded(monkeypatch):
    """_store purge les entrées les plus anciennes au-delà de _CACHE_MAX
    (les recherches news libres créeraient sinon des clés à l'infini)."""
    monkeypatch.setattr(market_data, "_CACHE_MAX", 5)
    for i in range(20):
        market_data._store(f"news_market_q{i}_30", {"i": i})
    assert len(market_data._cache) <= 5
    assert market_data._cached("news_market_q19_30", 600) == {"i": 19}   # récent gardé
    assert market_data._cached("news_market_q0_30", 600) is None         # ancien évincé


# ── sentiment_score ──────────────────────────────────────────────────────────

class TestSentiment:
    def test_bullish(self):
        assert market_data.sentiment_score("stocks surge on strong growth") > 0

    def test_bearish(self):
        assert market_data.sentiment_score("market crash warning risk") < 0

    def test_neutral(self):
        assert market_data.sentiment_score("the quarterly report was published") == 0.0

    def test_empty(self):
        assert market_data.sentiment_score("") == 0.0


# ── FRED macro ───────────────────────────────────────────────────────────────

def _fake_fred(series_id, limit=16):
    if series_id == "CPIAUCSL":
        # Série mensuelle AVEC TROU (oct. 2025 absent — comme en vrai) :
        # le calcul YoY doit matcher par date, pas par index.
        return [
            ("2026-05-01", 333.0), ("2026-04-01", 332.0), ("2026-03-01", 330.0),
            ("2026-02-01", 327.0), ("2026-01-01", 326.5), ("2025-12-01", 326.0),
            ("2025-11-01", 325.0), ("2025-09-01", 324.0), ("2025-08-01", 323.0),
            ("2025-07-01", 322.0), ("2025-06-01", 321.0), ("2025-05-01", 320.0),
            ("2025-04-01", 319.0),
        ]
    return [("2026-06-08", 4.56), ("2026-06-05", 4.55)]


class TestMacro:
    def test_unavailable_without_key(self):
        with patch.object(market_data, "is_configured", return_value=False):
            snap = market_data.get_macro_snapshot()
        assert snap["available"] is False
        assert snap["indicators"] == []

    def test_snapshot_values_and_yoy_with_gap(self):
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_fred_series", side_effect=_fake_fred):
            snap = market_data.get_macro_snapshot()
        assert snap["available"] is True
        by_id = {i["id"]: i for i in snap["indicators"]}
        assert by_id["DGS10"]["value"] == 4.56
        assert by_id["DGS10"]["delta"] == 0.01
        # CPI YoY : 333.0 / 320.0 (2025-05, matché par DATE malgré le trou) = +4.06%
        assert by_id["CPIAUCSL"]["value"] == pytest.approx(4.06, abs=0.01)

    def test_failed_snapshot_not_cached(self):
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_fred_series", side_effect=RuntimeError("down")):
            snap = market_data.get_macro_snapshot()
        assert snap["available"] is False
        assert market_data._cached("macro_snapshot", 1800) is None

    def test_snapshot_cached(self):
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_fred_series", side_effect=_fake_fred) as mock:
            market_data.get_macro_snapshot()
            market_data.get_macro_snapshot()
        # 6 séries × 1 seul passage (le 2e appel sort du cache)
        assert mock.call_count == len(market_data._FRED_SERIES)


# ── FMP fundamentals ─────────────────────────────────────────────────────────

_PROFILE = {
    "companyName": "Apple Inc.", "sector": "Technology", "industry": "Consumer Electronics",
    "exchange": "NASDAQ", "currency": "USD", "marketCap": 4.3e12, "beta": 1.09,
    "price": 292.0, "lastDividend": 1.05, "website": "https://apple.com",
    "description": "x" * 600, "ceo": "Tim Cook", "fullTimeEmployees": "164000",
}
_QUOTE = {"price": 292.5, "changePercentage": 0.8, "pe": 35.2, "eps": 8.3,
          "volume": 1000, "averageVolume": 2000, "yearLow": 195.0, "yearHigh": 317.4}


class TestFundamentals:
    def test_normalization(self):
        def fake_get(endpoint, symbol):
            return _PROFILE if endpoint == "profile" else _QUOTE
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_fmp_get", side_effect=fake_get):
            f = market_data.get_fundamentals("aapl")
        assert f["available"] is True
        assert f["ticker"] == "AAPL"
        assert f["name"] == "Apple Inc."
        assert f["pe"] == 35.2
        assert f["year_high"] == 317.4
        assert len(f["description"]) <= 400   # tronquée pour la modal

    def test_forex_skipped(self):
        with patch.object(market_data, "is_configured", return_value=True):
            f = market_data.get_fundamentals("EURUSD=X")
        assert f["available"] is False

    def test_without_key(self):
        with patch.object(market_data, "is_configured", return_value=False):
            assert market_data.get_fundamentals("AAPL")["available"] is False

    def test_eu_suffix_fallback_to_bare_symbol(self):
        calls = []
        def fake_get(endpoint, symbol):
            calls.append(symbol)
            if symbol == "MC.PA":
                return {}            # FMP ne connaît pas le suffixe
            return _PROFILE if endpoint == "profile" else _QUOTE
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_fmp_get", side_effect=fake_get):
            f = market_data.get_fundamentals("MC.PA")
        assert f["available"] is True
        assert "MC" in calls         # retombé sur le symbole nu

    def test_unknown_cached_negative(self):
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_fmp_get", return_value={}) as mock:
            market_data.get_fundamentals("ZZZZZ")
            market_data.get_fundamentals("ZZZZZ")   # 2e appel : cache négatif
        assert mock.call_count == 1   # 1 seul profil tenté (symbole déjà nu)


# ── News ─────────────────────────────────────────────────────────────────────

_NEWSAPI_ARTICLES = [
    {"title": "Stocks rally on strong growth", "description": "up",
     "source": {"name": "Reuters"}, "url": "https://r.com/1",
     "publishedAt": "2026-06-10T10:00:00Z", "urlToImage": ""},
    {"title": "[Removed]", "description": "", "source": {"name": ""},
     "url": "https://x.com", "publishedAt": "", "urlToImage": ""},
]


class TestNews:
    def test_market_news_newsapi(self):
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data.http_client, "get") as mock_get:
            mock_get.return_value.json.return_value = {
                "status": "ok", "articles": _NEWSAPI_ARTICLES}
            mock_get.return_value.raise_for_status = lambda: None
            result = market_data.get_market_news()
        assert result["provider"] == "newsapi"
        assert len(result["articles"]) == 1          # [Removed] filtré
        art = result["articles"][0]
        assert art["publisher"] == "Reuters"
        assert art["sentiment"] > 0

    def test_market_news_fallback_yf(self):
        with patch.object(market_data, "is_configured", return_value=False), \
             patch.object(market_data, "_yf_news", return_value=[{"title": "t", "link": "l",
                  "publisher": "", "date": "", "summary": "", "image": "",
                  "sentiment": 0.0, "source": "yahoo"}]):
            result = market_data.get_market_news()
        assert result["provider"] == "yahoo"
        assert len(result["articles"]) == 1

    def test_ticker_news_dedup(self):
        yf_arts = [{"title": "a", "link": "https://r.com/1", "publisher": "", "date": "",
                    "summary": "", "image": "", "sentiment": 0.0, "source": "yahoo"}]
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_yf_news", return_value=yf_arts), \
             patch.object(market_data, "_newsapi_get", return_value=[
                 {"title": "a", "link": "https://r.com/1", "publisher": "", "date": "",
                  "summary": "", "image": "", "sentiment": 0.0, "source": "newsapi"},
                 {"title": "b", "link": "https://r.com/2", "publisher": "", "date": "",
                  "summary": "", "image": "", "sentiment": 0.0, "source": "newsapi"},
             ]):
            result = market_data.get_ticker_news("AAPL")
        links = [a["link"] for a in result["articles"]]
        assert links.count("https://r.com/1") == 1   # dédupliqué
        assert "https://r.com/2" in links

    def test_news_never_raises(self):
        with patch.object(market_data, "is_configured", return_value=True), \
             patch.object(market_data, "_newsapi_get", side_effect=RuntimeError("down")), \
             patch.object(market_data, "_yf_news", side_effect=RuntimeError("down")):
            result = market_data.get_market_news()
        assert result["articles"] == []
