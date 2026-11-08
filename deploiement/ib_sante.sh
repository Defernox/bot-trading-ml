#!/bin/bash
# Contrôle de santé d'IB Gateway (healthcheck Docker), avec auto-réparation.
#
# Sain = le port API paper (4002, interne au conteneur) répond.
# Incident du 08/11/2026 : le redémarrage quotidien de 7h00 (dimanche, pendant
# la remise à zéro hebdomadaire des serveurs IBKR) est resté bloqué sur une
# fenêtre de connexion, API fermée toute la journée. Docker ne relance pas un
# conteneur « unhealthy » : si l'API reste fermée plus de IB_SANTE_SEUIL_S
# (30 min par défaut), on arrête proprement la passerelle (SIGTERM au PID 1,
# géré par run.sh) et « restart: unless-stopped » la relance avec une nouvelle
# connexion. Le délai couvre le redémarrage quotidien et la validation téléphone.

repere=/tmp/.ib_api_ok
seuil=${IB_SANTE_SEUIL_S:-1800}

if bash -c 'exec 3<>/dev/tcp/127.0.0.1/4002' 2>/dev/null; then
    touch "$repere"
    exit 0
fi

[ -f "$repere" ] || touch "$repere"
age=$(( $(date +%s) - $(stat -c %Y "$repere") ))
if [ "$age" -gt "$seuil" ]; then
    touch "$repere"          # nouveau délai complet après la relance
    echo ".> API IBKR fermée depuis $((age / 60)) min (connexion bloquée) : redémarrage de la passerelle" \
        > /proc/1/fd/1 2>/dev/null
    kill -TERM 1
fi
exit 1
