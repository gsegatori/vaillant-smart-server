"""Test della pausa dopo login fallito nel VaillantClient (MyPyllantAPI finto, niente rete)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

import app.client as client_mod
from app.client import VaillantClient, VaillantLoginBackoff


class _FakeSession:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakeSystem:
    water_pressure = 1.7
    zones = []


class _FakeAPI:
    """Sostituto di MyPyllantAPI: il login fallisce finche' fail_login e' True."""

    fail_login = True
    instances: list["_FakeAPI"] = []

    def __init__(self, *args, **kwargs):
        self.aiohttp_session = _FakeSession()
        self.oauth_session_expires = None
        self.login_calls = 0
        _FakeAPI.instances.append(self)

    async def login(self):
        self.login_calls += 1
        if _FakeAPI.fail_login:
            url = URL("https://identity.vaillant-group.com/auth/realms/x/login-actions/authenticate")
            raise aiohttp.ClientResponseError(
                request_info=aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url),
                history=(), status=403,
                message="Forbidden, response was: <!doctype html>" + "x" * 5000,
            )
        self.oauth_session_expires = datetime.now(UTC) + timedelta(hours=1)

    async def get_systems(self):
        yield _FakeSystem()


@pytest.fixture
def fake_api(monkeypatch):
    _FakeAPI.fail_login = True
    _FakeAPI.instances = []
    monkeypatch.setattr(client_mod, "MyPyllantAPI", _FakeAPI)
    # niente attese reali tra un retry e l'altro
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(client_mod.asyncio, "sleep", _no_sleep)
    return _FakeAPI


def _logins(fake) -> int:
    return sum(a.login_calls for a in fake.instances)


async def test_login_fallito_un_solo_tentativo_poi_pausa(fake_api):
    c = VaillantClient("u", "p", "vaillant", "italy", retries=3, login_backoff_base_s=60)

    # primo giro: il 403 del login viene ritentato da _with_retry, ma il
    # secondo tentativo trova la pausa attiva e non rifa' il login
    with pytest.raises(VaillantLoginBackoff):
        await c.get_water_pressure()
    assert _logins(fake_api) == 1

    # la sessione aiohttp del login fallito e' stata chiusa
    assert fake_api.instances[0].aiohttp_session.closed

    # altri poll durante la pausa: zero login
    for _ in range(10):
        with pytest.raises(VaillantLoginBackoff):
            await c.get_water_pressure()
    assert _logins(fake_api) == 1


async def test_pausa_raddoppia_e_ha_un_massimo(fake_api, monkeypatch):
    c = VaillantClient("u", "p", "vaillant", "italy", retries=1,
                       login_backoff_base_s=60, login_backoff_max_s=200)
    now = [1000.0]
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])

    pauses = []
    for _ in range(4):
        with pytest.raises(aiohttp.ClientResponseError):
            await c.get_water_pressure()
        pauses.append(c._login_blocked_until - now[0])
        now[0] = c._login_blocked_until + 1  # pausa scaduta

    assert pauses == [60, 120, 200, 200]
    # il messaggio salvato e' accorciato, non l'HTML intero
    assert len(c._login_last_error) < 400


async def test_login_riuscito_azzera_la_pausa(fake_api, monkeypatch):
    c = VaillantClient("u", "p", "vaillant", "italy", retries=1, login_backoff_base_s=60)
    now = [1000.0]
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])

    with pytest.raises(aiohttp.ClientResponseError):
        await c.get_water_pressure()
    assert c._login_failures == 1

    now[0] += 61
    fake_api.fail_login = False
    assert await c.get_water_pressure() == 1.7
    assert c._login_failures == 0
    assert c._login_blocked_until == 0.0


async def test_tetto_login_anche_se_riescono(fake_api, monkeypatch):
    """Un bug che facesse login riusciti a ripetizione viene fermato dal tetto/ora."""
    c = VaillantClient("u", "p", "vaillant", "italy", retries=1, max_logins_per_hour=4)
    now = [1000.0]
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])
    fake_api.fail_login = False

    # token gia' scaduto a ogni giro e refresh che fallisce -> re-login ogni volta
    orig_login = _FakeAPI.login

    async def login_scaduto(self):
        await orig_login(self)
        self.oauth_session_expires = datetime.now(UTC) - timedelta(seconds=1)

    monkeypatch.setattr(_FakeAPI, "login", login_scaduto)
    c.invalidate_system_cache()
    for _ in range(4):
        assert await c.get_water_pressure() == 1.7
        c.invalidate_system_cache()
        now[0] += 60
    assert _logins(fake_api) == 4

    with pytest.raises(VaillantLoginBackoff):
        await c.get_water_pressure()
    assert _logins(fake_api) == 4
    assert c.upstream_stats()["logins_last_hour"] == 4
