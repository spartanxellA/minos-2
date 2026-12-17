"""Verificación diaria de las fuentes de las listas oficiales y defensa contra descargas incompletas."""
import asyncio
from datetime import UTC, datetime, timedelta

import httpx

from minos import db
from minos.bus import MemoryBus
from minos.config import NotificationSettings, WatchlistSettings
from minos.notifications import Channel, Notifier
from minos.watchlists import WatchlistHealth, WatchlistSync
from minos.watchlists.sources import OFFICIAL_SOURCES
from test_watchlists import OFAC_XML, database  # noqa: F401  (fixture)

UN_URL = OFFICIAL_SOURCES["un-sc"].url
UN_INFO = OFFICIAL_SOURCES["un-sc"].info_url


class Collect(Channel):
    name = "prueba"

    def __init__(self) -> None:
        self.sent = []

    @property
    def is_configured(self) -> bool:
        return True

    async def send(self, notice) -> None:
        self.sent.append(notice)


def run(coro):
    return asyncio.run(coro)


def _health(database, http, channel=None, **settings):
    s = WatchlistSettings(sources=settings.pop("sources", ["un-sc"]), **settings)
    notifier = Notifier([channel or Collect()], NotificationSettings())
    sync = WatchlistSync(database, MemoryBus(), http, s)
    return WatchlistHealth(database, MemoryBus(), http, s, notifier, sync), sync, notifier


def _responder(routes: dict):
    def handler(request: httpx.Request):
        status, body, headers = routes.get(str(request.url), (404, b"", {}))
        return httpx.Response(status, content=body, headers=headers)
    return handler


async def _seed(database, slug="un-sc", **values):
    async with database.session() as s:
        now = datetime.now(UTC)
        s.add(db.WatchlistSource(slug=slug, name=slug, category="sanctions", custom=False, entry_count=10,
                                 last_checked_at=now, last_changed_at=now, **values))
        await s.commit()


def test_healthy_source_reports_ok(database):
    routes = {UN_URL: (200, b"<?xml version='1.0'?><CONSOLIDATED_LIST/>", {}), UN_INFO: (200, b"<html></html>", {})}

    async def scenario():
        await _seed(database)
        async with httpx.AsyncClient(transport=httpx.MockTransport(_responder(routes))) as http:
            health, _, notifier = _health(database, http)
            [result] = await health.check_all()
            await notifier.drain()
        async with database.session() as s:
            return result, await s.get(db.WatchlistSource, "un-sc")

    result, row = run(scenario())
    assert result.problems == [] and row.health_status == "ok" and row.health_checked_at is not None


def test_moved_or_broken_sources_are_reported_and_notified(database):
    channel = Collect()
    cases = {
        "404": {UN_URL: (404, b"", {})},
        "pagina web": {UN_URL: (302, b"", {"location": "https://portal.example/inicio"}),
                       "https://portal.example/inicio": (200, b"<!DOCTYPE html><html><body>Nuevo sitio</body></html>", {})},
        "formato": {UN_URL: (200, b'{"error": "mantenimiento"}', {})},
    }
    found = {}

    async def scenario():
        await _seed(database)
        for name, routes in cases.items():
            routes = routes | {UN_INFO: (200, b"ok", {})}
            async with httpx.AsyncClient(transport=httpx.MockTransport(_responder(routes))) as http:
                health, _, notifier = _health(database, http, channel)
                [result] = await health.check_all()
                await notifier.drain()
            found[name] = result.problems
        async with database.session() as s:
            return await s.get(db.WatchlistSource, "un-sc")

    row = run(scenario())
    assert "responde 404" in found["404"][0]
    assert "página web de portal.example" in found["pagina web"][0]
    assert "formato esperado" in found["formato"][0]
    assert row.health_status == "problema" and "formato esperado" in row.health_detail
    assert len(channel.sent) == 3 and "ONU" in channel.sent[0].message and "Listas negras" in channel.sent[0].subject


def test_storage_redirect_is_fine_and_dead_info_page_is_reported(database):
    # Muchas autoridades redirigen a un almacenamiento (S3, Azure): eso no es un problema.
    routes = {UN_URL: (302, b"", {"location": "https://bucket.s3.amazonaws.com/consolidated.xml?sig=1"}),
              "https://bucket.s3.amazonaws.com/consolidated.xml?sig=1": (200, b"<CONSOLIDATED_LIST/>", {}),
              UN_INFO: (404, b"", {})}

    async def scenario():
        await _seed(database)
        async with httpx.AsyncClient(transport=httpx.MockTransport(_responder(routes))) as http:
            health, _, _ = _health(database, http)
            [result] = await health.check_all(notify=False)
        return result

    [problem] = run(scenario()).problems
    assert "página de la fuente responde 404" in problem


