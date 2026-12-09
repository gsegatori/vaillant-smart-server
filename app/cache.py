"""Cache persistente JSON con TTL, serve-stale-on-error e single-flight per chiave.

Pattern:
- get_or_fetch(key, ttl, fetcher) ritorna value e serve-stale-flag.
- Se l'entry esiste e non e' scaduta: ritorna subito.
- Altrimenti acquisisce un lock per quella chiave (single-flight) e chiama fetcher.
- Se fetcher fallisce ma c'e' un valore vecchio in cache: lo ritorna marcato stale.
- Dopo un fallimento la chiave va in pausa (min(TTL, failure_cooldown_s)): niente
  nuovi fetch finche' non scade, si serve lo stale (o si rilancia l'ultimo errore).
- Persistenza atomica via tempfile + rename.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)


@dataclass
class _Entry:
    value: Any
    fetched_at: float  # unix timestamp
    ttl_seconds: int


class PersistentCache:
    def __init__(self, path: Path, failure_cooldown_s: float = 300.0) -> None:
        self._path = Path(path)
        self._data: dict[str, _Entry] = {}
        # Pausa per chiave dopo un fetch fallito. Senza, ogni poll di OH su una
        # chiave scaduta rifaceva la chiamata (x3 retry) anche con Vaillant in
        # errore: decine di chiamate al minuto, che Vaillant punisce col ban.
        self._failure_cooldown = failure_cooldown_s
        self._retry_after: dict[str, float] = {}
        self._last_error: dict[str, BaseException] = {}
        self._write_lock = asyncio.Lock()
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._load_from_disk()

    def _load_from_disk(self) -> None:
        if not self._path.exists():
            log.info("cache file %s missing, starting empty", self._path)
            return
        try:
            raw = json.loads(self._path.read_text())
            for k, v in raw.items():
                self._data[k] = _Entry(value=v["value"], fetched_at=v["fetched_at"], ttl_seconds=v["ttl_seconds"])
            log.info("cache loaded %d entries from %s", len(self._data), self._path)
        except (OSError, ValueError, KeyError) as e:
            log.warning("cache file %s unreadable (%s), starting empty", self._path, e)

    def _key_lock(self, key: str) -> asyncio.Lock:
        if key not in self._key_locks:
            self._key_locks[key] = asyncio.Lock()
        return self._key_locks[key]

    def _is_fresh(self, entry: _Entry, now: float) -> bool:
        return (now - entry.fetched_at) < entry.ttl_seconds

    async def get_or_fetch(
        self,
        key: str,
        ttl_seconds: int,
        fetcher: Callable[[], Awaitable[Any]],
        force_refresh: bool = False,
    ) -> tuple[Any, bool]:
        """Returns (value, is_stale). Raises only if fetch fails and no cache available."""
        now = time.time()
        cached = self._data.get(key)
        if cached and not force_refresh and self._is_fresh(cached, now):
            return cached.value, False
        paused = self._paused(key, now, cached, force_refresh)
        if paused is not None:
            return paused

        async with self._key_lock(key):
            # re-check inside lock (another task may have refreshed)
            now = time.time()
            cached = self._data.get(key)
            if cached and not force_refresh and self._is_fresh(cached, now):
                return cached.value, False
            paused = self._paused(key, now, cached, force_refresh)
            if paused is not None:
                return paused

            try:
                value = await fetcher()
                self._data[key] = _Entry(value=value, fetched_at=now, ttl_seconds=ttl_seconds)
                self._retry_after.pop(key, None)
                self._last_error.pop(key, None)
                await self._persist()
                return value, False
            except Exception as e:
                cooldown = min(self._failure_cooldown, ttl_seconds)
                if cooldown > 0:
                    self._retry_after[key] = now + cooldown
                    self._last_error[key] = e
                if cached is not None:
                    age_s = now - cached.fetched_at
                    log.warning(
                        "fetch '%s' failed (%s); serving stale (age=%.0fs), next try in %.0fs",
                        key, str(e)[:300], age_s, cooldown,
                    )
                    return cached.value, True
                raise

    def _paused(
        self, key: str, now: float, cached: _Entry | None, force_refresh: bool
    ) -> tuple[Any, bool] | None:
        """Se la chiave e' in pausa dopo un errore: stale se c'e', altrimenti
        rilancia l'ultimo errore. None = nessuna pausa, si puo' fare il fetch."""
        if force_refresh or now >= self._retry_after.get(key, 0.0):
            return None
        if cached is not None:
            return cached.value, True
        raise self._last_error[key]

    async def serve_only(self, key: str) -> Any | None:
        """Ritorna SEMPRE quello che e' in cache anche se scaduto, senza chiamare il fetcher.

        Usato quando il sistema e' in modalita' 'disabled' (kill-switch attivo).
        """
        entry = self._data.get(key)
        return entry.value if entry else None

    def invalidate(self, key: str) -> None:
        self._data.pop(key, None)

    def patch_value(self, key: str, **fields: Any) -> bool:
        """Aggiorna in-place alcuni campi di un valore dict gia' cachato.

        Mantiene fetched_at e ttl_seconds invariati: l'entry resta valida fino
        alla sua scadenza naturale, dopodiche' viene rifetchata e riconciliata.
        Usato per l'optimistic update dopo una write confermata (es. cambio
        mode): cosi' OH vede subito lo stato nuovo senza una chiamata extra a
        Vaillant, e anche su quota la serve-stale ritorna il valore corretto.

        Ritorna True se l'entry esisteva ed e' un dict, False altrimenti.
        """
        entry = self._data.get(key)
        if entry is None or not isinstance(entry.value, dict):
            return False
        entry.value = {**entry.value, **fields}
        return True

    def clear(self) -> int:
        """Svuota tutta la cache. Ritorna il numero di entry rimosse."""
        n = len(self._data)
        self._data.clear()
        return n

    async def persist_now(self) -> None:
        await self._persist()

    async def _persist(self) -> None:
        async with self._write_lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                k: {"value": e.value, "fetched_at": e.fetched_at, "ttl_seconds": e.ttl_seconds}
                for k, e in self._data.items()
            }
            await asyncio.to_thread(self._atomic_write, payload)

    def _atomic_write(self, payload: dict) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".cache.", dir=self._path.parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def snapshot(self) -> dict[str, dict]:
        """Per /admin/cache: tutto lo stato corrente con eta' relativa."""
        now = time.time()
        out: dict[str, dict] = {}
        for k, e in self._data.items():
            age = now - e.fetched_at
            out[k] = {
                "value": e.value,
                "fetched_at": e.fetched_at,
                "age_seconds": round(age, 1),
                "ttl_seconds": e.ttl_seconds,
                "expired": age >= e.ttl_seconds,
            }
        return out
