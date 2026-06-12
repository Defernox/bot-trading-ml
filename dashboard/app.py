"""
Dashboard web — Agent de surveillance des marchés boursiers
Lancement : python dashboard/app.py
Accès     : http://localhost:8000
"""

import os, sys, json, asyncio, requests, time as _time
from pathlib import Path
from datetime import datetime, timedelta
from fastapi import FastAPI, Request, Query
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader
import numpy as np
import yfinance as yf
import uvicorn

# Chemin vers le dossier racine du projet
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from log_setup import setup_logging
setup_logging("dashboard")   # logs/dashboard.log rotatif (capte aussi uvicorn)

import alert_db           # SQLite — alertes
import alpaca_stream      # Cache prix temps réel
from config import WATCHLISTS, STOCKS, THRESHOLDS

# Intervalles (inchangés depuis passage en boucle continue)
CHECK_INTERVAL_FAST_MINUTES = 1
CHECK_INTERVAL_SLOW_MINUTES = 60

USER_CONFIG_FILE = os.path.join(ROOT, "user_config.json")
OLLAMA_URL       = "http://localhost:11434/api/chat"
OLLAMA_MODEL     = "llama3.2"

app = FastAPI(title="Market Dashboard")

# Compression des réponses JSON (~70-80 % de réduction sur les payloads)
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=500)

# ── Cache TTL simple (évite les recalculs coûteux sur chaque requête) ────────
_TTL_CACHE: dict[str, tuple] = {}   # key → (result, timestamp)

def _get_cached(key: str, ttl: float = 30.0):
    """Retourne (hit, value) — hit=True si le cache est encore valide."""
    if key in _TTL_CACHE:
        value, ts = _TTL_CACHE[key]
        if _time.monotonic() - ts < ttl:
            return True, value
    return False, None

def _set_cached(key: str, value) -> None:
    _TTL_CACHE[key] = (value, _time.monotonic())


# ── Stale-while-revalidate : la boucle uvicorn ne bloque JAMAIS ──────────────
# Problème historique : les routes appelaient yfinance/Alpaca REST (requests
# synchrones, parfois 35 tickers × ~0,5 s) DANS le handler async → la boucle
# entière gelait et tout le dashboard devenait lent. Désormais :
#   - cache frais  → réponse immédiate ;
#   - cache périmé → on renvoie l'ANCIENNE valeur tout de suite et on
#     rafraîchit dans un thread (single-flight : 1 seul refresh par clé) ;
#   - premier appel → production dans un thread (boucle libre pendant ce temps).
import threading as _threading
_REFRESHING: set = set()
_REFRESHING_LOCK = _threading.Lock()


async def _cached_swr(key: str, ttl: float, producer):
    """`producer` est une fonction SYNCHRONE (exécutée hors boucle d'événements)."""
    hit, val = _get_cached(key, ttl)
    if hit:
        return val

    with _REFRESHING_LOCK:
        already_refreshing = key in _REFRESHING
        if not already_refreshing:
            _REFRESHING.add(key)

    def _refresh():
        try:
            _set_cached(key, producer())
        except Exception as e:
            print(f"[swr] refresh {key}: {e}")
        finally:
            with _REFRESHING_LOCK:
                _REFRESHING.discard(key)

    stale = _TTL_CACHE.get(key)
    if stale is not None:
        # Valeur périmée disponible → réponse instantanée + refresh en fond
        if not already_refreshing:
            _threading.Thread(target=_refresh, daemon=True,
                              name=f"swr-{key[:24]}").start()
        return stale[0]

    # Premier appel (aucune valeur) : produire hors boucle en attendant
    if already_refreshing:
        for _ in range(200):              # un autre appel produit déjà → attendre
            await asyncio.sleep(0.05)
            hit2, val2 = _get_cached(key, ttl)
            if hit2:
                return val2
        return {"error": "chargement en cours"}
    try:
        val = await asyncio.to_thread(producer)
        _set_cached(key, val)
        return val
    finally:
        with _REFRESHING_LOCK:
            _REFRESHING.discard(key)

# Contournement bug Jinja2 + Python 3.14 (LRU cache incompatible)
_jinja_env = Environment(
    loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), "templates")),
    auto_reload=True,
    cache_size=0,   # désactive le cache LRU problématique
)
templates = Jinja2Templates(env=_jinja_env)


