"""
http_client.py — Session HTTP partagée (pooling + keep-alive + retries sûrs).
==============================================================================
Pourquoi : chaque `requests.get(...)`/`requests.post(...)` ouvrait une NOUVELLE
connexion TCP + poignée de main TLS. Sur des dizaines d'appels par cycle (Alpaca,
FMP, FRED, NewsAPI, SEC EDGAR, Discord…) c'est de la latence et de la charge
réseau gaspillées. Une `requests.Session` réutilise les connexions ouvertes
(keep-alive) → appels nettement plus rapides après le premier.

⚠️  TRADING — sécurité ordres : les retries automatiques ne s'appliquent QU'AUX
    requêtes `GET` (idempotentes : lecture compte/positions/cours). Les `POST`
    (passage d'ordres Alpaca/IBKR) ne sont JAMAIS rejoués automatiquement
    (`allowed_methods = {"GET"}`) → AUCUN risque d'ordre dupliqué.

Usage : remplacer `requests.get(...)` par `http_client.get(...)` et
`requests.post(...)` par `http_client.post(...)`. Le timeout par défaut
(`DEFAULT_TIMEOUT`) est appliqué si l'appelant n'en passe pas.

NB : une Session par PROCESS (le bot, le dashboard, etc. sont des process
distincts lancés par start.py — chacun a son propre pool, c'est voulu).
La Session de `requests` est sûre à partager entre threads d'un même process.
"""

from __future__ import annotations

import threading

import requests
from requests.adapters import HTTPAdapter

try:                                   # urllib3 2.x (Python 3.14)
    from urllib3.util.retry import Retry
except Exception:                      # repli défensif
    Retry = None  # type: ignore[assignment]

DEFAULT_TIMEOUT = 12  # secondes — filet de sécurité si l'appelant n'en passe pas

_session: requests.Session | None = None
_lock = threading.Lock()


def _build_session() -> requests.Session:
    s = requests.Session()
    adapter_kwargs = {"pool_connections": 16, "pool_maxsize": 16}
    if Retry is not None:
        adapter_kwargs["max_retries"] = Retry(
            total=2,
            connect=2,
            read=2,
            backoff_factor=0.3,                        # 0s, 0.3s, 0.6s
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),        # ⚠️ JAMAIS de POST (ordres)
            respect_retry_after_header=True,
            raise_on_status=False,                     # laisse le code faire raise_for_status()
        )
    adapter = HTTPAdapter(**adapter_kwargs)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def session() -> requests.Session:
    """Session partagée du process (créée paresseusement, thread-safe)."""
    global _session
    if _session is None:
        with _lock:
            if _session is None:
                _session = _build_session()
    return _session


def get(url: str, **kwargs):
    """`requests.get` via la session poolée (timeout par défaut + retries GET)."""
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    return session().get(url, **kwargs)


def post(url: str, **kwargs):
    """`requests.post` via la session poolée (timeout par défaut, JAMAIS de retry)."""
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    return session().post(url, **kwargs)
