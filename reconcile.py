"""
reconcile.py — Contrôles de cohérence broker/compta (lot E5).

Le contrôle n°1 d'un desk : vérifier chaque jour que ce que le bot CROIT
et ce que les brokers ONT coïncident. Exécuté par daily_summary à la
clôture ; toute anomalie part en alerte Discord SYSTEME (push immédiat)
et apparaît dans le résumé.

Contrôles :
  1. ordres ouverts orphelins (> 48 h chez Alpaca — un bracket oublié)
  2. cash Alpaca négatif ou sous la réserve minimale
  3. somme des poches ≠ valeur du portefeuille (compta interne incohérente)
  4. même ticker en position chez Alpaca ET IBKR (double exécution)
  5. divergence equity snapshot interne vs broker (> 2 %)
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("reconcile")

ROOT = Path(__file__).parent
SNAPSHOT_FILE = ROOT / "data" / "portfolio_snapshots.json"

STALE_ORDER_HOURS = 48
MIN_CASH_RATIO = 0.0          # alerte si cash < 0 (réserve gérée par ml_bot)
POCKET_TOLERANCE = 0.05       # 5 % d'écart toléré somme poches vs total
EQUITY_TOLERANCE = 0.02       # 2 % snapshot vs broker


# ── Contrôles purs (testables sans broker) ────────────────────

def check_stale_orders(orders: list[dict],
                       now: datetime | None = None) -> list[str]:
    """Ordres ouverts depuis plus de STALE_ORDER_HOURS heures."""
    now = now or datetime.now(timezone.utc)
    out = []
    for o in orders or []:
        sub = o.get("submitted_at") or o.get("created_at") or ""
        try:
            ts = datetime.fromisoformat(str(sub).replace("Z", "+00:00"))
        except ValueError:
            continue
        if now - ts > timedelta(hours=STALE_ORDER_HOURS):
            out.append(f"ordre ouvert depuis {(now - ts).days} j : "
                       f"{o.get('side', '?')} {o.get('symbol', '?')} "
                       f"({o.get('order_type', o.get('type', '?'))})")
    return out


def check_cash(cash: float | None) -> list[str]:
    if cash is not None and cash < MIN_CASH_RATIO:
        return [f"cash Alpaca NÉGATIF : ${cash:,.0f}"]
    return []


def check_pockets_sum(snapshot: dict) -> list[str]:
    """La somme des poches doit ≈ valoir le portefeuille total."""
    total = float(snapshot.get("portfolio_value") or 0)
    pockets = snapshot.get("pockets") or {}
    if not total or not pockets:
        return []
    s = 0.0
    for v in pockets.values():
        s += float(v.get("market_value", 0) if isinstance(v, dict) else v or 0)
    if abs(s - total) / total > POCKET_TOLERANCE:
        return [f"somme des poches ${s:,.0f} ≠ portefeuille ${total:,.0f} "
                f"(écart {abs(s - total) / total:.1%})"]
    return []


def check_duplicate_positions(alpaca_positions: list[dict],
                              ibkr_positions: list[dict]) -> list[str]:
    """Même ticker détenu sur les DEUX brokers = double exécution probable."""
    a = {str(p.get("symbol", "")).upper() for p in alpaca_positions or []}
    i = {str(p.get("symbol", "")).split(".")[0].upper()
         for p in ibkr_positions or []}
    both = sorted(x for x in (a & i) if x)
    return [f"position en double Alpaca+IBKR : {t}" for t in both]


def check_equity_drift(snapshot_value: float | None,
                       broker_value: float | None) -> list[str]:
    """Snapshot interne vs réalité broker."""
    if not snapshot_value or not broker_value:
        return []
    drift = abs(snapshot_value - broker_value) / broker_value
    if drift > EQUITY_TOLERANCE:
        return [f"equity interne ${snapshot_value:,.0f} vs broker "
                f"${broker_value:,.0f} (écart {drift:.1%})"]
    return []


# ── Orchestration (collecte réelle) ───────────────────────────

def run_checks() -> list[str]:
    """Exécute tous les contrôles avec les données réelles. [] = tout est sain."""
    anomalies: list[str] = []

    alpaca_positions, broker_equity, cash, orders = [], None, None, []
    try:
        import trading_engine
        acct = trading_engine.get_account()
        cash = float(acct.get("cash", 0))
        broker_equity = float(acct.get("equity", 0))
        alpaca_positions = trading_engine.get_positions()
        orders = trading_engine.get_orders(status="open", limit=50)
    except Exception as e:
        log.warning(f"réconciliation : Alpaca injoignable ({e})")

    ibkr_positions, ibkr_equity, ibkr_connected = [], 0.0, False
    try:
        import ibkr_account
        ib = ibkr_account.get_account()
        if ib.get("connected"):
            ibkr_connected = True
            ibkr_positions = ib.get("positions", [])
            ibkr_equity = float(ib.get("net_liquidation", 0) or 0)
    except Exception as e:
        log.warning(f"réconciliation : IBKR injoignable ({e})")

    anomalies += check_stale_orders(orders)
    anomalies += check_cash(cash)
    anomalies += check_duplicate_positions(alpaca_positions, ibkr_positions)

    try:
        snaps = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
        if snaps:
            anomalies += check_pockets_sum(snaps[-1])
            # Dérive d'equity : UNIQUEMENT avec la vue broker COMPLÈTE
            # (le snapshot inclut IBKR → comparer sans IBKR = faux positif)
            if broker_equity and ibkr_connected:
                anomalies += check_equity_drift(
                    float(snaps[-1].get("portfolio_value") or 0),
                    broker_equity + ibkr_equity)
    except Exception:
        pass

    if anomalies:
        log.warning(f"réconciliation : {len(anomalies)} anomalie(s) : {anomalies}")
        try:
            from discord_alert import send_custom_alert
            send_custom_alert(
                alert_type="SYSTEME",
                title=f"⚠️ Réconciliation broker : {len(anomalies)} anomalie(s)",
                message="\n".join(f"• {a}" for a in anomalies[:10]),
                color="orange")
        except Exception:
            log.exception("alerte réconciliation non envoyée")
    return anomalies
