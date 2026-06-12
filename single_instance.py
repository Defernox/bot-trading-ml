"""
single_instance.py — Verrou mono-instance par socket localhost
================================================================
Garantit qu'UNE seule instance d'un composant tourne, de façon fiable :

  - L'OS garantit l'exclusivité du bind (impossible d'avoir 2 détenteurs).
  - Le verrou est libéré AUTOMATIQUEMENT à la mort du process, même après
    un kill forcé (contrairement à un fichier PID qui devient périmé et
    peut être volé — bug du 10/06 : 2 stacks ont tourné en même temps).
  - Immune au faux-positif du launcher venv (seul le vrai interpréteur binde).

Usage :
    from single_instance import acquire
    lock = acquire("market_agent")          # None si déjà lancé
    if lock is None:
        print("Déjà lancé !"); sys.exit(0)
    # garder `lock` référencé tant que le process vit
"""

from __future__ import annotations

import socket

# Ports sentinelles (localhost uniquement, jamais exposés)
PORTS = {
    "market_agent": 47791,   # stack complet (start.py)
    "ml_bot":       47792,   # bot de trading ML
}


def acquire(name: str) -> socket.socket | None:
    """
    Tente de prendre le verrou `name`. Retourne la socket (à garder référencée
    tant que le process vit) ou None si une autre instance la détient déjà.
    """
    port = PORTS[name]
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # PAS de SO_REUSEADDR : on VEUT que le 2e bind échoue.
    try:
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def is_running(name: str) -> bool:
    """True si une instance détient déjà le verrou (sans le prendre)."""
    lock = acquire(name)
    if lock is None:
        return True
    lock.close()
    return False