# ── Config persistante ───────────────────────────────────────

def load_config() -> dict:
    if os.path.exists(USER_CONFIG_FILE):
        with open(USER_CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "watchlists":     {k: list(v) for k, v in WATCHLISTS.items()},
        "thresholds":     dict(THRESHOLDS),
        "fast_interval":  CHECK_INTERVAL_FAST_MINUTES,
        "slow_interval":  CHECK_INTERVAL_SLOW_MINUTES,
    }


def save_config(cfg: dict):
    from safe_json import dump_atomic
    dump_atomic(USER_CONFIG_FILE, cfg, indent=2)


# ── Routes principales ───────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


# ── API : Prix et charts ─────────────────────────────────────

def _build_price(ticker: str, period: str, interval: str) -> dict:
    """Producteur SYNCHRONE (yfinance) — exécuté hors boucle d'événements."""
    hist = yf.Ticker(ticker).history(period=period, interval=interval)
    if hist.empty:
        return {"error": "Données indisponibles"}

    candles = []
    for ts, row in hist.iterrows():
        candles.append({
            "t":  int(ts.timestamp() * 1000),
            "o":  round(float(row["Open"]),  2),
            "h":  round(float(row["High"]),  2),
            "l":  round(float(row["Low"]),   2),
            "c":  round(float(row["Close"]), 2),
            "v":  int(row["Volume"]),
        })

    info    = yf.Ticker(ticker).fast_info
    current = round(float(info.last_price), 2) if hasattr(info, "last_price") else candles[-1]["c"]
    prev    = candles[-2]["c"] if len(candles) >= 2 else current
    change  = round(current - prev, 2)
    pct     = round((change / prev) * 100, 2) if prev else 0
    return {"ticker": ticker, "candles": candles, "current": current,
            "change": change, "pct": pct}


@app.get("/api/price/{ticker}")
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


@app.get("/api/quote/{ticker}")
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


# ── API : Actualités ─────────────────────────────────────────

# (le scoring de sentiment vit désormais dans market_data.sentiment_score)

@app.get("/api/news")
async def get_news(ticker: str = "", q: str = "", limit: int = 30):
    """
    Actualités — NewsAPI multi-sources (fallback yfinance, voir market_data).
      - sans paramètre  : top actualités business (marché général)
      - ?ticker=AAPL    : actualités du titre
      - ?q=recherche    : recherche libre (NewsAPI everything)
    """
    try:
        import market_data
        if ticker:
            result = await asyncio.to_thread(market_data.get_ticker_news, ticker, limit)
        else:
            result = await asyncio.to_thread(market_data.get_market_news, q, limit)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/macro")
async def get_macro():
    """Bandeau macro FRED : taux 10Y/2Y, spread, taux Fed, chômage, CPI YoY."""
    try:
        import market_data
        return await asyncio.to_thread(market_data.get_macro_snapshot)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/fundamentals/{ticker}")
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


# ── API : Configuration ──────────────────────────────────────

@app.get("/api/config")
async def get_config():
    return load_config()


@app.post("/api/config")
async def update_config(request: Request):
    body = await request.json()
    cfg  = load_config()
    if "thresholds" in body:
        cfg["thresholds"].update(body["thresholds"])
    if "fast_interval" in body:
        cfg["fast_interval"] = body["fast_interval"]
    if "slow_interval" in body:
        cfg["slow_interval"] = body["slow_interval"]
    save_config(cfg)
    return {"ok": True}


# ── API : Statut des clés API / intégrations ─────────────────

@app.get("/api/keys/status")
async def get_keys_status():
    """
    Statut des intégrations externes — ne renvoie JAMAIS les valeurs des clés,
    uniquement un booléen 'configured' + métadonnées publiques.
    Permet à l'utilisateur de voir d'un coup d'œil ce qui est branché.
    """
    try:
        import api_keys
        return {"integrations": api_keys.status(), "summary": api_keys.summary()}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── API : Watchlist ──────────────────────────────────────────

@app.get("/api/watchlist")
async def get_watchlist():
    return load_config()["watchlists"]


