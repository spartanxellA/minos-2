"""Carga desde la terminal del servidor los archivos de listas de la versión anterior de minOS (lirXXXddmmaaaa.csv).

    docker compose run --rm -v /root/listas:/listas migrate python -m minos.watchlists.load /listas --revisar
    docker compose run --rm -v /root/listas:/listas migrate python -m minos.watchlists.load /listas

Cada archivo entra como una lista propia, igual que si se subiera desde el panel de listas: se reemplaza la lista
completa (modo full) y queda registro de la carga y en la bitácora. Si la lista ya se había cargado antes con un
archivo de la misma lista (por ejemplo lirppe27102026.csv), se reemplaza esa lista y conserva su nombre.

Las listas que minOS ya descarga sola de la fuente oficial (OFAC, ONU, UE, Reino Unido, SAT, BID, FBI, Australia,
lista consolidada de EE. UU.) se saltan, porque tendrían coincidencias repetidas y un archivo más viejo; --todas las
carga de todos modos. Con --revisar solo se leen los archivos y se muestra qué se cargaría.
"""
import argparse
import asyncio
import hashlib
import itertools
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from .. import audit, db
from ..config import WatchlistSettings, get_settings
from .sources import EntryKind, legacy_code, parse_custom_csv
from .sync import save_list

# Nombre y tipo con que entra cada lista (el tipo pesa en el índice de riesgo: una lista PEP pesa la mitad).
LEGACY_LISTS: dict[str, tuple[str, str]] = {
    "apa": ("EE. UU.: Patriot Act, sección 311", "sanctions"),
    "atf": ("ATF: más buscados (EE. UU.)", "other"),
    "bam": ("Banco Mundial: inhabilitados (archivo)", "debarment"),
    "bid": ("BID: sancionados (archivo)", "debarment"),
    "bis": ("BIS: listas de exportación de EE. UU. (archivo)", "sanctions"),
    "boe": ("Reino Unido: sanciones (archivo)", "sanctions"),
    "bsn": ("ISN: sanciones de no proliferación (archivo)", "sanctions"),
    "cia": ("CIA: jefes de Estado y miembros de gabinete", "pep"),
    "cor": ("Corredores públicos (México)", "vulnerable"),
    "dea": ("DEA: más buscados (EE. UU.)", "other"),
    "dfa": ("Australia DFAT: sanciones (archivo)", "sanctions"),
    "don": ("SAT: donatarias autorizadas", "vulnerable"),
    "dtc": ("DDTC: inhabilitados (archivo)", "sanctions"),
    "epa": ("EPA: prófugos (EE. UU.)", "other"),
    "eun": ("UE: sanciones (archivo)", "sanctions"),
    "fbi": ("FBI: más buscados (archivo)", "other"),
    "fps": ("Servidores públicos sancionados (México)", "debarment"),
    "fse": ("OFAC FSE: evasores de sanciones (archivo)", "sanctions"),
    "ice": ("ICE: más buscados (EE. UU.)", "other"),
    "itp": ("Interpol: notificaciones rojas", "other"),
    "kpn": ("OFAC Kingpin Act (archivo)", "sanctions"),
    "lmw": ("Policía de Londres: más buscados", "other"),
    "mem": ("Misiones extranjeras acreditadas en México", "pep"),
    "nor": ("Notarios públicos (México)", "vulnerable"),
    "not": ("Notarios públicos (México)", "vulnerable"),
    "ofc": ("OFAC (archivo)", "sanctions"),
    "onu": ("ONU: Consejo de Seguridad (archivo)", "sanctions"),
    "pap": ("Personas de alto perfil social", "pep"),
    "pcs": ("Proveedores y contratistas sancionados (SFP)", "debarment"),
    "pgj": ("Fiscalías estatales: más buscados (México)", "other"),
    "pgr": ("FGR (antes PGR): más buscados", "other"),
    "pis": ("Inspección Postal de EE. UU.: más buscados", "other"),
    "ppe": ("PEP nacionales", "pep"),
    "ppf": ("Funcionarios públicos que no son PEP", "pep"),
    "ppi": ("PEP internacionales", "pep"),
    "ppx": ("Ex PEP (más de un año fuera del cargo)", "pep"),
    "sat": ("SAT: artículo 69 (archivo)", "tax"),
    "satb": ("SAT: artículo 69-B (archivo)", "tax"),
    "ssi": ("OFAC SSI: sanciones sectoriales (archivo)", "sanctions"),
    "usm": ("US Marshals: más buscados", "other"),
}

# Listas que ya llegan solas de su fuente oficial: acrónimo → listas oficiales que la cubren.
AUTOMATIC: dict[str, tuple[str, ...]] = {
    "ofc": ("ofac-sdn",), "kpn": ("ofac-sdn",), "ssi": ("ofac-cons",), "fse": ("ofac-cons",),
    "onu": ("un-sc",), "eun": ("eu-fsf",), "boe": ("uk-fcdo",), "satb": ("sat-69b",), "sat": ("sat-69",),
    "bid": ("iadb",), "fbi": ("fbi-wanted",), "dfa": ("au-dfat",), "bis": ("us-csl",), "dtc": ("us-csl",),
    "bsn": ("us-csl",), "bam": ("worldbank",),
}

FILE_DATE = re.compile(r"(\d{2})(\d{2})(\d{4})(?:\.[a-z]+)?$", re.IGNORECASE)
TERMINAL = {"via": "terminal del servidor (python -m minos.watchlists.load)"}


