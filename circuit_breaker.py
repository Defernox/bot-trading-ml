"""
Circuit breaker générique pour les appels API à rate-limit (Finnhub, etc.).

États :
  CLOSED    → fonctionnement normal
  OPEN      → API considérée hors-service, appels rejetés immédiatement
  HALF_OPEN → période de test : un appel de contrôle, si réussi → CLOSED

Usage :
    from circuit_breaker import CircuitBreaker
    _cb = CircuitBreaker("finnhub", failure_threshold=5, recovery_timeout=60)

    try:
        result = _cb.call(client.quote, ticker)
    except RuntimeError:
        # circuit ouvert
    except Exception:
        # erreur API réelle
"""

import logging
import threading
import time
from typing import Callable, Any

log = logging.getLogger(__name__)


class CircuitBreaker:
    CLOSED    = "CLOSED"
    OPEN      = "OPEN"
    HALF_OPEN = "HALF_OPEN"

    def __init__(
        self,
        name: str,
        failure_threshold: int   = 5,
        recovery_timeout:  float = 60.0,
        half_open_probes:  int   = 1,
    ) -> None:
        self.name              = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout  = recovery_timeout
        self.half_open_probes  = half_open_probes

        self._state          = self.CLOSED
        self._failure_count  = 0
        self._success_probes = 0
        self._opened_at: float = 0.0
        self._lock = threading.Lock()

    # ── Propriété état (with auto-transition OPEN → HALF_OPEN) ───

    @property
    def state(self) -> str:
        with self._lock:
            if self._state == self.OPEN:
                if time.monotonic() - self._opened_at >= self.recovery_timeout:
                    self._state = self.HALF_OPEN
                    self._success_probes = 0
                    log.info("[CB:%s] OPEN → HALF_OPEN", self.name)
            return self._state

    # ── Callbacks internes ────────────────────────────────────────

    def _record_success(self) -> None:
        with self._lock:
            if self._state == self.HALF_OPEN:
                self._success_probes += 1
                if self._success_probes >= self.half_open_probes:
                    self._state         = self.CLOSED
                    self._failure_count = 0
                    log.info("[CB:%s] HALF_OPEN → CLOSED ✓", self.name)
            else:
                self._failure_count = 0

    def _record_failure(self, exc: Exception) -> None:
        with self._lock:
            self._failure_count += 1
            if self._state == self.HALF_OPEN or self._failure_count >= self.failure_threshold:
                self._state     = self.OPEN
                self._opened_at = time.monotonic()
                log.warning(
                    "[CB:%s] → OPEN (%d échecs) : %s",
                    self.name, self._failure_count, exc,
                )

    # ── Point d'entrée public ────────────────────────────────────

    def call(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        """
        Exécute func(*args, **kwargs) en appliquant la logique circuit-breaker.
        Lève RuntimeError si le circuit est OPEN.
        """
        current = self.state   # déclenche la transition OPEN→HALF_OPEN si besoin
        if current == self.OPEN:
            raise RuntimeError(
                f"[CircuitBreaker:{self.name}] Circuit OPEN — "
                f"réouverture dans {max(0, self.recovery_timeout - (time.monotonic() - self._opened_at)):.0f}s"
            )
        try:
            result = func(*args, **kwargs)
            self._record_success()
            return result
        except Exception as exc:
            self._record_failure(exc)
            raise

    def __repr__(self) -> str:
        return f"<CircuitBreaker name={self.name!r} state={self._state} failures={self._failure_count}>"
