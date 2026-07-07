"""
ibkr_account.py — Lecture seule du compte Interactive Brokers (IB Gateway/TWS)
==============================================================================
Permet au dashboard d'afficher le capital IBKR en plus d'Alpaca.

LECTURE SEULE : ce module ne passe aucun ordre. Il lit uniquement la valeur
du compte (NetLiquidation, cash) et les positions via IB Gateway.

Robustesse :
  - clientId dédié (9 par défaut) pour ne PAS entrer en conflit avec le bot
    de trading (clientId 1) — IBKR exige un id unique par connexion.
  - Cache TTL (60 s) : évite de se reconnecter à chaque requête dashboard.
  - Verrou : une seule connexion IBKR à la fois (ib_insync n'est pas réentrant).
  - Ne lève JAMAIS : retourne {"connected": False, ...} en cas de souci.
  - Workaround Python 3.14 : crée une boucle asyncio avant d'importer ib_insync
    (eventkit appelle get_event_loop() à l'import, cassé sur 3.14).

Usage (dashboard) :
    import ibkr_account
    acct = await asyncio.to_thread(ibkr_account.get_account)
    # {"connected": True, "net_liquidation": 1000000.0, "cash": ..., "positions": [...]}
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

from dotenv import load_dotenv

load_dotenv()

IBKR_HOST = os.getenv("IBKR_HOST", "127.0.0.1")
IBKR_PORT = int(os.getenv("IBKR_PORT", "4002"))
# clientId distinct du bot (1) pour éviter le conflit de connexion IBKR
DASH_CLIENT_ID = int(os.getenv("IBKR_DASHBOARD_CLIENT_ID", "9"))

_CACHE_TTL      = 30.0     # cache d'un résultat OK (s) — rafraîchi pour un P&L IBKR plus live
_FAIL_COOLDOWN  = 120.0    # après un échec, ne pas réessayer avant ce délai (s)
_CONNECT_TIMEOUT = 4       # timeout connexion IB Gateway (s) — court pour la fluidité
_lock = threading.Lock()
_cache: dict = {"data": None, "ts": 0.0}


def _ensure_event_loop() -> None:
    """Garantit une boucle asyncio dans le thread courant (fix Python 3.14)."""
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


# Reverse exchange IBKR → suffixe ticker (pour un affichage cohérent dashboard)
_REVERSE_EXCHANGE = {
    "SBF": ".PA", "AEB": ".AS", "LSE": ".L", "IBIS": ".DE",
    "XETRA": ".DE", "BVME": ".MI", "EBS": ".ZU", "TSE": ".TO",
}


def _contract_to_ticker(contract) -> str:
    """Reconstruit le ticker de trading depuis un contrat IBKR (MC→MC.PA, EUR/USD→EURUSD=X)."""
    sec = getattr(contract, "secType", "")
    sym = getattr(contract, "symbol", "")
    if sec == "CASH":
        return f"{sym}{getattr(contract, 'currency', '')}=X"
    if sec == "STK":
        exch = getattr(contract, "primaryExchange", "") or getattr(contract, "exchange", "")
        return sym + _REVERSE_EXCHANGE.get(exch, "")
    return sym


def _query_ibkr() -> dict:
    """Connexion → lecture compte+positions → déconnexion. Peut lever."""
    _ensure_event_loop()
    from ib_insync import IB

    ib = IB()
    ib.connect(IBKR_HOST, IBKR_PORT, clientId=DASH_CLIENT_ID, timeout=_CONNECT_TIMEOUT)
    try:
        tags = {item.tag: item.value for item in ib.accountSummary()}

        def _f(key: str) -> float:
            try:
                return float(tags.get(key, 0) or 0)
            except (TypeError, ValueError):
                return 0.0

        positions = []
        for p in ib.positions():
            qty   = float(p.position or 0)
            cost  = float(p.avgCost or 0)
            positions.append({
                "symbol":          _contract_to_ticker(p.contract),   # MC → MC.PA, EUR/USD → EURUSD=X
                "qty":             qty,
                "avg_entry_price": cost,
                "market_value":    qty * cost,
            })

        return {
            "connected":       True,
            "net_liquidation": _f("NetLiquidation"),
            "cash":            _f("TotalCashValue"),
            "available":       _f("AvailableFunds"),
            "currency":        tags.get("Currency", "BASE"),
            "positions":       positions,
            "n_positions":     len(positions),
        }
    finally:
        try:
            ib.disconnect()
        except Exception:
            pass


_refresher_started = False
_refresher_lock = threading.Lock()
_query_lock = threading.Lock()   # garantit UNE seule connexion IBKR à la fois (clientId unique)
_last_connected = None           # None = état initial inconnu (pas d'alerte au 1er passage)


def _notify_connection_change(connected: bool, data: dict) -> None:
    """Alerte Discord + dashboard sur changement d'état de la connexion IB Gateway."""
    try:
        from discord_alert import send_custom_alert
        if connected:
            send_custom_alert(
                alert_type="IBKR",
                title="🟢 IB Gateway connecté",
                message=f"Connexion à IB Gateway rétablie. "
                        f"Capital : ${data.get('net_liquidation', 0):,.0f}. "
                        f"Trading forex/EU réactivé.",
                color="green",
            )
        else:
            send_custom_alert(
                alert_type="IBKR",
                title="🔴 IB Gateway déconnecté",
                message="Connexion à IB Gateway perdue. Les ordres forex/EU sont "
                        "suspendus jusqu'au rétablissement (relance IB Gateway).",
                color="red",
            )
    except Exception as e:
        print(f"[ibkr_account] notify: {e}")


