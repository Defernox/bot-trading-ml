"""
Lanceur unique — démarre les 3 processus en parallèle :
  - main.py        : agent de surveillance + alertes
  - dashboard/app.py : interface web (localhost:8000)
  - ml_bot.py      : bot ML (signaux XGBoost, dual-broker, risk manager)

NB (07/07/2026) : discord_bot.py (fils « Analyse IA » Ollama sous chaque notif)
est retiré du lanceur — depuis la refonte notifs du 17/06 il ne faisait que
paraphraser des messages déjà pédagogiques. Le fichier reste sur disque ;
l'analyse IA à la demande vit dans l'onglet « IA Chat » du dashboard.

Lancement :
    python start.py                    # tous les processus
    python start.py --no-ml            # sans le bot ML
    python start.py --ml-dry-run       # bot ML en simulation

Arrêt : Ctrl+C
"""

import argparse
import subprocess
import sys
import os
import time
import signal

# Console UTF-8 sûre (évite un crash cp1252 sur les emojis sous Windows)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE = os.path.dirname(os.path.abspath(__file__))
PY   = sys.executable  # chemin vers le python du venv courant

# Forcer l'UTF-8 dans tous les sous-processus (bulletproof contre les emojis)
_CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

# NB : le python.exe du venv est un launcher qui relance le vrai interpréteur en
# enfant → on voit toujours 2 process par script (1 launcher + 1 réel). C'est NORMAL,
# ce n'est PAS deux instances.

# ── Garde anti-double-stack (verrou par socket, voir single_instance.py) ──────
# Empêche de lancer 2 stacks complets en même temps (double-clic sur le
# raccourci pendant qu'un stack tourne) : sinon Alpaca refuse la 2e connexion
# WebSocket ("connection limit exceeded" en boucle), le port 8000 est pris
# (dashboard en boucle de crash) et IBKR refuse le clientId déjà utilisé.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from log_setup import setup_logging
log = setup_logging("start")   # logs/start.log : historique crashs/relances
from single_instance import acquire as _acquire_lock

_STACK_LOCK = _acquire_lock("market_agent")
if _STACK_LOCK is None:
    print("=" * 55)
    print("  ⚠️  Market Agent tourne DÉJÀ !")
    print("  Un seul stack à la fois (sinon : conflits Alpaca/IBKR/port 8000).")
    print("  Dashboard de l'instance en cours : http://localhost:8000")
    print("  Pour redémarrer : ferme d'abord la fenêtre de l'instance actuelle.")
    print("=" * 55)
    sys.exit(0)

# ── Parsing des arguments ──────────────────────────────────────────────────────
parser = argparse.ArgumentParser(description="Market Agent — Lanceur multi-processus")
parser.add_argument("--no-ml",       action="store_true", help="Désactiver le bot ML")
parser.add_argument("--ml-dry-run",  action="store_true", help="Bot ML en simulation (pas d'ordres réels)")
parser.add_argument("--ml-retrain",  action="store_true", help="Forcer le ré-entraînement des modèles ML au démarrage")
args = parser.parse_args()

# ── Démarrage auto d'IB Gateway (via IBC) — fire-and-forget ───────────────────
# Si le port 4002 est fermé et qu'IBC est configuré (C:\IBC, identifiants dans
# config.ini), tools/start_ibkr.ps1 lance le Gateway et se logge tout seul.
# Le stack ne dépend PAS du résultat : sans IBC/Gateway, le bot tourne en
# Alpaca seul comme avant. Sortie du script → logs/ibkr_autostart.log.
_IBKR_SCRIPT = os.path.join(BASE, "tools", "start_ibkr.ps1")
if os.path.exists(_IBKR_SCRIPT):
    try:
        os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
        _ibkr_log = open(os.path.join(BASE, "logs", "ibkr_autostart.log"), "ab")
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", _IBKR_SCRIPT],
            stdout=_ibkr_log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        print("  🔌 IB Gateway : vérification/démarrage auto en arrière-plan")
    except Exception:
        log.warning("Démarrage auto IB Gateway impossible", exc_info=True)

