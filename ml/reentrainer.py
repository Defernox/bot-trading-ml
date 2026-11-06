"""
ml/reentrainer.py — Ré-entraînement forcé de tous les modèles (xgb + logit)
=============================================================================
Avec la config actuelle (features relatives comprises si l'option est active).
Utile après un changement de features : le bot ré-entraîne de lui-même un
modèle devenu incompatible, mais cette commande le fait d'un coup, hors séance.

Sur le serveur :
    docker compose exec bot python -m ml.reentrainer
    docker compose restart bot        # le bot recharge les modèles au démarrage

N'envoie aucun ordre, ne prend pas le verrou du bot (il peut tourner à côté).
"""

from __future__ import annotations

import sys


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    from exploitation import journaux
    journaux.configurer("INFO")
    from ml.ml_model import MODELS_DIR
    from ml_bot import MLBot

    bot = MLBot(dry_run=True)
    bot._running = True
    n = bot._retrain_all(bot._load_universes())
    print(f"{n} modèle(s) entraîné(s) ({', '.join(bot._modeles())}) dans {MODELS_DIR}"
          f" — features relatives : {'oui' if bot.fe.relatives else 'non'}")
    return 0 if n else 1


if __name__ == "__main__":
    raise SystemExit(main())
