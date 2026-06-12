"""Routes trading (Alpaca/IBKR) et portefeuille."""

import json

import numpy as np
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import alpaca_stream
import yfinance as yf
from services import (SNAPSHOT_FILE, _build_portfolio_summary, _cached_swr,
                      _get_cached, _set_cached)

router = APIRouter(tags=["trading"])


@router.get("/api/portfolio/summary")
async def get_portfolio_summary():
    """Vue synthétique du portefeuille (Alpaca + IBKR) — réponse instantanée."""
    try:
        return await _cached_swr("portfolio_summary", 5.0, _build_portfolio_summary)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/portfolio/metrics")
async def get_portfolio_metrics():
    hit, cached = _get_cached("portfolio_metrics", ttl=30.0)
    if hit:
        return cached
    if not SNAPSHOT_FILE.exists():
        return {"allocation": {}, "risk": {}, "snapshots": []}
    try:
        snaps = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
        if not snaps:
            return {"allocation": {}, "risk": {}, "snapshots": []}

        latest = snaps[-1]
        values  = [s["portfolio_value"] for s in snaps]
        returns = [(values[i] - values[i-1]) / values[i-1] for i in range(1, len(values))]

        # Sharpe 30j
        sharpe = 0.0
        if len(returns) >= 5:
            arr = np.array(returns[-30:])
            if arr.std() > 0:
                sharpe = float(((arr.mean() - 0.04/252) / arr.std()) * np.sqrt(252))

        # Drawdown max
        peak  = max(values)
        dd    = (latest["portfolio_value"] - peak) / peak if peak > 0 else 0

        # Win rate
        wins     = sum(1 for r in returns if r > 0)
        win_rate = round(wins / len(returns) * 100, 1) if returns else 0.0

        # Volatilité annualisée
        vol = 0.0
        if len(returns) >= 5:
            vol = round(float(np.std(returns[-30:]) * np.sqrt(252) * 100), 2)

        # Allocation des poches (dict {market_value} ou nombre brut toléré)
        pockets = latest.get("pockets", {})
        portfolio_value = latest["portfolio_value"] or 1

        def _pocket_value(v):
            if isinstance(v, dict):
                return float(v.get("market_value", v.get("value", 0)) or 0)
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        allocation = {
            k: round(_pocket_value(v) / portfolio_value * 100, 1)
            for k, v in pockets.items()
        } if pockets else {
            "passive_etf": 50.0, "active_stocks": 25.0,
            "forex_options": 15.0, "cash_reserve": 10.0,
        }

        result = {
            "allocation": allocation,
            "risk": {
                "sharpe":       round(sharpe, 3),
                "max_drawdown": round(dd * 100, 2),
                "win_rate":     win_rate,
                "avg_trade":    round(float(np.mean(returns[-30:])) * 100, 2) if returns else 0.0,
                "volatility":   vol,
                "beta":         None,   # nécessiterait un benchmark daily
            },
            "snapshots": [
                {"ts": s["timestamp"][:10], "value": s["portfolio_value"],
                 "daily_return": s.get("daily_return", 0)}
                for s in snaps[-90:]
            ],
        }
        _set_cached("portfolio_metrics", result)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/trade-log")
async def get_trade_log_route():
    from trading_engine import get_trade_log
    return {"trades": get_trade_log()}


@router.get("/api/trading/account")
async def get_trading_account():
    from trading_engine import ALPACA_MODE, get_account, get_positions
    try:
        account   = get_account()
        positions = get_positions()
        return {
            "mode":         ALPACA_MODE,
            "cash":         float(account.get("cash", 0)),
            "equity":       float(account.get("equity", 0)),
            "buying_power": float(account.get("buying_power", 0)),
            "pnl":          float(account.get("unrealized_pl", 0)),
            "positions":    positions,
        }
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/trading/orders")
async def get_trading_orders():
    from trading_engine import get_orders
    try:
        return {"orders": get_orders(limit=20)}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/trading/status")
async def get_auto_trade_status():
    from trading_engine import ALPACA_API_KEY, ALPACA_MODE, is_auto_trade_enabled
    return {
        "auto_trade_enabled": is_auto_trade_enabled(),
        "mode":               ALPACA_MODE,
        "configured":         bool(ALPACA_API_KEY),
    }


@router.post("/api/trading/toggle")
async def toggle_auto_trade(request: Request):
    # Le système à RÈGLES (trading_engine.auto_execute) est retiré : seul le
    # bot ML trade. Ce toggle l'activait par accident → activation refusée.
    from trading_engine import set_auto_trade
    body    = await request.json()
    enabled = bool(body.get("enabled"))
    if enabled:
        return JSONResponse(
            {"auto_trade_enabled": False,
             "error": "Système à règles retiré — seul le bot ML trade. "
                      "Activation impossible depuis le dashboard."},
            status_code=410)
    set_auto_trade(False)
    return {"auto_trade_enabled": False}


@router.post("/api/trading/auto-trade")
async def set_auto_trade_endpoint(request: Request):
    # Système à règles retiré (voir /api/trading/toggle) : activation refusée.
    from trading_engine import set_auto_trade
    body    = await request.json()
    enabled = bool(body.get("enabled", False))
    if enabled:
        return JSONResponse(
            {"auto_trade_enabled": False,
             "error": "Système à règles retiré — seul le bot ML trade."},
            status_code=410)
    set_auto_trade(False)
    return {"auto_trade_enabled": False}


@router.post("/api/trading/order")
async def place_order_endpoint(request: Request):
    """Passe un ordre manuel BUY/SELL via Alpaca."""
    body   = await request.json()
    ticker = body.get("ticker", "").upper().strip()
    qty    = int(body.get("qty", 0))
    side   = body.get("side", "buy").lower()

    if not ticker or qty < 1 or side not in ("buy", "sell"):
        return JSONResponse({"error": "Paramètres invalides (ticker, qty, side)"}, status_code=400)

    try:
        from trading_engine import ALPACA_API_KEY, place_order
        if not ALPACA_API_KEY:
            return JSONResponse({"error": "Clés Alpaca non configurées"}, status_code=503)

        # Récupérer le prix actuel
        snap = alpaca_stream.get_price(ticker)
        price = snap.price if snap else float(yf.Ticker(ticker).fast_info.last_price)

        # Calculer stop-loss et take-profit
        sl = round(price * 0.95, 2)   # -5%
        tp = round(price * 1.10, 2)   # +10%

        notional = price * qty
        order    = place_order(ticker, side, notional, sl, tp, price=price)
        return {"order_id": order.get("id"), "status": order.get("status"), "qty": qty, "ticker": ticker}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
