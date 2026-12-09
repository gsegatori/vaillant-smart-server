"""Tetto alle richieste HTTP verso Vaillant, valido per QUALSIASI percorso di codice.

Vaillant banna l'IP di casa (WAF) o esaurisce la quota dell'account se riceve
troppe richieste. Le pause su login e letture fallite coprono gli errori; questo
tetto copre anche i bug che fanno troppe chiamate *riuscite*.

Si aggancia a ``CountingClientSession._request`` di myPyllant: ogni richiesta
HTTP della libreria (login, refresh del token, API) e quelle fatte da noi con
``api.aiohttp_session`` passano da li'. Oltre il tetto la richiesta non parte:
si alza ``VaillantRateCapped`` e la cache serve il valore vecchio.
"""
from __future__ import annotations

import logging
import time
from collections import deque

from myPyllant import http_client as _mp_http

log = logging.getLogger(__name__)

WINDOW_S = 3600.0


class VaillantPaused(Exception):
    """Chiamate a Vaillant sospese da noi (pausa o tetto): non e' un errore di
    rete, quindi non va ritentata. Gli endpoint di scrittura la mappano a 503."""

    def __init__(self, retry_in_s: float, message: str) -> None:
        self.retry_in_s = retry_in_s
        super().__init__(message)


class VaillantRateCapped(VaillantPaused):
    def __init__(self, retry_in_s: float, used: int, cap: int) -> None:
        self.used = used
        self.cap = cap
        super().__init__(
            retry_in_s,
            f"tetto di {cap} richieste/ora verso Vaillant raggiunto ({used}), "
            f"riprendo tra {retry_in_s:.0f}s",
        )


class UpstreamGuard:
    """Finestra mobile di un'ora sulle richieste HTTP verso Vaillant."""

    def __init__(self, max_requests_per_hour: int = 120) -> None:
        self.max_requests = max_requests_per_hour
        self._events: deque[float] = deque()
        self._last_cap_log = float("-inf")

    def _prune(self, now: float) -> None:
        while self._events and now - self._events[0] >= WINDOW_S:
            self._events.popleft()

    def requests_last_hour(self) -> int:
        self._prune(time.monotonic())
        return len(self._events)

    def acquire(self) -> None:
        """Registra una richiesta, o la rifiuta se il tetto e' raggiunto."""
        now = time.monotonic()
        self._prune(now)
        if self.max_requests > 0 and len(self._events) >= self.max_requests:
            retry_in = WINDOW_S - (now - self._events[0])
            # un solo log ogni 5 minuti: il punto e' non fare rumore
            if now - self._last_cap_log >= 300:
                log.error(
                    "TETTO richieste Vaillant raggiunto: %d nell'ultima ora (max %d). "
                    "Niente chiamate per %.0fs, si serve la cache. Se succede, c'e' un bug.",
                    len(self._events), self.max_requests, retry_in,
                )
                self._last_cap_log = now
            raise VaillantRateCapped(retry_in, len(self._events), self.max_requests)
        self._events.append(now)

    def reset(self) -> None:
        self._events.clear()
        self._last_cap_log = float("-inf")


guard = UpstreamGuard()


def install() -> bool:
    """Aggancia il tetto alla sessione HTTP di myPyllant. Idempotente.

    Ritorna False (e logga ERROR) se la libreria non ha piu' il punto d'aggancio:
    in quel caso il tetto NON e' attivo e va sistemato prima di aggiornare myPyllant.
    """
    cls = getattr(_mp_http, "CountingClientSession", None)
    orig = getattr(cls, "_request", None) if cls is not None else None
    if orig is None:
        log.error("myPyllant: CountingClientSession._request non trovato, tetto richieste Vaillant NON attivo")
        return False
    if getattr(orig, "_vaillant_guard", False):
        return True

    async def _guarded_request(self, method, str_or_url, **kwargs):
        guard.acquire()
        return await orig(self, method, str_or_url, **kwargs)

    _guarded_request._vaillant_guard = True  # type: ignore[attr-defined]
    cls._request = _guarded_request
    return True


def is_installed() -> bool:
    cls = getattr(_mp_http, "CountingClientSession", None)
    return bool(cls is not None and getattr(getattr(cls, "_request", None), "_vaillant_guard", False))
