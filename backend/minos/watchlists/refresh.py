"""Descarga ahora una o varias listas oficiales sin esperar a su turno (cada 24 h, OFAC cada 6 h).

En el servidor:
    minos run --rm migrate python -m minos.watchlists.refresh eu-fsf
Sin nombres descarga todas las listas oficiales activas.
"""
import argparse
import asyncio
import sys

from .. import db
from ..bus import MemoryBus
from ..config import get_settings
from ..connectors import new_http_client
from .sync import WatchlistSync


async def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m minos.watchlists.refresh", description=__doc__.split("\n")[0])
    parser.add_argument("slugs", nargs="*", help="listas a descargar (p. ej. eu-fsf); sin nombres, todas")
    args = parser.parse_args()
    settings = get_settings()
    database = db.Database(settings.database_url)
    http = new_http_client()
    failed = 0
    try:
        sync = WatchlistSync(database, MemoryBus(), http, settings.watchlists)
        sources = {s.slug: s for s in sync.sources}
        unknown = [s for s in args.slugs if s not in sources]
        if unknown:
            sys.exit(f"Listas desconocidas o desactivadas: {', '.join(unknown)}. Activas: {', '.join(sources)}.")
        for slug in args.slugs or list(sources):
            source = sources[slug]
            print(f"· {source.name}: descargando…", flush=True)
            await sync.refresh(source)
            async with database.session() as session:
                row = await session.get(db.WatchlistSource, slug)
            if row.last_error:
                failed += 1
                print(f"✗ {source.name}: {row.last_error}")
            else:
                print(f"✓ {source.name}: {row.entry_count} registros.")
    finally:
        await http.aclose()
        await database.dispose()
    if failed:
        sys.exit(f"{failed} listas no se pudieron descargar.")


if __name__ == "__main__":
    asyncio.run(main())
