"""Routes système : monitoring process, logs, config utilisateur, clés API, watchlist.

⚠️ Les handlers ne font AUCUNE I/O bloquante directement dans la boucle :
psutil, lecture de logs (ml_bot.log fait plusieurs Mo) et yfinance passent par
`_cached_swr` ou `asyncio.to_thread`. Lire 4 Mo de log dans la boucle à chaque
refresh de la page Monitoring la gelait. (Audit du 16/06.)
"""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

import yfinance as yf
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from services import (LOGS_DIR, ROOT, _build_process_status, _cached_swr,
                      load_config, save_config)

router = APIRouter(tags=["system"])

_LOG_FILES = {
    "market_agent.log": "market_agent.log", "ml_bot.log": "ml_bot.log",
    "discord_bot.log": "discord_bot.log", "discord.log": "discord.log",
    "main.log": "main.log", "start.log": "start.log", "dashboard.log": "dashboard.log",
    # alias courts (compat ancienne API /api/logs/tail)
    "ml_bot": "ml_bot.log", "main": "main.log", "discord": "discord.log",
    "start": "start.log", "dashboard": "dashboard.log",
}


def _tail_file(fname: str, lines: int) -> dict:
    """Lit SEULEMENT la fin du fichier (seek depuis la fin) — ne charge jamais
    plusieurs Mo en mémoire. Producteur synchrone (exécuté hors boucle)."""
    safe = _LOG_FILES.get(fname, "main.log")
    log_path = LOGS_DIR / safe
    if not log_path.exists():
        log_path = Path(ROOT) / safe
    if not log_path.exists():
        return {"lines": [], "file": safe}
    try:
        # ~400 octets/ligne en moyenne → on lit large puis on coupe
        block = max(8192, lines * 600)
        size = log_path.stat().st_size
        with open(log_path, "rb") as f:
            if size > block:
                f.seek(-block, os.SEEK_END)
                f.readline()   # jeter la 1re ligne partielle
            data = f.read()
        text = data.decode("utf-8", errors="replace")
        tail = text.strip().split("\n")[-lines:]
        return {"lines": tail, "file": safe}
    except Exception as e:
        return {"lines": [f"[erreur lecture log: {e}]"], "file": safe}


@router.get("/api/monitoring")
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


@router.get("/api/monitoring/processes")
async def get_monitoring_processes():
    """Statut des processus du système (réponse instantanée, refresh en fond)."""
    return await _cached_swr("process_status", 10.0, _build_process_status)


@router.get("/api/processes/status")
async def get_processes_status():
    """Statut process (psutil hors boucle, cache 10 s partagé avec /monitoring/processes)."""
    procs = await _cached_swr("process_status", 10.0, _build_process_status)
    # _build_process_status renvoie {"processes":[{name,running,pid}]} → adapter au
    # format historique {agent:bool, discord:bool, ml_bot:bool, dashboard:bool}
    name_map = {"Agent surveillance": "agent",
                "Bot ML": "ml_bot", "Dashboard web": "dashboard"}
    out = {v: False for v in name_map.values()}
    for p in (procs.get("processes", []) if isinstance(procs, dict) else []):
        key = name_map.get(p.get("name"))
        if key:
            out[key] = bool(p.get("running"))
    return out


@router.get("/api/logs")
async def get_logs(file: str = "market_agent.log", lines: int = 100):
    """N dernières lignes d'un log — lecture de la FIN du fichier, hors boucle."""
    try:
        return await asyncio.to_thread(_tail_file, file, lines)
    except Exception as e:
        return JSONResponse({"error": str(e), "lines": []}, status_code=500)


@router.get("/api/logs/tail")
async def get_log_tail(file: str = "ml_bot", lines: int = 60):
    try:
        return await asyncio.to_thread(_tail_file, file, lines)
    except Exception as e:
        return JSONResponse({"error": str(e), "lines": []}, status_code=500)


# ── Config utilisateur ───────────────────────────────────────

@router.get("/api/config")
async def get_config():
    return load_config()


@router.post("/api/config")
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


@router.get("/api/keys/status")
async def get_keys_status():
    """Statut des intégrations — ne renvoie JAMAIS les valeurs des clés."""
    try:
        import api_keys
        return {"integrations": api_keys.status(), "summary": api_keys.summary()}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Watchlist ────────────────────────────────────────────────

@router.get("/api/watchlist")
async def get_watchlist():
    return load_config()["watchlists"]


@router.post("/api/watchlist/add")
async def add_ticker(request: Request):
    body   = await request.json()
    ticker = body.get("ticker", "").upper().strip()
    sector = body.get("sector", "custom")
    if not ticker:
        return JSONResponse({"error": "Ticker manquant"}, status_code=400)

    # Vérifier que le ticker existe (yfinance bloquant → hors boucle)
    def _check_ticker() -> bool:
        try:
            return float(yf.Ticker(ticker).fast_info.last_price) > 0
        except Exception:
            return False
    if not await asyncio.to_thread(_check_ticker):
        return JSONResponse({"error": f"Ticker {ticker} introuvable"}, status_code=404)

    cfg = load_config()
    cfg["watchlists"].setdefault(sector, [])
    if ticker not in cfg["watchlists"][sector]:
        cfg["watchlists"][sector].append(ticker)
    save_config(cfg)
    return {"ok": True}


@router.delete("/api/watchlist/{sector}/{ticker}")
async def remove_ticker(sector: str, ticker: str):
    cfg = load_config()
    tickers = cfg["watchlists"].get(sector, [])
    if ticker in tickers:
        tickers.remove(ticker)
    save_config(cfg)
    return {"ok": True}