def _refresh_once() -> dict:
    """Interroge IBKR (sérialisé), met à jour le cache et alerte si l'état change."""
    global _last_connected
    with _query_lock:
        try:
            data = _query_ibkr()
        except Exception as e:
            data = {
                "connected": False, "error": str(e),
                "net_liquidation": 0.0, "cash": 0.0, "available": 0.0,
                "currency": "", "positions": [], "n_positions": 0,
            }
        with _lock:
            _cache["data"] = data
            _cache["ts"] = time.monotonic()

    # Détection de transition (connecté ↔ déconnecté) → alerte unique
    now_connected = bool(data.get("connected"))
    if _last_connected is not None and now_connected != _last_connected:
        _notify_connection_change(now_connected, data)
    _last_connected = now_connected
    return data


def _cache_age_status() -> tuple[float, bool]:
    with _lock:
        if _cache["data"] is None:
            return 1e9, False
        return time.monotonic() - _cache["ts"], bool(_cache["data"].get("connected"))


def _refresher_loop() -> None:
    """Thread de fond : garde le cache chaud. Rafraîchit seulement quand c'est dû,
    sans jamais bloquer les requêtes du dashboard."""
    while True:
        age, connected = _cache_age_status()
        ttl = _CACHE_TTL if connected else _FAIL_COOLDOWN
        if age >= ttl:
            _refresh_once()
        time.sleep(5)


def _ensure_refresher() -> None:
    global _refresher_started
    with _refresher_lock:
        if not _refresher_started:
            threading.Thread(target=_refresher_loop, daemon=True,
                             name="ibkr-refresher").start()
            _refresher_started = True


_DISCONNECTED = {
    "connected": False, "net_liquidation": 0.0, "cash": 0.0, "available": 0.0,
    "currency": "", "positions": [], "n_positions": 0, "warming_up": True,
}


def get_account(force: bool = False) -> dict:
    """
    Retourne l'état du compte IBKR. TOUJOURS NON BLOQUANT (sauf force=True) :
    lit le cache tenu à jour par le thread de fond. Si le cache est encore vide
    (tout premier appel, ou IBKR injoignable), renvoie immédiatement un état
    "déconnecté/en chauffe" SANS tenter de se connecter — c'est le thread de fond,
    rate-limité (cooldown 120 s), qui établit/réessaie la connexion.

    ⚠️ Ne JAMAIS reconnecter dans le chemin requête : sinon, quand IBKR est down,
    chaque appel dashboard déclenchait un connect synchrone (timeout 4 s) qui
    contournait le cooldown → tempête de connexions (clientId 9 already in use) →
    dashboard lent + crash. (Incident du 16/06.)
    {"connected": bool, "net_liquidation": float, "cash": float, ...}
    """
    _ensure_refresher()
    if force:
        return _refresh_once()
    with _lock:
        cached = _cache["data"]
    return cached if cached is not None else dict(_DISCONNECTED)


def is_available() -> bool:
    """True si ib_insync est importable (sans tenter de se connecter)."""
    try:
        _ensure_event_loop()
        import ib_insync  # noqa: F401
        return True
    except Exception:
        return False


if __name__ == "__main__":
    import json
    print(json.dumps(get_account(force=True), indent=2, ensure_ascii=False))