def test_state_problems():
    health, _, _ = _health(None, None)
    source, now = OFFICIAL_SOURCES["un-sc"], datetime.now(UTC)
    assert health.state_problems(source, None, now, now, 10, now=now) == []
    assert "nunca" in health.state_problems(source, None, None, None, 0, now=now)[0]
    assert "falló: HTTPStatusError" in health.state_problems(source, "HTTPStatusError: 500", now, now, 10, now=now)[0]
    late = health.state_problems(source, None, now - timedelta(days=3), now - timedelta(days=3), 10, now=now)
    assert "workers" in late[0]
    # Una dirección vieja puede seguir sirviendo un listado congelado: el archivo no cambia en meses.
    frozen = health.state_problems(source, None, now, now - timedelta(days=90), 10, now=now)
    assert "no ha cambiado en 90 días" in frozen[0]


def test_is_due_once_a_day(database):
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_responder({}))) as http:
            health, _, _ = _health(database, http)
            first = await health._due()
            await health.check_all(notify=False)
            return first, await health._due()

    assert run(scenario()) == (True, False)


def test_sync_rejects_a_download_that_loses_most_records(database):
    many = OFAC_XML.replace(b"</sdnList>", b"".join(
        f"<sdnEntry><uid>{i}</uid><lastName>EMPRESA {i}</lastName><sdnType>Entity</sdnType></sdnEntry>".encode()
        for i in range(100, 110)) + b"</sdnList>")
    files = {"sdn": many}

    async def scenario():
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=files["sdn"]))
        async with httpx.AsyncClient(transport=transport) as http:
            sync = WatchlistSync(database, MemoryBus(), http, WatchlistSettings(sources=["ofac-sdn"]))
            await sync.refresh(OFFICIAL_SOURCES["ofac-sdn"])
            files["sdn"] = OFAC_XML  # de 12 registros a 2: probable cambio de formato
            await sync.refresh(OFFICIAL_SOURCES["ofac-sdn"])
        async with database.session() as s:
            return await s.get(db.WatchlistSource, "ofac-sdn")

    row = run(scenario())
    assert row.entry_count == 12 and "trajo 2 registros y había 12" in row.last_error


def test_a_passing_500_is_retried_and_not_reported(database, monkeypatch):
    # El servidor de la UE contesta 500 a ratos aunque el archivo siga en su lugar: no es una lista mudada.
    import minos.watchlists.sync as sync_module
    monkeypatch.setattr(sync_module, "RETRY_DELAYS", (0.0, 0.0))
    calls = {UN_URL: 0}

    def handler(request: httpx.Request):
        if str(request.url) == UN_URL:
            calls[UN_URL] += 1
            return httpx.Response(500 if calls[UN_URL] == 1 else 200, content=b"<CONSOLIDATED_LIST/>")
        return httpx.Response(200, content=b"ok")

    async def scenario():
        await _seed(database)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            health, _, _ = _health(database, http)
            [result] = await health.check_all(notify=False)
        return result

    assert run(scenario()).problems == [] and calls[UN_URL] == 2


def test_a_500_that_persists_is_still_reported(database, monkeypatch):
    import minos.watchlists.sync as sync_module
    monkeypatch.setattr(sync_module, "RETRY_DELAYS", (0.0, 0.0))
    routes = {UN_URL: (500, b"", {}), UN_INFO: (200, b"ok", {})}

    async def scenario():
        await _seed(database)
        async with httpx.AsyncClient(transport=httpx.MockTransport(_responder(routes))) as http:
            health, _, _ = _health(database, http)
            [result] = await health.check_all(notify=False)
        return result

    [problem] = run(scenario()).problems
    assert "responde 500" in problem


def test_sync_retries_a_passing_500(database, monkeypatch):
    import minos.watchlists.sync as sync_module
    monkeypatch.setattr(sync_module, "RETRY_DELAYS", (0.0, 0.0))
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url)
        return httpx.Response(500) if len(calls) == 1 else httpx.Response(200, content=OFAC_XML)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            sync = WatchlistSync(database, MemoryBus(), http, WatchlistSettings(sources=["ofac-sdn"]))
            await sync.refresh(OFFICIAL_SOURCES["ofac-sdn"])
        async with database.session() as s:
            return await s.get(db.WatchlistSource, "ofac-sdn")

    row = run(scenario())
    assert row.last_error is None and row.entry_count == 2 and len(calls) == 2