@app.post("/api/watchlist/add")
async def add_ticker(request: Request):
    body   = await request.json()
    ticker = body.get("ticker", "").upper().strip()
    sector = body.get("sector", "custom")
    if not ticker:
        return JSONResponse({"error": "Ticker manquant"}, status_code=400)

    # Vérifier que le ticker existe
    try:
        info = yf.Ticker(ticker).fast_info
        _ = info.last_price
    except Exception:
        return JSONResponse({"error": f"Ticker {ticker} introuvable"}, status_code=404)

    cfg = load_config()
    cfg["watchlists"].setdefault(sector, [])
    if ticker not in cfg["watchlists"][sector]:
        cfg["watchlists"][sector].append(ticker)
    save_config(cfg)
    return {"ok": True}


@app.delete("/api/watchlist/{sector}/{ticker}")
async def remove_ticker(sector: str, ticker: str):
    cfg = load_config()
    tickers = cfg["watchlists"].get(sector, [])
    if ticker in tickers:
        tickers.remove(ticker)
    save_config(cfg)
    return {"ok": True}


# ── API : Chat IA (streaming) ────────────────────────────────

@app.post("/api/chat")
async def chat(request: Request):
    body    = await request.json()
    message = body.get("message", "")
    ticker  = body.get("ticker", "")

    context = ""
    if ticker:
        try:
            hist    = yf.Ticker(ticker).history(period="1mo", interval="1d")
            current = round(float(hist["Close"].iloc[-1]), 2)
            change  = round(float(hist["Close"].iloc[-1] - hist["Close"].iloc[-2]), 2)
            pct     = round((change / hist["Close"].iloc[-2]) * 100, 2)
            context = (
                f"\nContexte {ticker} : Prix actuel ${current}, "
                f"variation journalière {pct:+.2f}% ({change:+.2f}$), "
                f"données sur 1 mois disponibles."
            )
        except Exception:
            pass

    def stream_response():
        payload = {
            "model":  OLLAMA_MODEL,
            "stream": True,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Tu es un analyste financier senior. Tu analyses les marchés boursiers, "
                        "les rapports financiers, les indicateurs techniques et macroéconomiques. "
                        "Réponds en français, de façon précise et structurée. "
                        "Rappelle que tes analyses ne sont pas des conseils financiers."
                    ),
                },
                {
                    "role": "user",
                    "content": f"{message}{context}",
                },
            ],
        }
        try:
            with requests.post(OLLAMA_URL, json=payload, stream=True, timeout=120) as resp:
                for line in resp.iter_lines():
                    if line:
                        data = json.loads(line)
                        token = data.get("message", {}).get("content", "")
                        if token:
                            yield token
        except Exception as e:
            yield f"\n[Erreur Ollama : {e}]"

    return StreamingResponse(stream_response(), media_type="text/plain")


# ── API : Monitoring ────────────────────────────────────────

@app.get("/api/monitoring")
async def get_monitoring():
    state_file = os.path.join(ROOT, "sent_alerts.json")
    alerts = []
    if os.path.exists(state_file):
        with open(state_file, encoding="utf-8") as f:
            data = json.load(f)
            alerts = data.get("hashes", [])
    return {
        "alert_count_today": len(alerts),
        "date": datetime.now().strftime("%Y-%m-%d"),
        "timestamp": datetime.now().strftime("%H:%M:%S"),
    }


@app.get("/api/trade-log")
async def get_trade_log_route():
    from trading_engine import get_trade_log
    return {"trades": get_trade_log()}


@app.get("/api/trading/account")
async def get_trading_account():
    from trading_engine import get_account, get_positions, ALPACA_MODE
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


@app.get("/api/trading/orders")
async def get_trading_orders():
    from trading_engine import get_orders
    try:
        return {"orders": get_orders(limit=20)}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/trading/toggle")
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


# ── Constantes chemins ───────────────────────────────────────

ML_SIGNAL_LOG = Path(ROOT) / "data" / "ml_signals.json"
SNAPSHOT_FILE = Path(ROOT) / "data" / "portfolio_snapshots.json"
LOGS_DIR      = Path(ROOT) / "logs"

# ── API : Ticker bar (temps réel) ────────────────────────────

