"""
Cache de prix en temps réel via Alpaca WebSocket.

Principe :
  - Un thread de fond maintient une connexion WebSocket Alpaca Data Stream
  - Il met à jour un dict en mémoire : { ticker → PriceSnapshot }
  - price_monitor.py consulte d'abord ce cache (latence < 100 ms)
    avant de tomber sur Finnhub (latence ≥ 1 s)

Dépendance : alpaca-py (pip install alpaca-py)

Configuration .env :
  ALPACA_API_KEY    = ...
  ALPACA_SECRET_KEY = ...
  ALPACA_MODE       = paper   # ou "live"

Activation :
  Le stream démarre automatiquement à l'import de ce module
  si les clés Alpaca sont présentes.
  Il se reconnecte automatiquement en cas de déconnexion.
"""

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)

ALPACA_API_KEY    = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET_KEY = os.getenv("ALPACA_SECRET_KEY", "")
ALPACA_MODE       = os.getenv("ALPACA_MODE", "paper")


@dataclass
class PriceSnapshot:
    ticker:      str
    price:       float
    prev_close:  float      = 0.0
    pct_change:  float      = 0.0
    volume:      int        = 0
    updated_at:  float      = field(default_factory=time.monotonic)

    @property
    def age_seconds(self) -> float:
        return time.monotonic() - self.updated_at

    @property
    def is_fresh(self) -> bool:
        """Considère les données fraîches si < 60 s."""
        return self.age_seconds < 60.0


# ── Cache partagé ─────────────────────────────────────────────
_cache: dict[str, PriceSnapshot] = {}
_cache_lock = threading.Lock()

# ── Méta-état du stream ──────────────────────────────────────
_stream_active   = False
_stream_thread:  Optional[threading.Thread] = None
_prev_closes:    dict[str, float] = {}   # pré-chargé depuis yfinance au démarrage


def get_price(ticker: str) -> Optional[PriceSnapshot]:
    """
    Retourne le snapshot si disponible et frais (< 60 s), sinon None.
    Thread-safe.
    """
    with _cache_lock:
        snap = _cache.get(ticker.upper())
    if snap and snap.is_fresh:
        return snap
    return None


def get_all_prices() -> dict[str, PriceSnapshot]:
    """Retourne une copie du cache complet."""
    with _cache_lock:
        return dict(_cache)


def is_active() -> bool:
    """True si le stream WebSocket est connecté et actif."""
    return _stream_active


# ── Chargement des cours de clôture précédents ────────────────

def _load_prev_closes(tickers: list[str]) -> dict[str, float]:
    """
    Charge les cours de clôture de la veille via yfinance (hors marché).
    Utilisé pour calculer la variation % en temps réel.
    """
    try:
        import yfinance as yf
        closes: dict[str, float] = {}
        data = yf.download(
            tickers, period="2d", interval="1d",
            progress=False, auto_adjust=True,
        )
        if "Close" in data.columns:
            # multi-ticker → MultiIndex
            for ticker in tickers:
                try:
                    series = data["Close"][ticker].dropna()
                    if len(series) >= 2:
                        closes[ticker] = float(series.iloc[-2])
                    elif len(series) == 1:
                        closes[ticker] = float(series.iloc[-1])
                except Exception:
                    pass
        return closes
    except Exception as exc:
        log.warning("[alpaca_stream] _load_prev_closes: %s", exc)
        return {}


# ── Handlers WebSocket ────────────────────────────────────────

async def _on_trade(trade) -> None:
    """Callback Alpaca — appelé à chaque transaction (prix le plus récent).
    Doit être une coroutine : alpaca-py exige des handlers async."""
    global _stream_active
    _stream_active = True
    ticker = trade.symbol.upper()
    price  = float(trade.price)
    prev   = _prev_closes.get(ticker, price)
    pct    = round(((price - prev) / prev) * 100, 2) if prev else 0.0
    snap   = PriceSnapshot(
        ticker=ticker, price=price, prev_close=prev,
        pct_change=pct, volume=trade.size,
    )
    with _cache_lock:
        existing = _cache.get(ticker)
        if existing:
            snap.volume = existing.volume + trade.size   # cumul volume séance
        _cache[ticker] = snap


async def _on_bar(bar) -> None:
    """Callback Alpaca — bar minutaire (fallback si pas de trade récent).
    Doit être une coroutine : alpaca-py exige des handlers async."""
    ticker = bar.symbol.upper()
    price  = float(bar.close)
    prev   = _prev_closes.get(ticker, price)
    pct    = round(((price - prev) / prev) * 100, 2) if prev else 0.0
    snap   = PriceSnapshot(
        ticker=ticker, price=price, prev_close=prev,
        pct_change=pct, volume=bar.volume,
    )
    with _cache_lock:
        existing = _cache.get(ticker)
        if existing and existing.is_fresh:
            return   # on a déjà une donnée plus fraîche
        _cache[ticker] = snap


# ── Anti-spam des erreurs WebSocket internes alpaca-py ────────────────────────
# alpaca-py catch "connection limit exceeded" (2e connexion sur un compte free)
# et RÉESSAIE EN BOUCLE CHAUDE avec un log.exception complet à chaque tour
# → des centaines de tracebacks. On filtre : 1 ligne max/60s, sans traceback,
# et on compte les échecs pour que le chien de garde coupe le stream.

