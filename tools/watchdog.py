"""
watchdog.py — Chien de garde EXTERNE du stack (lot D3 + relance auto 18/06).

start.py supervise ses enfants, mais si start.py lui-même meurt (crash,
fermeture de console, reboot Windows sans relance), personne ne le sait. Cette
sonde, lancée par le Planificateur de tâches toutes les 10 min :

  1. teste le verrou socket du stack (port 47791) ;
  2. stack absent → alerte Discord (type SYSTEME, push immédiat),
     dédupliquée : 1 alerte par épisode d'arrêt (re-alerte après 6 h) ;
  3. stack revenu → message de rétablissement + reset de l'état.

Relance automatique (OPT-IN) : créer le fichier data/watchdog_autorestart.flag.
  - Le stack n'est relancé qu'après un arrêt CONFIRMÉ depuis ≥ N minutes (délai
    de grâce, anti arrêt volontaire bref ET laisse à start.py le temps de se
    rétablir lui-même). N = contenu du flag (entier = minutes), sinon
    RESTART_GRACE_MIN_DEFAULT. Ex. : flag contenant « 10 » → relance après
    ~10 min d'absence (soit la 2e sonde consécutive en panne).
  - La 1re détection ne relance JAMAIS (on attend la sonde suivante = anti-blip).
  - Maintenance volontaire : SUPPRIMER le flag d'abord (sinon le bot revient tout
    seul), ou désactiver la tâche planifiée MarketAgent-Watchdog.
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
RESTART_GRACE_MIN_DEFAULT = 10         # minutes d'arrêt confirmé avant relance auto


def stack_running() -> bool:
    """True si le verrou du stack (port STACK_PORT) est DÉTENU.

    On teste par un BIND — sémantique exacte du verrou single_instance —, PAS
    par une connexion : la socket-verrou écoute mais n'accept() JAMAIS
    (backlog 1). S'y connecter de façon répétée (1 sonde / 10 min) remplit le
    backlog et finit par timeouter → faux « stack absent ». Le bind, lui, échoue
    si et seulement si le port est déjà pris (= stack vivant)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", STACK_PORT))
        return False          # bind OK → port libre → stack absent
    except OSError:
        return True           # port déjà pris → stack vivant
    finally:
        s.close()


def _restart_grace_minutes() -> int:
    """Minutes d'arrêt confirmé avant relance (contenu du flag, sinon défaut)."""
    try:
        return max(0, int(AUTORESTART_FLAG.read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return RESTART_GRACE_MIN_DEFAULT


def _should_restart(now: datetime, last_down: "datetime | None",
                    autorestart_on: bool, grace_min: int) -> bool:
    """Relance seulement si : flag présent ET arrêt confirmé depuis ≥ grace_min.
    last_down=None (1re détection) → on attend la sonde suivante (anti-blip)."""
    if not autorestart_on or last_down is None:
        return False
    return now - last_down >= timedelta(minutes=grace_min)


def _notify(title: str, message: str, color: str) -> None:
    try:
        from discord_alert import send_custom_alert
        send_custom_alert(alert_type="SYSTEME", title=title, message=message,
                          color=color)
    except Exception as e:
        print(f"alerte Discord impossible : {e}")


def _launch_stack() -> None:
    """Relance le stack DANS LA SESSION INTERACTIVE de l'utilisateur.

    ⚠️ Le watchdog (tâche planifiée /sc minute) tourne en SESSION 0. Y lancer
    `launch_bot.bat` directement créerait un bot en session 0 : invisible et
    NON contrôlable par l'utilisateur (son bouton STOP, en session interactive,
    ne peut pas le tuer sans droits admin). On déclenche donc la tâche
    `MarketAgent-Startup` (interactive, « seulement si l'utilisateur est
    connecté ») via `schtasks /run` : Task Scheduler l'exécute dans la session
    de l'utilisateur → bot visible et killable normalement.
    Si la tâche n'existe pas : on ALERTE, on ne lance RIEN (un Popen partirait en
    session 0 = bot invisible/non killable — le piège qu'on veut éviter)."""
    try:
        r = subprocess.run(["schtasks", "/run", "/tn", "MarketAgent-Startup"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return
        why = f"schtasks /run code {r.returncode}"
    except Exception as e:
        why = str(e)
    print(f"relance via tâche Startup impossible ({why})")
    _notify("⚠️ Relance auto impossible",
            "La tâche MarketAgent-Startup n'est pas installée — le watchdog ne peut "
            "pas relancer le bot dans ta session. Lance "
            "tools/install_taches_planifiees.ps1.",
            color="orange")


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
    autorestart = AUTORESTART_FLAG.exists()
    grace = _restart_grace_minutes()
    if last_down is None or now - last_down > timedelta(hours=REALERT_HOURS):
        STATE.parent.mkdir(exist_ok=True)
        if last_down is None:
            STATE.write_text(now.isoformat(), encoding="utf-8")
        if autorestart:
            tail = f"Relance auto dans ~{grace} min si toujours absent."
        else:
            tail = ("Relance : double-clic sur le raccourci « Market Agent ». "
                    "(Relance auto : créer data/watchdog_autorestart.flag)")
        _notify("🛑 Market Agent NE TOURNE PLUS",
                f"Le verrou du stack (port {STACK_PORT}) ne répond pas. {tail}",
                color="red")

    if _should_restart(now, last_down, autorestart, grace):
        _launch_stack()
        print(f"relance lancée (arrêt confirmé depuis ≥{grace} min)")
    elif autorestart:
        print(f"arrêt détecté — relance différée (grâce {grace} min)")
    else:
        print("stack ABSENT (relance auto désactivée — pas de flag)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