def _yf_snapshot(t: str) -> dict:
    """Prix + variation d'un ticker via yfinance (appel réseau ~0,5 s)."""
    try:
        info = yf.Ticker(t).fast_info
        price = round(float(info.last_price), 2)
        prev  = round(float(info.previous_close), 2)
        pct   = round(((price - prev) / prev) * 100, 2) if prev else 0.0
        return {"ticker": t, "price": price, "change_pct": pct, "source": "yfinance"}
    except Exception:
        return {"ticker": t, "price": None, "change_pct": 0, "source": "error"}


def _build_ticker_bar() -> dict:
    """Producteur SYNCHRONE (exécuté hors boucle) — stream d'abord, fallbacks
    yfinance en PARALLÈLE (avant : 35 appels séquentiels = jusqu'à 20 s)."""
    from concurrent.futures import ThreadPoolExecutor

    tickers_to_fetch = list(STOCKS) + ["^VIX"]
    stream_prices = alpaca_stream.get_all_prices()

    by_ticker: dict[str, dict] = {}
    missing: list[str] = []
    for t in tickers_to_fetch:
        snap = stream_prices.get(t.upper())
        if snap and snap.is_fresh:
            by_ticker[t] = {"ticker": t, "price": round(snap.price, 2),
                            "change_pct": round(snap.pct_change, 2), "source": "stream"}
        else:
            missing.append(t)

    if missing:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for row in pool.map(_yf_snapshot, missing):
                by_ticker[row["ticker"]] = row

    result = [by_ticker[t] for t in tickers_to_fetch if t in by_ticker]
    return {"tickers": result, "stream_active": alpaca_stream.is_active()}


@app.get("/api/ticker-bar")
async def get_ticker_bar():
    """
    Prix temps réel pour la barre de tickers.
    Source 1 : Alpaca WebSocket (< 100 ms si actif).
    Source 2 : yfinance fast_info (fallback parallèle, hors boucle).
    Réponse TOUJOURS instantanée (stale-while-revalidate).
    """
    return await _cached_swr("ticker_bar", 5.0, _build_ticker_bar)


# ── API : Alertes (SQLite) ───────────────────────────────────

@app.get("/api/alerts")
async def get_alerts(type: str = "", limit: int = 200):
    cache_key = f"alerts_{type}_{limit}"
    hit, cached = _get_cached(cache_key, ttl=10.0)
    if hit:
        return cached
    alerts = alert_db.query_alerts(alert_type=type, limit=limit)
    result = {"alerts": alerts}
    _set_cached(cache_key, result)
    return result


@app.get("/api/alerts/stats")
async def get_alert_stats():
    hit, cached = _get_cached("alert_stats", ttl=20.0)
    if hit:
        return cached
    stats = alert_db.get_stats()
    _set_cached("alert_stats", stats)
    return stats


# ── API : Whales (suivi institutionnel 13F) ──────────────────

@app.get("/api/whales")
async def get_whales():
    """État des portefeuilles institutionnels suivis (dépôts 13F SEC)."""
    hit, cached = _get_cached("whales", ttl=300.0)   # 5 min — données trimestrielles
    if hit:
        return cached
    try:
        import whale_tracker
        whales = whale_tracker.get_all_whales()
        result = {"whales": whales, "count": len(whales),
                  "with_data": sum(1 for w in whales if w.get("n_positions"))}
        _set_cached("whales", result)
        return result
    except Exception as e:
        return JSONResponse({"error": str(e), "whales": []}, status_code=500)


@app.post("/api/whales/scan")
async def trigger_whale_scan():
    """Lance un scan 13F à la demande (peut prendre ~30 s)."""
    try:
        import whale_tracker
        res = whale_tracker.run_scan(quiet=False)
        _TTL_CACHE.pop("whales", None)   # invalider le cache
        return {"ok": True, **res}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── API : Portfolio summary ──────────────────────────────────

