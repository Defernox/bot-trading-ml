"""Routes système : monitoring process, logs, config utilisateur, clés API, watchlist."""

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


@router.get("/api/logs")
async def get_logs(file: str = "market_agent.log", lines: int = 100):
    """Retourne les N dernières lignes d'un fichier log."""
    safe = {
        "market_agent.log": "market_agent.log",
        "ml_bot.log":       "ml_bot.log",
        "discord_bot.log":  "discord_bot.log",
        "main.log":         "main.log",
        "start.log":        "start.log",
        "dashboard.log":    "dashboard.log",
    }
    fname    = safe.get(file, "main.log")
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


@router.get("/api/logs/tail")
async def get_log_tail(file: str = "ml_bot", lines: int = 60):
    safe = {"ml_bot": "ml_bot.log", "main": "main.log", "discord": "discord.log",
            "start": "start.log", "dashboard": "dashboard.log"}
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


@router.delete("/api/watchlist/{sector}/{ticker}")
async def remove_ticker(sector: str, ticker: str):
    cfg = load_config()
    tickers = cfg["watchlists"].get(sector, [])
    if ticker in tickers:
        tickers.remove(ticker)
    save_config(cfg)
    return {"ok": True}
