"""Tetto alle richieste HTTP verso Vaillant (app/upstream_guard.py)."""
from __future__ import annotations

import aiohttp
import pytest

import app.upstream_guard as ug
from app.upstream_guard import UpstreamGuard, VaillantRateCapped


@pytest.fixture(autouse=True)
def _reset_guard():
    old = ug.guard.max_requests
    ug.guard.reset()
    yield
    ug.guard.max_requests = old
    ug.guard.reset()


def test_tetto_e_finestra_mobile(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ug.time, "monotonic", lambda: now[0])
    g = UpstreamGuard(max_requests_per_hour=3)
    for _ in range(3):
        g.acquire()
        now[0] += 10
    with pytest.raises(VaillantRateCapped) as exc:
        g.acquire()
    assert exc.value.used == 3 and exc.value.cap == 3
    assert 3500 < exc.value.retry_in_s <= 3600
    # passata un'ora dalla prima richiesta, si libera un posto
    now[0] = 1000.0 + 3600
    g.acquire()
    assert g.requests_last_hour() == 3


def test_zero_vuol_dire_senza_tetto():
    g = UpstreamGuard(max_requests_per_hour=0)
    for _ in range(1000):
        g.acquire()


def test_aggancio_a_mypyllant_presente():
    """Se myPyllant cambia e il punto d'aggancio sparisce, questo test fallisce."""
    assert ug.install() is True
    assert ug.is_installed() is True
    assert ug.install() is True  # idempotente


async def test_oltre_il_tetto_la_richiesta_non_parte():
    from myPyllant.http_client import CountingClientSession

    ug.install()
    ug.guard.max_requests = 1
    session = CountingClientSession()
    try:
        # la prima passa il tetto e prova davvero (porta chiusa: errore di rete)
        with pytest.raises(aiohttp.ClientError):
            await session.get("http://127.0.0.1:9/")
        # la seconda viene fermata prima di toccare la rete
        with pytest.raises(VaillantRateCapped):
            await session.get("http://127.0.0.1:9/")
        assert ug.guard.requests_last_hour() == 1
    finally:
        await session.close()


def test_admin_upstream(client):
    r = client.get("/admin/upstream")
    assert r.status_code == 200
    body = r.json()
    assert body["guard_installed"] is True
    assert body["max_requests_per_hour"] == 120
    assert "requests_last_hour" in body
