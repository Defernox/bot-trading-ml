"""
check_forex_permission.py — Teste la permission forex IBKR et l'active si OK
=============================================================================
À lancer quand tu veux (ex. le matin après l'activation de la permission dans
le Client Portal — la synchro live→paper peut prendre jusqu'à 24h).

Ce qu'il fait :
  1. Place un bracket forex de TEST sur EURUSD (entrée limite très en-dessous
     du marché → ne peut PAS se remplir), puis l'annule immédiatement.
  2. Si IBKR l'ACCEPTE (Submitted/PreSubmitted) → crée data/forex_enabled.flag :
     le bot ML se met à trader le forex AU CYCLE SUIVANT, sans redémarrage.
  3. Si IBKR le rejette encore (err 201 levier) → affiche le message et ne
     change rien (relance le script plus tard).

Usage :
    venv\\Scripts\\python.exe check_forex_permission.py
    (ou double-clic sur activer_forex.bat)
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import logging
logging.basicConfig(level=logging.ERROR)

ROOT = Path(__file__).parent
FLAG = ROOT / "data" / "forex_enabled.flag"

OK_STATUSES = {"submitted", "presubmitted", "pendingsubmit"}


def main() -> int:
    from ml.execution_engine import IBKRBroker
    from ib_insync import LimitOrder, StopOrder
    from datetime import datetime

    print("=" * 60)
    print("  Test de la permission forex IBKR")
    print("=" * 60)

    b = IBKRBroker()
    b.client_id = 7   # clientId dédié (bot=1, dashboard=9)
    if not b.connect():
        print("\n[ECHEC] IB Gateway non joignable (port 4002).")
        print("        Lance IB Gateway, connecte-toi, puis relance ce script.")
        return 1

    errs = []
    b.ib.errorEvent += lambda reqId, code, msg, *a: errs.append((code, msg))
    try:
        c = b._resolve_contract("EURUSD=X")
        b.ib.qualifyContracts(c)
        entry = b._round_to_tick(c, 1.02)     # très en-dessous du marché → pas de fill
        stop  = b._round_to_tick(c, 1.0098)
        tp    = b._round_to_tick(c, 1.0404)
        print(f"\nOrdre de TEST (non-remplissant) : BUY 25000 EURUSD @ {entry} "
              f"(stop {stop} / tp {tp})")

        parent = LimitOrder("BUY", 25000, entry)
        parent.orderId = b.ib.client.getReqId()
        parent.transmit = False
        s = StopOrder("SELL", 25000, stop); s.parentId = parent.orderId; s.transmit = False
        t = LimitOrder("SELL", 25000, tp);  t.parentId = parent.orderId; t.transmit = True

        tr = b.ib.placeOrder(c, parent)
        b.ib.placeOrder(c, s)
        b.ib.placeOrder(c, t)
        b.ib.sleep(4)
        status = str(tr.orderStatus.status).lower()
        print(f"Statut IBKR : {tr.orderStatus.status}")

        # Toujours annuler l'ordre de test
        b.ib.cancelOrder(parent)
        b.ib.sleep(2)

        if status in OK_STATUSES:
            FLAG.parent.mkdir(exist_ok=True)
            FLAG.write_text(f"forex valide le {datetime.now().isoformat(timespec='seconds')}\n",
                            encoding="utf-8")
            print("\n" + "=" * 60)
            print("  ✅ PERMISSION FOREX OK — trading forex ACTIVÉ")
            print("  Le bot ML tradera le forex dès son prochain cycle (≤5 min).")
            print("  (Aucun redémarrage nécessaire.)")
            print("=" * 60)
            try:
                from discord_alert import send_custom_alert
                send_custom_alert(
                    alert_type="IBKR",
                    title="🟢 Trading forex activé",
                    message="La permission forex IBKR est validée. Le bot ML trade "
                            "désormais les paires forex (EURUSD, GBPUSD, USDJPY…).",
                    color="green",
                )
            except Exception:
                pass
            return 0
        else:
            rejet = next((m for c_, m in errs if c_ == 201), "")
            print("\n[PAS ENCORE] IBKR rejette toujours le forex.")
            if rejet:
                print(f"  Raison : {rejet[:120]}")
            print("  → La synchro de permission (live→paper) peut prendre jusqu'à 24h.")
            print("  → Vérifie aussi : compte paper en mode MARGIN (pas Cash),")
            print("    permission activée pour le bon environnement (paper).")
            print("  Relance ce script plus tard — rien n'a été modifié.")
            return 2
    finally:
        b.disconnect()


if __name__ == "__main__":
    sys.exit(main())