_ws_fail_count = {"n": 0}            # incrémenté par le filtre, lu par le watchdog
_MAX_AUTH_FAILS = 20                 # échecs consécutifs avant de couper + backoff


class _RateLimitFilter(logging.Filter):
    """Supprime les tracebacks et limite chaque message identique à 1/60 s."""

    def __init__(self, window: float = 60.0):
        super().__init__()
        self._last: dict[str, float] = {}
        self._window = window

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "connection limit exceeded" in msg or "auth failed" in msg:
            _ws_fail_count["n"] += 1
        record.exc_info = None       # pas de traceback dans les logs
        record.exc_text = None
        key = msg[:80]
        now = time.monotonic()
        if now - self._last.get(key, 0.0) < self._window:
            return False
        self._last[key] = now
        return True


def _quiet_noisy_loggers() -> None:
    # Filtre directement sur le logger exact d'alpaca-py (les filtres de logger
    # ne s'héritent pas — il faut viser le bon nom de module).
    logging.getLogger("alpaca.data.live.websocket").addFilter(_RateLimitFilter())
    # websockets logge "ConnectionClosedError exception in shielded future"
    # avec traceback à chaque coupure → silence (le niveau s'hérite, lui).
    logging.getLogger("websockets").setLevel(logging.CRITICAL)


# ── Thread principal ──────────────────────────────────────────

def _stream_worker(tickers: list[str]) -> None:
    """
    Thread de fond qui maintient la connexion WebSocket Alpaca.
    Se reconnecte automatiquement avec backoff exponentiel.
    Si l'auth échoue en boucle (ex. une AUTRE connexion occupe le slot du
    compte free), un chien de garde coupe le stream → backoff long, pas de spam.
    """
    global _stream_active, _prev_closes

    from alpaca.data.live import StockDataStream

    _quiet_noisy_loggers()
    log.info("[alpaca_stream] Démarrage du stream — %d tickers", len(tickers))
    _prev_closes = _load_prev_closes(tickers)
    log.info("[alpaca_stream] Clôtures précédentes chargées pour %d tickers", len(_prev_closes))

    backoff = 5.0   # délai initial de reconnexion

    while True:
        auth_fails_before = _ws_fail_count["n"]
        stream_done = threading.Event()
        try:
            _stream_active = False
            stream = StockDataStream(ALPACA_API_KEY, ALPACA_SECRET_KEY)
            stream.subscribe_trades(_on_trade, *tickers)
            stream.subscribe_bars(_on_bar, *tickers)

            # Chien de garde : alpaca-py ne sort JAMAIS de run() sur un échec
            # d'auth (boucle chaude interne) → on coupe nous-mêmes après N échecs.
            # Liaison EXPLICITE des variables de boucle (défauts d'argument) :
            # sinon un vieux watchdog encore vivant verrait les variables de
            # l'itération suivante et pourrait couper le NOUVEAU stream.
            def _watchdog(stream_done=stream_done,
                          auth_fails_before=auth_fails_before, stream=stream):
                while not stream_done.wait(timeout=1.0):
                    if _ws_fail_count["n"] - auth_fails_before >= _MAX_AUTH_FAILS:
                        try:
                            stream.stop()
                        except Exception:
                            pass
                        return

            threading.Thread(target=_watchdog, daemon=True,
                             name="alpaca-stream-watchdog").start()

            log.info("[alpaca_stream] WebSocket connecté ✓")
            stream.run()     # bloquant

        except Exception as exc:
            _stream_active = False
            log.warning("[alpaca_stream] Déconnexion (%s) — reconnexion dans %.0fs", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 300.0)   # max 5 min
        else:
            _stream_active = False
            if _ws_fail_count["n"] - auth_fails_before >= _MAX_AUTH_FAILS:
                # Coupé par le watchdog : slot de connexion Alpaca occupé ailleurs
                log.warning(
                    "[alpaca_stream] Limite de connexion Alpaca atteinte (une autre "
                    "connexion utilise le compte ?) — nouvelle tentative dans %.0fs",
                    backoff,
                )
                time.sleep(backoff)
                backoff = min(backoff * 2, 300.0)
            else:
                backoff = 5.0   # sortie propre → reset
        finally:
            stream_done.set()


# ── Démarrage auto ────────────────────────────────────────────

def start(tickers: list[str]) -> bool:
    """
    Démarre le stream WebSocket en arrière-plan.
    Retourne True si le stream a pu démarrer, False sinon (clés manquantes).
    Idempotent : sans effet si déjà démarré.
    """
    global _stream_thread

    if not ALPACA_API_KEY or not ALPACA_SECRET_KEY:
        log.warning(
            "[alpaca_stream] Clés Alpaca manquantes — stream désactivé. "
            "Ajoutez ALPACA_API_KEY et ALPACA_SECRET_KEY dans .env"
        )
        return False

    if _stream_thread and _stream_thread.is_alive():
        return True   # déjà actif

    try:
        import importlib.util
        if importlib.util.find_spec("alpaca.data.live") is None:
            raise ImportError("alpaca.data.live absent")
    except ImportError:
        log.warning("[alpaca_stream] alpaca-py non installé (pip install alpaca-py)")
        return False

    _stream_thread = threading.Thread(
        target=_stream_worker,
        args=(tickers,),
        daemon=True,
        name="alpaca-stream",
    )
    _stream_thread.start()
    log.info("[alpaca_stream] Thread démarré (daemon)")
    return True