def _build_portfolio_summary() -> dict:
    """Producteur SYNCHRONE (exécuté hors boucle) — les appels REST Alpaca
    (requests) bloquaient la boucle uvicorn quand ils étaient dans le handler."""
    # ── Alpaca ───────────────────────────────────────────
    from trading_engine import get_account, get_positions, ALPACA_API_KEY
    alpaca_equity = alpaca_cash = alpaca_pnl = 0.0
    alpaca_positions: list = []
    alpaca_ok = False
    if ALPACA_API_KEY:
        try:
            account   = get_account()
            alpaca_positions = get_positions()
            alpaca_equity = float(account.get("equity", 0))
            alpaca_cash   = float(account.get("cash", 0))
            last_eq       = float(account.get("last_equity", alpaca_equity))
            alpaca_pnl    = round(alpaca_equity - last_eq, 2)
            alpaca_ok = True
        except Exception as e:
            print(f"[portfolio] Alpaca: {e}")

    # ── IBKR (lecture seule, cache chaud entretenu par son thread de fond) ──
    ibkr = {"connected": False, "net_liquidation": 0.0, "cash": 0.0,
            "positions": [], "n_positions": 0}
    try:
        import ibkr_account
        ibkr = ibkr_account.get_account()
    except Exception as e:
        print(f"[portfolio] IBKR: {e}")
        ibkr["error"] = str(e)

    ibkr_equity = float(ibkr.get("net_liquidation", 0) or 0)
    ibkr_cash   = float(ibkr.get("cash", 0) or 0)

    # ── Agrégat ──────────────────────────────────────────
    total_value = round(alpaca_equity + ibkr_equity, 2)
    total_cash  = round(alpaca_cash + ibkr_cash, 2)
    total_pos   = len(alpaca_positions) + int(ibkr.get("n_positions", 0))
    # P&L jour : seul Alpaca le fournit simplement (IBKR sans baseline ici)
    pnl_base    = (alpaca_equity - alpaca_pnl) or 1
    pnl_pct     = round((alpaca_pnl / pnl_base * 100) if pnl_base else 0, 2)

    if not alpaca_ok and not ibkr.get("connected"):
        return {"portfolio_value": None, "cash": None, "open_positions": 0,
                "total_pnl": None, "pnl_pct": None, "positions": [],
                "brokers": {"alpaca": {"connected": False}, "ibkr": {"connected": False}}}

    return {
        "portfolio_value": total_value,
        "cash":            total_cash,
        "open_positions":  total_pos,
        "total_pnl":       alpaca_pnl,
        "pnl_pct":         pnl_pct,
        "positions":       alpaca_positions,
        "ibkr_positions":  ibkr.get("positions", []),
        "brokers": {
            "alpaca": {"connected": alpaca_ok, "equity": round(alpaca_equity, 2),
                       "cash": round(alpaca_cash, 2), "positions": len(alpaca_positions)},
            "ibkr":   {"connected": bool(ibkr.get("connected")),
                       "equity": round(ibkr_equity, 2), "cash": round(ibkr_cash, 2),
                       "positions": int(ibkr.get("n_positions", 0)),
                       "currency": ibkr.get("currency", ""),
                       "error": ibkr.get("error", "")},
        },
    }


@app.get("/api/portfolio/summary")
async def get_portfolio_summary():
    """Vue synthétique du portefeuille (Alpaca + IBKR) — réponse instantanée
    (stale-while-revalidate, refresh en arrière-plan toutes les 5 s max)."""
    try:
        return await _cached_swr("portfolio_summary", 5.0, _build_portfolio_summary)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── API : Top movers ─────────────────────────────────────────

def _build_all_movers() -> dict:
    """Producteur SYNCHRONE — variations de TOUTE la watchlist (les deux sens
    sont servis depuis le même résultat : 1 seul refresh au lieu de 2)."""
    from concurrent.futures import ThreadPoolExecutor

    stream_prices = alpaca_stream.get_all_prices()
    movers, missing = [], []
    for ticker in STOCKS:
        snap = stream_prices.get(ticker)
        if snap and snap.is_fresh:
            movers.append({"ticker": ticker, "price": snap.price,
                           "change_pct": snap.pct_change})
        else:
            missing.append(ticker)

    if missing:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for row in pool.map(_yf_snapshot, missing):
                if row.get("price") is not None:
                    movers.append({"ticker": row["ticker"], "price": row["price"],
                                   "change_pct": row["change_pct"]})
    return {"all": movers}


