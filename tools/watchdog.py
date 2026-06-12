"""
watchdog.py — Chien de garde EXTERNE du stack (lot D3).

start.py supervise ses enfants, mais si start.py lui-même meurt (crash,
fermeture de console, reboot sans relance), personne ne le sait. Cette
sonde, lancée par le Planificateur de tâches toutes les 10 min :

  1. teste le verrou socket du stack (port 47791) ;
  2. stack absent → alerte Discord (type SYSTEME, push immédiat),
     dédupliquée : 1 alerte par épisode d'arrêt (re-alerte après 6 h) ;
  3. stack revenu → message de rétablissement + reset de l'état.

PAS de relance automatique par défaut : un arrêt peut être volontaire
(maintenance). Pour l'activer : créer le fichier data/watchdog_autorestart.flag
→ la sonde relancera launch_bot.bat après l'alerte.
"""

import socket
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

STACK_PORT = 47791                      # verrou de single_instance.py
STATE = ROOT / "data" / "watchdog_state.txt"
AUTORESTART_FLAG = ROOT / "data" / "watchdog_autorestart.flag"
REALERT_HOURS = 6


def stack_running() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", STACK_PORT), timeout=2):
            return True
    except OSError:
        return False


def _notify(title: str, message: str, color: str) -> None:
    try:
        from discord_alert import send_custom_alert
        send_custom_alert(alert_type="SYSTEME", title=title, message=message,
                          color=color)
    except Exception as e:
        print(f"alerte Discord impossible : {e}")


def main() -> int:
    now = datetime.now()
    last_down = None
    if STATE.exists():
        try:
            last_down = datetime.fromisoformat(STATE.read_text(encoding="utf-8").strip())
        except ValueError:
            pass

    if stack_running():
        if last_down is not None:        # rétablissement
            _notify("✅ Market Agent de retour en ligne",
                    f"Arrêt détecté à {last_down:%H:%M}, stack de nouveau actif.",
                    color="green")
            STATE.unlink(missing_ok=True)
        print("stack OK")
        return 0

    # Stack absent
    if last_down is None or now - last_down > timedelta(hours=REALERT_HOURS):
        STATE.parent.mkdir(exist_ok=True)
        if last_down is None:
            STATE.write_text(now.isoformat(), encoding="utf-8")
        _notify("🛑 Market Agent NE TOURNE PLUS",
                "Le verrou du stack (port 47791) ne répond pas. "
                + ("Relance automatique en cours…" if AUTORESTART_FLAG.exists()
                   else "Relance : double-clic sur le raccourci « Market Agent ». "
                        "(Relance auto : créer data/watchdog_autorestart.flag)"),
                color="red")

    if AUTORESTART_FLAG.exists():
        subprocess.Popen(["cmd", "/c", str(ROOT / "launch_bot.bat")],
                         cwd=str(ROOT),
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
        print("relance lancée")
    else:
        print("stack ABSENT (alerte envoyée si nouvel épisode)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
