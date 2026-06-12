"""
Client Finnhub partage — importe ce module dans tous les monitors.
La cle API est lue depuis le fichier .env (FINNHUB_API_KEY=ta_cle).

Dégradation gracieuse :
  - Si FINNHUB_API_KEY est absent, le module N'PLANTE PAS à l'import.
    `client` devient un stub dont chaque appel lève une RuntimeError claire,
    déjà gérée par les try/except des monitors (retour [] ou None).
  - `FINNHUB_AVAILABLE` indique si une clé est configurée.

Circuit breaker intégré :
  - S'ouvre après 5 échecs consécutifs → appels rejetés immédiatement
  - Se referme automatiquement après 60 s (période HALF_OPEN)
  - Log les transitions d'état pour diagnostiquer les coupures API

Usage :
    from finnhub_client import client, finnhub_cb, FINNHUB_AVAILABLE

    try:
        quote = finnhub_cb.call(client.quote, ticker)
    except RuntimeError:
        # circuit ouvert OU clé absente — ignorer ce ticker
    except Exception:
        # erreur Finnhub ponctuelle
"""

import os
from dotenv import load_dotenv
from circuit_breaker import CircuitBreaker

load_dotenv()

API_KEY = os.getenv("FINNHUB_API_KEY", "")
FINNHUB_AVAILABLE = bool(API_KEY)


class _NoKeyClient:
    """Stub utilisé quand FINNHUB_API_KEY est absent.
    Chaque accès d'attribut renvoie une fonction qui lève une RuntimeError
    explicite — capturée par les try/except des monitors (dégradation propre)."""

    _MSG = (
        "FINNHUB_API_KEY absent — surveillance Finnhub désactivée. "
        "Inscription gratuite sur https://finnhub.io puis ajoutez "
        "FINNHUB_API_KEY=votre_cle dans .env"
    )

    def __getattr__(self, name):
        def _raise(*args, **kwargs):
            raise RuntimeError(_NoKeyClient._MSG)
        return _raise


if FINNHUB_AVAILABLE:
    import finnhub
    client = finnhub.Client(api_key=API_KEY)
else:
    print(f"[FINNHUB] {_NoKeyClient._MSG}")
    client = _NoKeyClient()

# Circuit breaker partagé pour tous les monitors Finnhub
# failure_threshold=5 : 5 erreurs consécutives → OPEN
# recovery_timeout=60  : rééssai après 60 s
finnhub_cb = CircuitBreaker("finnhub", failure_threshold=5, recovery_timeout=60)