@app.get("/api/dashboard-state")
async def get_dashboard_state(movers: bool = True, metrics: bool = False):
    """
    Endpoint AGRÉGÉ pour le refresh 8 s : remplace 3-5 requêtes par UNE.
    Sert les mêmes caches SWR que les routes unitaires (zéro coût additionnel).
      ?metrics=true ajoute portfolio/metrics (utile 1 tick sur 4 côté client).
    """
    ticker_bar, summary, stats = await asyncio.gather(
        _cached_swr("ticker_bar", 5.0, _build_ticker_bar),
        _cached_swr("portfolio_summary", 5.0, _build_portfolio_summary),
        asyncio.to_thread(alert_db.get_stats),   # SQLite hors boucle
    )
    out = {"ticker_bar": ticker_bar, "summary": summary, "alerts_stats": stats}
    if movers:
        out["movers_up"] = await get_top_movers("up")
    if metrics:
        out["metrics"] = await get_portfolio_metrics()
    return out


@app.get("/api/top-movers")
async def get_top_movers(direction: str = "up", n: int = 8):
    """
    Top N gainers ou losers de la watchlist.
    Réponse instantanée (stale-while-revalidate) ; le tri up/down est local.
    """
    data = await _cached_swr("top_movers_all", 15.0, _build_all_movers)
    movers = sorted(data.get("all", []), key=lambda x: x["change_pct"],
                    reverse=(direction == "up"))
    return {"movers": movers[:n]}


# ── API : Monitoring / processus ────────────────────────────

def _build_process_status() -> dict:
    """Producteur SYNCHRONE — UNE seule itération des process système.
    (avant : 5 itérations complètes de psutil.process_iter, ~1 s chacune
    sous Windows, DANS la boucle uvicorn → gel du dashboard)."""
    script_map = {
        "Agent surveillance": "main.py",
        "Bot Discord":        "discord_bot.py",
        "Dashboard web":      "app.py",
        "Bot ML":             "ml_bot.py",
    }
    processes = []
    try:
        import psutil
        found: dict[str, int] = {}   # script → pid
        for proc in psutil.process_iter(["cmdline", "pid"]):
            try:
                cmd = " ".join(proc.info.get("cmdline") or [])
            except Exception:
                continue
            if "market_agent" not in cmd:
                continue
            for script in script_map.values():
                if script not in found and script in cmd:
                    found[script] = proc.info["pid"]
        for name, script in script_map.items():
            processes.append({
                "name":    name,
                "running": script in found,
                "pid":     found.get(script),
            })
    except ImportError:
        for name, script in script_map.items():
            processes.append({"name": name, "running": script == "app.py", "pid": None})
    return {"processes": processes}


@app.get("/api/monitoring/processes")
async def get_monitoring_processes():
    """Statut des processus du système (réponse instantanée, refresh en fond)."""
    return await _cached_swr("process_status", 10.0, _build_process_status)


# ── API : Logs ──────────────────────────────────────────────

@app.get("/api/logs")
async def get_logs(file: str = "market_agent.log", lines: int = 100):
    """Retourne les N dernières lignes d'un fichier log."""
    safe = {
        "market_agent.log": "market_agent.log",
        "ml_bot.log":       "ml_bot.log",
        "discord_bot.log":  "discord_bot.log",
    }
    fname    = safe.get(file, "market_agent.log")
    log_path = LOGS_DIR / fname
    if not log_path.exists():
        # Chercher aussi dans le répertoire racine
        log_path = Path(ROOT) / fname
    if not log_path.exists():
        return {"lines": [], "file": fname}
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
        tail    = content.strip().split("\n")[-lines:]
        return {"lines": tail, "file": fname}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── API : Trading — manquants ────────────────────────────────

@app.get("/api/trading/status")
async def get_auto_trade_status():
    from trading_engine import is_auto_trade_enabled, ALPACA_MODE, ALPACA_API_KEY
    return {
        "auto_trade_enabled": is_auto_trade_enabled(),
        "mode":               ALPACA_MODE,
        "configured":         bool(ALPACA_API_KEY),
    }


@app.post("/api/trading/auto-trade")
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


@app.post("/api/trading/order")
async def place_order_endpoint(request: Request):
    """Passe un ordre manuel BUY/SELL via Alpaca."""
    body   = await request.json()
    ticker = body.get("ticker", "").upper().strip()
    qty    = int(body.get("qty", 0))
    side   = body.get("side", "buy").lower()

    if not ticker or qty < 1 or side not in ("buy", "sell"):
        return JSONResponse({"error": "Paramètres invalides (ticker, qty, side)"}, status_code=400)

    try:
        from trading_engine import get_account, place_order, ALPACA_API_KEY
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


