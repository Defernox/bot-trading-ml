"""
services.py — État partagé et producteurs du dashboard.

Tout ce qui est utilisé par plusieurs routers vit ici :
  - caches TTL + stale-while-revalidate (_cached_swr : la boucle uvicorn ne
    bloque JAMAIS — voir l'historique dans CONTEXT.md) ;
  - producteurs SYNCHRONES (_build_*) exécutés hors boucle d'événements ;
  - config utilisateur (user_config.json) ;
  - chemins des fichiers de données.
"""

import asyncio
import json
import os
import sys
import threading as _threading
import time as _time
from datetime import datetime, timezone
from pathlib import Path

# Racine du projet sur le path (idempotent)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import yfinance as yf

import alpaca_stream
from config import STOCKS, THRESHOLDS, WATCHLISTS

USER_CONFIG_FILE = os.path.join(ROOT, "user_config.json")
OLLAMA_URL       = "http://localhost:11434/api/chat"
OLLAMA_MODEL     = "llama3.2"

CHECK_INTERVAL_FAST_MINUTES = 1
CHECK_INTERVAL_SLOW_MINUTES = 60

ML_SIGNAL_LOG = Path(ROOT) / "data" / "ml_signals.json"
SNAPSHOT_FILE = Path(ROOT) / "data" / "portfolio_snapshots.json"
LOGS_DIR      = Path(ROOT) / "logs"


# ── Cache TTL simple ─────────────────────────────────────────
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


def invalidate(key: str) -> None:
    _TTL_CACHE.pop(key, None)


# ── Stale-while-revalidate : la boucle uvicorn ne bloque JAMAIS ──────────────
_REFRESHING: set = set()
_REFRESHING_LOCK = _threading.Lock()


async def _cached_swr(key: str, ttl: float, producer):
    """`producer` est une fonction SYNCHRONE (exécutée hors boucle d'événements).
    Cache frais → réponse immédiate ; périmé → ancienne valeur renvoyée tout de
    suite + refresh dans un thread (single-flight) ; 1er appel → to_thread."""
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


# ── Config persistante (user_config.json) ────────────────────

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


# ── Producteurs SYNCHRONES (exécutés via _cached_swr) ─────────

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


def _build_price(ticker: str, period: str, interval: str) -> dict:
    """Chandelles OHLCV pour les graphes (yfinance)."""
    tk   = yf.Ticker(ticker)               # un seul objet réutilisé (history + fast_info)
    hist = tk.history(period=period, interval=interval)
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

    info    = tk.fast_info
    current = round(float(info.last_price), 2) if hasattr(info, "last_price") else candles[-1]["c"]
    prev    = candles[-2]["c"] if len(candles) >= 2 else current
    change  = round(current - prev, 2)
    pct     = round((change / prev) * 100, 2) if prev else 0
    return {"ticker": ticker, "candles": candles, "current": current,
            "change": change, "pct": pct}


def _build_ticker_bar() -> dict:
    """Stream Alpaca d'abord, fallbacks yfinance en PARALLÈLE."""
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


def _build_portfolio_summary() -> dict:
    """Agrégat Alpaca + IBKR (les appels REST bloquaient la boucle uvicorn)."""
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

    # P&L du jour IBKR : vs l'equity IBKR du dernier snapshot d'un jour
    # PRÉCÉDENT (Alpaca fournit last_equity nativement, IBKR non). None si
    # pas d'historique comparable (Gateway éteint hier → pas de faux P&L).
    ibkr_pnl, ibkr_prev = None, 0.0
    if ibkr.get("connected") and ibkr_equity > 0:
        try:
            snaps = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
            today = datetime.now(timezone.utc).date().isoformat()
            for s in reversed(snaps):
                if str(s.get("timestamp", ""))[:10] < today:
                    ibkr_prev = float(s.get("equity_ibkr") or 0)
                    break
            if ibkr_prev > 0:
                ibkr_pnl = round(ibkr_equity - ibkr_prev, 2)
        except Exception:
            pass

    total_value = round(alpaca_equity + ibkr_equity, 2)
    total_cash  = round(alpaca_cash + ibkr_cash, 2)
    total_pos   = len(alpaca_positions) + int(ibkr.get("n_positions", 0))
    # P&L du jour combiné : chaque broker vs SA base de la veille, et le %
    # sur la somme des bases COMPARABLES (fini le % Alpaca affiché sous une
    # valeur totale incluant l'IBKR)
    day_pnl  = round(alpaca_pnl + (ibkr_pnl or 0.0), 2)
    pnl_base = (alpaca_equity - alpaca_pnl) + (ibkr_prev if ibkr_pnl is not None else 0.0)
    pnl_pct  = round((day_pnl / pnl_base * 100) if pnl_base else 0, 2)

    if not alpaca_ok and not ibkr.get("connected"):
        return {"portfolio_value": None, "cash": None, "open_positions": 0,
                "total_pnl": None, "pnl_pct": None, "positions": [],
                "brokers": {"alpaca": {"connected": False}, "ibkr": {"connected": False}}}

    return {
        "portfolio_value": total_value,
        "cash":            total_cash,
        "open_positions":  total_pos,
        "total_pnl":       day_pnl,
        "pnl_pct":         pnl_pct,
        "pnl_alpaca":      alpaca_pnl,
        "pnl_ibkr":        ibkr_pnl,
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


def _build_all_movers() -> dict:
    """Variations de TOUTE la watchlist (up/down servis du même résultat)."""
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


def _build_process_status() -> dict:
    """UNE seule itération psutil (5 itérations ≈ 5 s avant)."""
    script_map = {
        "Agent surveillance": "main.py",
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


def _classify_market(ticker: str) -> str:
    """forex (=X) → IBKR, EU (.PA/.AS…) → IBKR, sinon US → Alpaca."""
    if "=X" in ticker:
        return "forex"
    if "." in ticker:
        return "eu"
    return "us"
