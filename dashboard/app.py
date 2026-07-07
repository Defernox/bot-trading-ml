"""
Dashboard web — Agent de surveillance des marchés boursiers
Lancement : python dashboard/app.py
Accès     : http://localhost:8000

Architecture (découpage du 12/06/2026) :
  app.py            ← création de l'app, middleware, statiques, page, agrégat
  services.py       ← caches TTL + SWR, producteurs _build_*, config user
  routers/market.py ← prix, cotations, ticker-bar, movers, news, macro, fiche
  routers/alerts.py ← alertes SQLite, whales 13F
  routers/trading.py← portefeuille, ordres, statut trading
  routers/ml.py     ← signaux ML, chat IA (Ollama)
  routers/system.py ← monitoring, logs, config, clés API, watchlist
"""

import asyncio
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader
import uvicorn

# Racine du projet sur le path (avant les imports projet)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from log_setup import setup_logging
setup_logging("dashboard")   # logs/dashboard.log rotatif (capte aussi uvicorn)

import alert_db
from services import (_build_portfolio_summary, _build_ticker_bar, _cached_swr)
from routers import alerts as alerts_router
from routers import market as market_router
from routers import ml as ml_router
from routers import system as system_router
from routers import trading as trading_router

@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Pool de threads large pour TOUTE l'I/O bloquante déportée (asyncio.to_thread
    # / _cached_swr) : Alpaca REST, yfinance, psutil, lecture logs, SQLite, IBKR…
    # Le pool par défaut (~8 workers) saturait au démarrage à froid quand toutes
    # les routes se peuplaient en même temps → certaines requêtes (ex. /api/trade-log)
    # timeoutaient. 32 workers = marge confortable. (Audit du 16/06.)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=32,
                                                 thread_name_prefix="dash-io"))
    yield


app = FastAPI(title="Market Dashboard", lifespan=_lifespan)

# Compression des réponses JSON (~70-80 % de réduction sur les payloads)
app.add_middleware(GZipMiddleware, minimum_size=500)

app.include_router(market_router.router)
app.include_router(alerts_router.router)
app.include_router(trading_router.router)
app.include_router(ml_router.router)
app.include_router(system_router.router)

# Contournement bug Jinja2 + Python 3.14 (LRU cache incompatible)
_jinja_env = Environment(
    loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), "templates")),
    auto_reload=True,
    cache_size=0,   # désactive le cache LRU problématique
)
templates = Jinja2Templates(env=_jinja_env)

# Fichiers statiques (CSS/JS extraits du template — cache navigateur + ETag).
# Le paramètre ?v=<mtime> casse le cache à chaque modification de fichier.
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

# Rapports de backtest (tearsheets HTML momentum / ML) — accès direct, ex. :
#   http://localhost:8000/reports/tearsheet_ml_strategy.html
_REPORTS_DIR = os.path.join(ROOT, "data", "reports")
os.makedirs(_REPORTS_DIR, exist_ok=True)
app.mount("/reports", StaticFiles(directory=_REPORTS_DIR), name="reports")


def _asset_version() -> int:
    try:
        return int(max(os.path.getmtime(os.path.join(_STATIC_DIR, f))
                       for f in os.listdir(_STATIC_DIR)))
    except Exception:
        return 0


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html",
                                      {"asset_v": _asset_version()})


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
        out["movers_up"] = await market_router.get_top_movers("up")
    if metrics:
        out["metrics"] = await trading_router.get_portfolio_metrics()
    return out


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
