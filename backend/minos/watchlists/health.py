"""Verificación diaria de las fuentes de las listas oficiales.

La descarga normal ya deja su error en el panel, pero no avisa a nadie y no nota que una autoridad mudó su archivo a
otra dirección mientras la vieja siga respondiendo algo. Una vez al día, por cada lista activa, se revisa:

- que la dirección de descarga responda y entregue un archivo con el formato esperado, no una página web (lo que
  pasa cuando la autoridad muda el archivo y la dirección vieja lleva a su portal);
- que la página pública de la fuente siga existiendo (si desaparece, la autoridad suele haber reorganizado su sitio);
- que la última descarga haya funcionado y que la lista se haya revisado a tiempo (si no, el worker está detenido);
- que el archivo haya cambiado en los últimos meses: una dirección vieja puede seguir sirviendo un listado congelado
  (le pasó al SAT 69-B en 2026).

Se pide solo el principio de cada archivo. El resultado queda en el panel de listas y, si algo falla, se avisa por los
canales de avisos (correo, webhook, WhatsApp).
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from .. import db
from ..bus import Bus
from ..config import WatchlistSettings
from ..connectors.base import redact_secrets
from ..notifications import Notifier, SourceNotice
from .sources import OfficialSource
from .sync import WatchlistSync, with_retries

log = logging.getLogger(__name__)

TICK_SECONDS = 600
PROBE_BYTES = 2048
PROBE_TIMEOUT = 60.0
HEALTH_OK, HEALTH_PROBLEM = "ok", "problema"


@dataclass
class SourceHealth:
    slug: str
    name: str
    problems: list[str]

    @property
    def status(self) -> str:
        return HEALTH_PROBLEM if self.problems else HEALTH_OK


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def looks_like_html(head: bytes) -> bool:
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return text.startswith((b"<!doctype html", b"<html")) or b"<html" in text[:300]


class WatchlistHealth:
    def __init__(self, database: db.Database, bus: Bus, http: httpx.AsyncClient, settings: WatchlistSettings,
                 notifier: Notifier, sync: WatchlistSync) -> None:
        self._db = database
        self._bus = bus
        self._http = http
        self._s = settings
        self._notifier = notifier
        self._sync = sync

    async def run(self) -> None:
        while True:
            try:
                if await self._due() and await self._bus.try_lock("watchlist:health", 3600):
                    try:
                        await self.check_all()
                    finally:
                        await self._bus.release("watchlist:health")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Fallo al verificar las fuentes de las listas negras")
            await asyncio.sleep(TICK_SECONDS)

    async def _due(self) -> bool:
        slugs = [s.slug for s in self._sync.sources]
        if not slugs:
            return False
        async with self._db.session() as session:
            rows = {r.slug: r for r in await session.scalars(
                select(db.WatchlistSource).where(db.WatchlistSource.slug.in_(slugs)))}
        now = datetime.now(UTC)
        return any(rows.get(s) is None or rows[s].health_checked_at is None
                   or now - rows[s].health_checked_at >= self._s.health_every for s in slugs)

    async def check_all(self, *, notify: bool = True) -> list[SourceHealth]:
        """Revisa todas las listas activas, guarda el resultado y avisa si alguna tiene problemas."""
        now = datetime.now(UTC)
        results = []
        for source in self._sync.sources:
            async with self._db.session() as session:
                row = await session.get(db.WatchlistSource, source.slug)
                state = (row.last_error, row.last_checked_at, row.last_changed_at, row.entry_count) if row \
                    else (None, None, None, 0)
            problems = self.state_problems(source, *state, now=now) + await self.probe(source)
            results.append(SourceHealth(source.slug, source.name, problems))
            async with self._db.session() as session:
                row = await session.get(db.WatchlistSource, source.slug)
                if row is None:
                    row = db.WatchlistSource(slug=source.slug, name=source.name, category=source.category,
                                             custom=False, entry_count=0)
                    session.add(row)
                row.health_status = HEALTH_PROBLEM if problems else HEALTH_OK
                row.health_detail = "\n".join(problems)[:4000] or None
                row.health_checked_at = now
                await session.commit()
        bad = [r for r in results if r.problems]
        log.info("Verificación de listas: %d revisadas, %d con problemas%s", len(results), len(bad),
                 "".join(f"\n  {r.slug}: {'; '.join(r.problems)}" for r in bad))
        if bad and notify:
            self._notifier.dispatch([self.notice(bad, now)])
        return results

    def notice(self, bad: list[SourceHealth], now: datetime) -> SourceNotice:
        lines = [f"• {r.name}: {' '.join(r.problems)}" for r in bad]
        title = f"{len(bad)} lista{'s' if len(bad) > 1 else ''} con problemas en su fuente"
        return SourceNotice(at=now, kind="watchlists.health", title=title, message="\n".join(lines),
                            dashboard_url=self._notifier.home_link)

    def state_problems(self, source: OfficialSource, last_error: str | None, last_checked_at: datetime | None,
                       last_changed_at: datetime | None, entry_count: int, *, now: datetime) -> list[str]:
        problems = []
        if last_error:
            problems.append(f"La última descarga falló: {last_error}")
        late = source.refresh_every * 2 + self._s.retry_after
        if last_checked_at is None:
            problems.append("Todavía no se ha descargado nunca.")
        elif now - last_checked_at > late:
            hours = int((now - last_checked_at) / timedelta(hours=1))
            problems.append(f"No se ha revisado en {hours} h; ¿está corriendo el proceso de workers?")
        elif not entry_count and not last_error:
            problems.append("La lista no tiene registros.")
        if last_changed_at is not None and now - last_changed_at > source.stale_after:
            days = (now - last_changed_at).days
            problems.append(f"El archivo no ha cambiado en {days} días; puede que la fuente haya dejado de "
                            "actualizarse o se haya mudado.")
        return problems

    async def probe(self, source: OfficialSource) -> list[str]:
        """Pide el principio del archivo de descarga y la página pública de la fuente."""
        url = self._s.urls.get(source.slug, source.url) + source.probe_suffix
        headers = {k: v.format(worldbank_api_key=self._s.worldbank_api_key) for k, v in source.headers}
        problems = []
        try:
            status, final, head = await self._get_head(url, headers)
            if status >= 400:
                problems.append(f"La dirección de descarga responde {status}; puede que la lista se haya mudado "
                                f"({url}).")
            elif looks_like_html(head):
                # Cuando una autoridad muda su archivo, la dirección vieja suele llevar a una página de su sitio.
                # Redirigir a un almacenamiento de archivos (S3, Azure) es normal y no cuenta como problema.
                if _host(final) != _host(url):
                    problems.append(f"La dirección de descarga lleva a una página web de {_host(final)} en lugar del "
                                    "archivo de la lista; puede que la lista se haya mudado.")
                else:
                    problems.append("La dirección de descarga entrega una página web en lugar del archivo de la "
                                    "lista; puede que la lista se haya mudado.")
            elif source.starts_with and not head.lstrip(b"\xef\xbb\xbf \t\r\n").lower().startswith(
                    tuple(s.encode() for s in source.starts_with)):
                problems.append("El archivo de descarga no tiene el formato esperado.")
        except httpx.HTTPError as ex:
            problems.append(f"La dirección de descarga no responde ({type(ex).__name__}).")
        if source.info_url:
            try:
                status, _, _ = await self._get_head(source.info_url, {})
                if status >= 400 and status not in (401, 403, 429):
                    problems.append(f"La página de la fuente responde {status}; la autoridad pudo reorganizar su "
                                    "sitio.")
            except httpx.HTTPError:
                # Algunos sitios de gobierno rechazan visitas automáticas a sus páginas; lo que importa es el archivo.
                pass
        return [redact_secrets(p) for p in problems]

    async def _get_head(self, url: str, headers: dict) -> tuple[int, str, bytes]:
        # Un 500 suelto no significa que la lista se mudó (el servidor de la UE lo hace a ratos): se reintenta.
        return await with_retries(lambda: self._get_head_once(url, headers))

    async def _get_head_once(self, url: str, headers: dict) -> tuple[int, str, bytes]:
        async with self._http.stream("GET", url, headers=headers, follow_redirects=True,
                                     timeout=PROBE_TIMEOUT) as response:
            head = b""
            if response.status_code < 400:
                async for chunk in response.aiter_bytes():
                    head += chunk
                    if len(head) >= PROBE_BYTES:
                        break
            return response.status_code, str(response.url), head[:PROBE_BYTES]