# ── ML Signaux ────────────────────────────────────────────────

def _classify_market(ticker: str) -> str:
    """Classe un ticker : forex (=X) → IBKR, EU (.PA/.AS…) → IBKR, sinon US → Alpaca."""
    if "=X" in ticker:
        return "forex"
    if "." in ticker:
        return "eu"
    return "us"


@app.get("/api/ml/signals")
async def get_ml_signals(limit: int = 100, dedupe: bool = True):
    if not ML_SIGNAL_LOG.exists():
        return {"signals": [], "groups": {"us": [], "forex": [], "eu": []},
                "counts": {"us": 0, "forex": 0, "eu": 0}, "total": 0, "avg_prob": 0, "notional": 0}
    try:
        data = json.loads(ML_SIGNAL_LOG.read_text(encoding="utf-8"))  # plus récent en tête
        if dedupe:
            seen: dict = {}
            for s in data:
                t = s.get("ticker", "")
                if t and t not in seen:
                    seen[t] = s
            data = list(seen.values())
        data = data[:limit]
        for s in data:
            s["market"] = _classify_market(s.get("ticker", ""))
            s["broker"] = "IBKR" if s["market"] in ("forex", "eu") else "Alpaca"

        groups = {"us": [], "forex": [], "eu": []}
        for s in data:
            groups[s["market"]].append(s)

        probs    = [s.get("prob", 0) for s in data if s.get("prob")]
        avg_prob = round(sum(probs) / len(probs), 4) if probs else 0
        notional = round(sum(s.get("notional", 0) or 0 for s in data), 2)

        return {
            "signals":  data,
            "groups":   groups,
            "counts":   {k: len(v) for k, v in groups.items()},
            "total":    len(data),
            "avg_prob": avg_prob,
            "notional": notional,
        }
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Portfolio metrics ────────────────────────────────────────

@app.get("/api/portfolio/metrics")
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
        first  = snaps[0]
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

        # Allocation des poches (depuis le dernier snapshot)
        # Chaque poche est un dict {market_value, ...} ; on tolère aussi un nombre brut.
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


# ── Statut processus ─────────────────────────────────────────

@app.get("/api/processes/status")
async def get_processes_status():
    statuses = {}
    processes = {
        "agent":   "main.py",
        "discord": "discord_bot.py",
        "ml_bot":  "ml_bot.py",
        "dashboard": "app.py",
    }
    try:
        import psutil
        running_cmds = []
        for proc in psutil.process_iter(['name', 'cmdline']):
            try:
                cmd = " ".join(proc.info.get('cmdline') or [])
                running_cmds.append(cmd)
            except Exception:
                pass
        for name, script in processes.items():
            statuses[name] = any(script in cmd for cmd in running_cmds)
    except ImportError:
        for name in processes:
            statuses[name] = name == "dashboard"
    return statuses


# ── Logs tail ─────────────────────────────────────────────────

@app.get("/api/logs/tail")
async def get_log_tail(file: str = "ml_bot", lines: int = 60):
    safe = {"ml_bot": "ml_bot.log", "main": "main.log", "discord": "discord.log"}
    fname = safe.get(file, "ml_bot.log")
    log_path = LOGS_DIR / fname
    if not log_path.exists():
        return {"lines": [], "file": fname}
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
        tail = content.strip().split("\n")[-lines:]
        return {"lines": tail, "file": fname}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Lancement ────────────────────────────────────────────────

if __name__ == "__main__":
    # Port configurable : --port (CLI), PORT ou DASHBOARD_PORT (env). Défaut 8000.
    port = int(os.getenv("PORT") or os.getenv("DASHBOARD_PORT") or "8000")
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    print("=" * 50)
    print(f"  Market Dashboard — http://localhost:{port}")
    print("=" * 50)
    # 127.0.0.1 par défaut : le dashboard n'a PAS d'authentification — ne
    # l'exposer sur le LAN (DASHBOARD_HOST=0.0.0.0) qu'en connaissance de cause.
    host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    uvicorn.run("app:app", host=host, port=port, reload=False,
                app_dir=os.path.dirname(__file__))
