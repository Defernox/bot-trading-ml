"""Routes trading (Alpaca/IBKR) et portefeuille.

⚠️ Toutes les routes de LECTURE passent par `_cached_swr` (producteur SYNCHRONE
exécuté hors boucle d'événements). Avant, les appels REST Alpaca (`requests`,
timeout 10 s) tournaient DIRECTEMENT dans les handlers async → ils gelaient la
boucle uvicorn mono-thread, et la page Ordres (qui poll orders+account toutes les
8 s) gelait tout le dashboard → "crash". (Incident du 16/06, corrigé en profondeur.)
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import numpy as np
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import alpaca_stream
import yfinance as yf
from services import SNAPSHOT_FILE, _build_portfolio_summary, _cached_swr

router = APIRouter(tags=["trading"])

# ── Benchmark SPY (clôtures 1 an, cache 10 min — le producteur SWR tourne
#    toutes les 30 s, inutile de re-télécharger l'historique à chaque fois) ──
_SPY_BENCH_TTL = 600.0
_spy_bench: dict = {"t": 0.0, "data": None}


def _spy_history() -> tuple[list[str], list[float]] | None:
    """(dates ISO, clôtures) SPY sur 1 an — cache 10 min, stale si yfinance échoue."""
    import time as _t
    now = _t.monotonic()
    if _spy_bench["data"] is not None and now - _spy_bench["t"] < _SPY_BENCH_TTL:
        return _spy_bench["data"]
    try:
        closes = yf.Ticker("SPY").history(period="1y", interval="1d")["Close"].dropna()
        data = ([d.date().isoformat() for d in closes.index],
                [float(v) for v in closes.values])
        _spy_bench.update(t=now, data=data)
        return data
    except Exception:
        return _spy_bench["data"]      # dernière valeur connue, sinon None


# ── Producteurs SYNCHRONES (exécutés hors boucle via _cached_swr) ────────────

def _fetch_trading_account() -> dict:
    from trading_engine import ALPACA_MODE, get_account, get_positions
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


def _fetch_trading_orders() -> dict:
    from trading_engine import get_orders
    return {"orders": get_orders(limit=20)}


def _build_portfolio_metrics() -> dict:
    """Métriques de risque (Sharpe, DD, win rate…) depuis les snapshots."""
    if not SNAPSHOT_FILE.exists():
        return {"allocation": {}, "risk": {}, "snapshots": []}
    snaps = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    if not snaps:
        return {"allocation": {}, "risk": {}, "snapshots": []}

    latest = snaps[-1]
    # Rendements STOCKÉS par le tracker (pontés par broker + garde anti saut
    # d'assiette). Recalculer sur les valeurs brutes mélangeait P&L et
    # connexions IB Gateway (±1 M$) → drawdown -91 %, volatilité 6000 %...
    returns = []
    for s in snaps[1:]:
        r = float(s.get("daily_return", 0) or 0)
        returns.append(0.0 if abs(r) > 0.5 else r)

    sharpe = 0.0
    if len(returns) >= 5:
        arr = np.array(returns[-30:])
        if arr.std() > 0:
            sharpe = float(((arr.mean() - 0.04/252) / arr.std()) * np.sqrt(252))

    # Drawdown sur la courbe d'equity RECONSTITUÉE des rendements propres
    curve = np.cumprod([1.0 + r for r in returns]) if returns else np.array([1.0])
    peak  = float(curve.max())
    dd    = (float(curve[-1]) - peak) / peak if peak > 0 else 0.0
    wins     = sum(1 for r in returns if r > 0)
    win_rate = round(wins / len(returns) * 100, 1) if returns else 0.0
    vol = 0.0
    if len(returns) >= 5:
        vol = round(float(np.std(returns[-30:]) * np.sqrt(252) * 100), 2)

    # P&L par période CALENDAIRE (depuis lundi / le 1er du mois / le 1er janvier),
    # cumul des ponts par broker + benchmark SPY et alpha sur la même fenêtre.
    from ml.portfolio_tracker import benchmark_period_pct, period_pnl
    today = datetime.now(timezone.utc).date()
    spy = _spy_history()
    periods = {}
    for name, start in (
        ("day",   today.isoformat()),
        ("week",  (today - timedelta(days=today.weekday())).isoformat()),
        ("month", today.replace(day=1).isoformat()),
        ("year",  today.replace(month=1, day=1).isoformat()),
    ):
        p = period_pnl(snaps, start)
        if spy:
            # Périmètre ÉGAL : si l'historique du bot est plus court que la
            # période (ex. « Année » mais suivi démarré en juillet), le SPY est
            # mesuré depuis la 1re journée suivie — sinon l'alpha compare
            # 6 jours de bot à 6 mois de SPY.
            first_day = str(snaps[0].get("timestamp", ""))[:10]
            if start <= first_day:
                bench_start = (date.fromisoformat(first_day)
                               + timedelta(days=1)).isoformat()
            else:
                bench_start = start
            spy_pct = benchmark_period_pct(spy[0], spy[1], bench_start)
            if spy_pct is not None:
                p["spy_pct"] = spy_pct
                p["alpha"]   = round(p["pct"] - spy_pct, 2)
        periods[name] = p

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
    return {
        "allocation": allocation,
        "periods": periods,
        "risk": {
            "sharpe":       round(sharpe, 3),
            "max_drawdown": round(dd * 100, 2),
            "win_rate":     win_rate,
            "avg_trade":    round(float(np.mean(returns[-30:])) * 100, 2) if returns else 0.0,
            "volatility":   vol,
            "beta":         None,
        },
        "snapshots": [
            {"ts": s["timestamp"][:10], "value": s["portfolio_value"],
             "daily_return": s.get("daily_return", 0),
             "alpaca": s.get("equity_alpaca"), "ibkr": s.get("equity_ibkr")}
            for s in snaps[-90:]
        ],
    }


def _build_allocation() -> dict:
    """État de l'allocateur passif réactif : régime VIX, exposition, cible vs réel."""
    import allocator
    from trading_engine import ALPACA_API_KEY, get_account, get_positions

    state = allocator._load_state()
    vix = allocator.current_vix()
    regime = allocator.regime_from_vix(vix, state.get("last_regime"))
    expo = allocator.REGIME_EXPOSURE.get(regime, 1.0)
    weights = allocator.TARGET_WEIGHTS

    equity, current = 0.0, {}
    if ALPACA_API_KEY:
        try:
            equity = float(get_account().get("equity", 0) or 0)
            current = {p.get("symbol"): float(p.get("market_value", 0) or 0)
                       for p in get_positions()}
        except Exception:
            pass

    target = allocator.target_dollars(equity, regime)
    assets = []
    for t, w in weights.items():
        cur, tgt = current.get(t, 0.0), target.get(t, 0.0)
        assets.append({
            "ticker": t, "weight": round(w * 100, 1),
            "current": round(cur, 2), "target": round(tgt, 2),
            "current_pct": round(cur / equity * 100, 1) if equity else 0.0,
            "target_pct":  round(tgt / equity * 100, 1) if equity else 0.0,
        })
    off = [{"ticker": t, "value": round(v, 2)} for t, v in current.items()
           if t not in weights and v > 1.0]
    return {"regime": regime, "vix": vix, "exposure_pct": round(expo * 100),
            "equity": round(equity, 2), "assets": assets, "off_target": off,
            "last_rebalance": state.get("last_rebalance")}