def covered_by(code: str, settings: WatchlistSettings) -> list[str]:
    """Listas oficiales activas que ya traen esta lista (el Banco Mundial solo cuenta si tiene su llave)."""
    return [s for s in AUTOMATIC.get(code, ()) if s in settings.sources
            and (s != "worldbank" or settings.worldbank_api_key)]


def pick_files(paths: list[Path]) -> dict[str, Path]:
    """El archivo más reciente de cada lista (por la fecha ddmmaaaa del nombre)."""
    def date(p: Path) -> str:
        m = FILE_DATE.search(p.name)
        return f"{m.group(3)}{m.group(2)}{m.group(1)}" if m else ""

    found: dict[str, Path] = {}
    for p in sorted(paths, key=date):
        code = legacy_code(p.name)
        if code:
            found[code] = p
    return found


async def existing_list(database: db.Database, code: str) -> tuple[str, str, str] | None:
    """(slug, nombre, tipo) de la lista propia que se cargó antes con un archivo de esta lista, si hay."""
    async with database.session() as session:
        uploads = await session.scalars(
            select(db.WatchlistUpload).where(db.WatchlistUpload.file_name.ilike(f"lir{code}%"))
            .order_by(db.WatchlistUpload.at.desc()))
        for upload in uploads:
            if legacy_code(upload.file_name) != code:
                continue
            row = await session.get(db.WatchlistSource, upload.source)
            if row is not None and row.custom:
                return row.slug, row.name, row.category
    return None


async def main(argv: list[str] | None = None) -> None:
    from .api import custom_slug  # la API trae FastAPI; solo se importa al correr el comando

    parser = argparse.ArgumentParser(prog="python -m minos.watchlists.load",
                                     description="Carga los archivos lirXXXddmmaaaa.csv de la versión anterior")
    parser.add_argument("paths", nargs="+", type=Path, help="archivos o carpetas")
    parser.add_argument("--todas", action="store_true", help="carga también las listas que ya llegan solas")
    parser.add_argument("--revisar", action="store_true", help="solo lee los archivos; no cambia nada")
    args = parser.parse_args(argv)

    # También en subcarpetas: "scp -r carpeta servidor:/root/listas" deja los archivos en /root/listas/carpeta si
    # /root/listas ya existía.
    paths = [f for p in args.paths for f in (sorted(p.rglob("*")) if p.is_dir() else [p]) if f.is_file()]
    if not paths:
        sys.exit(f"No hay archivos en {', '.join(map(str, args.paths))}; revisa la carpeta montada con -v.")
    files = pick_files(paths)
    unknown = [p.name for p in paths if not legacy_code(p.name)]
    if unknown:
        print(f"Se ignoran {len(unknown)} archivos que no son de listas conocidas: {', '.join(unknown)}")
    if not files:
        sys.exit("No hay archivos lirXXXddmmaaaa.csv que cargar.")

    settings = get_settings()
    database = db.Database(settings.database_url)
    failed = 0
    try:
        for code, path in sorted(files.items()):
            name, category = LEGACY_LISTS.get(code, (f"Lista {code.upper()}", "other"))
            official = covered_by(code, settings.watchlists)
            if official and not args.todas:
                print(f"- {path.name}: se salta, ya llega sola de la fuente oficial ({', '.join(official)}).")
                continue
            current = await existing_list(database, code)
            if current:
                slug, name, category = current
            else:
                slug = custom_slug(name)
            data = path.read_bytes()
            # Se leen por partes (la lista PEP nacional pasa de 600 mil registros); la primera fila se lee antes de
            # tocar la base para que un archivo ilegible no borre la lista que ya existe.
            records = (replace(r, kind=EntryKind.PERSON) if category == "pep" and r.kind == EntryKind.OTHER else r
                       for r in parse_custom_csv(data, slug, path.name))
            try:
                first = next(records, None)
            except ValueError as ex:
                print(f"✗ {path.name}: {ex}")
                failed += 1
                continue
            if first is None:
                print(f"✗ {path.name}: no tiene filas con nombre.")
                failed += 1
                continue
            records = itertools.chain([first], records)
            if args.revisar:
                verb = "reemplazaría" if current else "crearía"
                print(f"· {path.name}: {sum(1 for _ in records)} registros; {verb} «{name}» ({category}).")
                continue
            counts, upload_id = await save_list(database, slug, records, hashlib.sha256(data).hexdigest(),
                                                datetime.now(UTC), name=name, category=category,
                                                uploaded_by=audit.SYSTEM.email, mode="full", file_name=path.name)
            async with database.session() as session:
                audit.record(session, None, "watchlist.uploaded", audit.SYSTEM, entity_type="watchlist",
                             entity_id=slug, entity_label=name,
                             detail={**TERMINAL, "category": category, "mode": "full", "file": path.name,
                                     "uploadId": upload_id, "rows": counts.rows, "entries": counts.entries,
                                     "added": counts.added, "changed": counts.changed, "removed": counts.removed})
                await session.commit()
            print(f"✓ {path.name} → «{name}»: {counts.entries} registros ({counts.added} nuevos, "
                  f"{counts.changed} cambiados, {counts.removed} retirados).")
    finally:
        await database.dispose()
    if failed:
        sys.exit(f"{failed} archivos no se pudieron cargar.")


if __name__ == "__main__":
    asyncio.run(main())
