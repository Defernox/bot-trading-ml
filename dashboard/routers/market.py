"""Routes marché : prix/chandelles, cotations, ticker-bar, movers, news, macro."""

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from services import (_build_all_movers, _build_price, _build_ticker_bar,
                      _cached_swr, _yf_snapshot)

router = APIRouter(tags=["market"])


@router.get("/api/price/{ticker}")
async def get_price(ticker: str, period: str = "1mo", interval: str = "1d"):
    try:
        key = f"price_{ticker}_{period}_{interval}"
        result = await _cached_swr(key, 30.0,
                                   lambda: _build_price(ticker, period, interval))
        if result.get("error"):
            return JSONResponse(result, status_code=404)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/quote/{ticker}")
async def get_quote(ticker: str):
    try:
        row = await _cached_swr(f"quote_{ticker}", 5.0,
                                lambda: _yf_snapshot(ticker))
        if row.get("price") is None:
            return JSONResponse({"error": "Cotation indisponible"}, status_code=404)
        prev   = row["price"] / (1 + row["change_pct"] / 100) if row["change_pct"] != -100 else 0
        change = round(row["price"] - prev, 2)
        return {"ticker": ticker, "price": row["price"],
                "change": change, "pct": row["change_pct"]}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/ticker-bar")
async def get_ticker_bar():
    """Prix temps réel (stream Alpaca, fallback yfinance) — réponse instantanée."""
    return await _cached_swr("ticker_bar", 5.0, _build_ticker_bar)


@router.get("/api/top-movers")
async def get_top_movers(direction: str = "up", n: int = 8):
    """Top N gainers/losers de la watchlist (tri local sur le même cache)."""
    data = await _cached_swr("top_movers_all", 15.0, _build_all_movers)
    movers = sorted(data.get("all", []), key=lambda x: x["change_pct"],
                    reverse=(direction == "up"))
    return {"movers": movers[:n]}


@router.get("/api/news")
async def get_news(ticker: str = "", q: str = "", limit: int = 30):
    """Actualités NewsAPI multi-sources (fallback yfinance, voir market_data)."""
    try:
        import market_data
        if ticker:
            result = await asyncio.to_thread(market_data.get_ticker_news, ticker, limit)
        else:
            result = await asyncio.to_thread(market_data.get_market_news, q, limit)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/macro")
async def get_macro():
    """Bandeau macro FRED : taux 10Y/2Y, spread, taux Fed, chômage, CPI YoY."""
    try:
        import market_data
        return await asyncio.to_thread(market_data.get_macro_snapshot)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/fundamentals/{ticker}")
async def get_fundamentals_route(ticker: str):
    """Fiche titre (modal) : fondamentaux FMP + actualités récentes du titre."""
    try:
        import market_data
        fundamentals, news = await asyncio.gather(
            asyncio.to_thread(market_data.get_fundamentals, ticker),
            asyncio.to_thread(market_data.get_ticker_news, ticker, 6),
        )
        return {**fundamentals, "news": news.get("articles", [])}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
