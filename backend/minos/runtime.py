"""Las piezas que comparten la API y el proceso de workers: base de datos, bus, conectores y pipeline."""
import asyncio
import contextlib
import logging
from dataclasses import dataclass, field

import httpx

from .analysis import NlpServiceAnalyzer
from .bus import Bus, create_bus
from .config import Settings
from .connectors import MentionConnector, build_connectors, new_http_client
from .db import Database
from .notifications import Notifier
from .pipeline import IngestionWorker, RiskEngine
from .pipeline.stream import JetstreamIngestion
from .watchlists import Screener, WatchlistHealth, WatchlistSync

log = logging.getLogger("minos")


@dataclass
class Runtime:
    settings: Settings
    db: Database
    bus: Bus
    http: httpx.AsyncClient
    connectors: list[MentionConnector]
    engine: RiskEngine
    ingestion: IngestionWorker
    notifier: Notifier
    watchlists: WatchlistSync
    screener: Screener
    health: WatchlistHealth
    _tasks: list[asyncio.Task] = field(default_factory=list)

    @classmethod
    async def start(cls, settings: Settings) -> "Runtime":
        database = Database(settings.database_url)
        if settings.create_schema:
            await database.create_schema()
        bus = create_bus(settings.redis_url)
        http = new_http_client()
        connectors = build_connectors(settings, http)
        notifier = Notifier.from_settings(settings.notifications, http)
        engine = RiskEngine(database, bus, settings.risk_engine, notifier)
        analyzer = NlpServiceAnalyzer(http, settings.nlp_url)
        ingestion = IngestionWorker(database, connectors, analyzer, bus, settings.ingestion)
        watchlists = WatchlistSync(database, bus, http, settings.watchlists)
        screener = Screener(database, bus, settings.watchlists, notifier, engine)
        health = WatchlistHealth(database, bus, http, settings.watchlists, notifier, watchlists)
        return cls(settings, database, bus, http, connectors, engine, ingestion, notifier, watchlists, screener, health)

    def spawn(self, coro, name: str) -> None:
        self._tasks.append(asyncio.create_task(coro, name=name))

    def start_workers(self) -> None:
        active = [c.source for c in self.connectors if c.is_configured]
        if self.settings.connectors.jetstream.enabled:
            active.append("bluesky en vivo (jetstream)")
        log.info("Workers en marcha. Conectores activos: %s", ", ".join(active) or "ninguno")
        log.info("Avisos de alertas por: %s", ", ".join(self.notifier.channels) or "solo el tablero")
        self.spawn(self.ingestion.run(), "ingestion")
        self.spawn(self.engine.run(), "risk-engine")
        if self.settings.watchlists.enabled:
            log.info("Listas negras: %s", ", ".join(s.slug for s in self.watchlists.sources) or "solo las propias")
            self.spawn(self.watchlists.run(), "watchlists")
            self.spawn(self.screener.run(), "screening")
            self.spawn(self.health.run(), "watchlist-health")
        jetstream = self.settings.connectors.jetstream
        if jetstream.enabled:
            stream = JetstreamIngestion(self.db, self.ingestion, self.bus, self.http, jetstream)
            self.spawn(stream.run(), "jetstream")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        await self.notifier.drain()
        await self.http.aclose()
        await self.bus.close()
        await self.db.dispose()