# ── Processus à lancer ─────────────────────────────────────────────────────────
PROCESSES = [
    ("Agent surveillance", [PY, os.path.join(BASE, "main.py")]),
    ("Dashboard web",      [PY, os.path.join(BASE, "dashboard", "app.py")]),
]

# Ajouter le bot ML sauf si désactivé
if not args.no_ml:
    ml_cmd = [PY, os.path.join(BASE, "ml_bot.py")]
    if args.ml_dry_run:
        ml_cmd.append("--dry-run")
    if args.ml_retrain:
        ml_cmd.append("--retrain")
    PROCESSES.append(("Bot ML", ml_cmd))

procs = []

def stop_all(sig=None, frame=None):
    print("\n\nArrêt de tous les processus...")
    for name, p in procs:
        print(f"  ⛔ {name}")
        p.terminate()
    for name, p in procs:
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    print("Tout est arrêté.")
    sys.exit(0)

signal.signal(signal.SIGINT,  stop_all)
signal.signal(signal.SIGTERM, stop_all)

print("=" * 55)
print("  Market Agent — Démarrage")
if not args.no_ml:
    mode = "[DRY-RUN]" if args.ml_dry_run else "[LIVE]"
    print(f"  Bot ML activé {mode}")
print("=" * 55)

for name, cmd in PROCESSES:
    p = subprocess.Popen(cmd, cwd=BASE, env=_CHILD_ENV)
    procs.append((name, p))
    print(f"  ✅ {name} lancé (PID {p.pid})")
    time.sleep(0.3)   # délai minimal pour éviter les conflits de port au démarrage

# Compteur de redémarrages par processus (détection de boucle de crash)
restart_counts = {name: 0 for name, _ in PROCESSES}
restart_times  = {name: 0.0 for name, _ in PROCESSES}

print()
print("  Dashboard : http://localhost:8000")
if not args.no_ml:
    print("  Rapport ML : data/portfolio_report.html")
print("  Ctrl+C pour tout arrêter")
print("=" * 55)

# Surveille les processus — relance si l'un plante (avec garde anti-boucle)
MAX_RESTARTS_WINDOW = 5      # nb de relances tolérées…
RESTART_WINDOW_SEC  = 120    # …dans cette fenêtre avant de mettre en pause
while True:
    for i, (name, p) in enumerate(procs):
        if p.poll() is not None:
            now = time.time()
            # Réinitialiser le compteur si la dernière relance est ancienne
            if now - restart_times[name] > RESTART_WINDOW_SEC:
                restart_counts[name] = 0
            restart_counts[name] += 1
            restart_times[name] = now

            if restart_counts[name] > MAX_RESTARTS_WINDOW:
                log.error(f"{name} a planté {restart_counts[name]} fois en "
                          f"<{RESTART_WINDOW_SEC}s — relance suspendue 5 min. "
                          f"Les autres processus continuent.")
                try:   # boucle de crash = incident système → push Discord
                    from discord_alert import send_custom_alert
                    send_custom_alert(
                        alert_type="SYSTEME",
                        title=f"🛑 {name} en boucle de crash",
                        message=(f"{restart_counts[name]} arrêts en moins de "
                                 f"{RESTART_WINDOW_SEC}s — relance suspendue 5 min. "
                                 f"Voir logs/start.log et le log du process."),
                        color="red")
                except Exception:
                    log.exception("Alerte crash-loop non envoyée")
                time.sleep(300)
                restart_counts[name] = 0
                continue

            log.warning(f"{name} s'est arrêté (code {p.returncode}) — "
                        f"relance #{restart_counts[name]}")
            _, cmd = PROCESSES[i]
            new_p = subprocess.Popen(cmd, cwd=BASE, env=_CHILD_ENV)
            procs[i] = (name, new_p)
            log.info(f"{name} relancé (PID {new_p.pid})")
    time.sleep(10)