@router.get("/api/allocation")
async def get_allocation():
    """État de l'allocateur (régime, exposition, cible vs réel) — réponse instantanée."""
    try:
        return await _cached_swr("allocation", 30.0, _build_allocation)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/portfolio/summary")
async def get_portfolio_summary():
    """Vue synthétique du portefeuille (Alpaca + IBKR) — réponse instantanée."""
    try:
        return await _cached_swr("portfolio_summary", 5.0, _build_portfolio_summary)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/portfolio/metrics")
async def get_portfolio_metrics():
    """Métriques de risque — réponse instantanée (lecture fichier hors boucle)."""
    try:
        return await _cached_swr("portfolio_metrics", 30.0, _build_portfolio_metrics)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/trade-log")
async def get_trade_log_route():
    from trading_engine import get_trade_log
    try:
        trades = await asyncio.to_thread(get_trade_log)
        return {"trades": trades}
    except Exception as e:
        return JSONResponse({"error": str(e), "trades": []}, status_code=500)


@router.get("/api/trading/account")
async def get_trading_account():
    """Compte Alpaca — réponse instantanée (REST hors boucle, cache 5 s)."""
    try:
        return await _cached_swr("trading_account", 5.0, _fetch_trading_account)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/trading/orders")
async def get_trading_orders():
    """Ordres Alpaca — réponse instantanée (REST hors boucle, cache 5 s).
    C'est cette route, appelée en boucle par la page Ordres, qui gelait le
    dashboard quand elle bloquait la boucle. Désormais non bloquante."""
    try:
        return await _cached_swr("trading_orders", 5.0, _fetch_trading_orders)
    except Exception as e:
        return JSONResponse({"error": str(e), "orders": []}, status_code=500)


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

        def _do_order() -> dict:
            # Prix : cache stream d'abord, sinon yfinance (bloquant) — hors boucle
            snap = alpaca_stream.get_price(ticker)
            price = snap.price if snap else float(yf.Ticker(ticker).fast_info.last_price)
            sl = round(price * 0.95, 2)   # -5%
            tp = round(price * 1.10, 2)   # +10%
            return place_order(ticker, side, price * qty, sl, tp, price=price)

        order = await asyncio.to_thread(_do_order)
        return {"order_id": order.get("id"), "status": order.get("status"),
                "qty": qty, "ticker": ticker}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
