"""Archivos de listas de la versión anterior de minOS (lirXXXddmmaaaa.csv, sin encabezado)."""
import asyncio

from sqlalchemy import select

from minos import db
from minos.config import Settings, WatchlistSettings
from minos.watchlists import load
from minos.watchlists.sources import EntryKind, legacy_code, parse_custom_csv
from test_watchlists import database  # noqa: F401  (fixture)

USM = (b'"RAYMOND ABBOTT","RAYMOND ABBOTT BAERGA","ESCAPE FROM CUSTODY","US","1"\n'
       b'"RAYMOND ABBOTT","ROBO COP","ESCAPE FROM CUSTODY","US","1"\n'
       b'"ANA RUIZ","","FRAUD","MX","0"\n')
PPE = (b'"JUAN PEREZ LOPEZ","DIRECTOR GENERAL","SECRETARIA DE ECONOMIA","10/07/1972","PELJ720710AB1","1"\n'
       b'"MARIA DIAZ","SENADORA","SENADO","00/00/0000","","0"\n')
SAT = b'"Y & Y MEXICO SA DE CV","&ME060209E41","M","CANCELADOS","1"\n'


def test_legacy_code():
    assert legacy_code("lirppe18112026.csv") == "ppe"
    assert legacy_code("/listas/LIRSATB18112026.CSV") == "satb"
    assert legacy_code("lirxyz18112026.csv") is None and legacy_code("pep.csv") is None and legacy_code(None) is None


def test_alias_rows_are_one_person():
    abbott, ruiz = parse_custom_csv(USM, "x", "lirusm18112026.csv")
    assert abbott.name == "RAYMOND ABBOTT" and abbott.aliases == ["RAYMOND ABBOTT BAERGA", "ROBO COP"]
    assert abbott.programs == ["ESCAPE FROM CUSTODY"] and abbott.nationalities == ["US"] and abbott.status == "Activo"
    assert ruiz.aliases == [] and ruiz.status == "Inactivo"


def test_layout_comes_from_the_file_name():
    juan, maria = parse_custom_csv(PPE, "x", "lirppe18112026.csv")
    assert juan.birth_dates == ["10/07/1972"] and juan.identifiers == ["PELJ720710AB1"]
    assert juan.programs == ["DIRECTOR GENERAL (SECRETARIA DE ECONOMIA)"] and juan.kind == EntryKind.PERSON
    assert maria.birth_dates == [] and maria.status == "Inactivo"
    [sat] = parse_custom_csv(SAT, "x", "lirsat18112026.csv")
    assert sat.kind == EntryKind.ORGANIZATION and sat.identifiers == ["&ME060209E41"] and sat.programs == ["CANCELADOS"]


def test_a_file_with_header_is_read_by_its_header():
    [r] = parse_custom_csv(b"nombre,cargo\nANA RUIZ,SENADORA\n", "x", "lirppe18112026.csv")
    assert r.name == "ANA RUIZ" and r.programs == ["SENADORA"]


def test_pick_files_keeps_the_newest(tmp_path):
    for name in ("lirppe27102026.csv", "lirppe18112026.csv", "lirppe01012025.csv", "notas.txt"):
        (tmp_path / name).write_bytes(b"x")
    assert load.pick_files(sorted(tmp_path.iterdir())) == {"ppe": tmp_path / "lirppe18112026.csv"}


def test_covered_by():
    s = WatchlistSettings()
    assert load.covered_by("ofc", s) == ["ofac-sdn"] and load.covered_by("ppe", s) == []
    assert load.covered_by("bam", s) == []  # sin llave del Banco Mundial su lista oficial no corre
    assert load.covered_by("bam", WatchlistSettings(worldbank_api_key="k")) == ["worldbank"]


def test_loader_creates_and_replaces_lists(database, tmp_path, monkeypatch, capsys):
    url = str(database.engine.url)
    folder = tmp_path / "listas" / "listas-anteriores"  # una subcarpeta también sirve
    folder.mkdir(parents=True)
    (folder / "lirusm18112026.csv").write_bytes(USM)
    (folder / "lirofc18112026.csv").write_bytes(b'"X","","","","","","CU","","CUBA","1",""\n')
    monkeypatch.setattr(load, "get_settings", lambda: Settings(database_url=url))
    monkeypatch.setattr(load.db, "Database", lambda _url: database)

    asyncio.run(load.main([str(folder.parent), "--revisar"]))
    assert "2 registros; crearía «US Marshals: más buscados»" in capsys.readouterr().out

    asyncio.run(load.main([str(folder)]))
    out = capsys.readouterr().out
    assert "lirofc18112026.csv: se salta" in out and "✓ lirusm18112026.csv" in out

    async def rows():
        async with database.session() as s:
            return (await s.scalars(select(db.WatchlistSource).where(db.WatchlistSource.custom.is_(True)))).all()

    [usm] = asyncio.run(rows())
    assert usm.entry_count == 2 and usm.category == "other"

    # Una carga posterior de la misma lista reemplaza la que ya existe aunque se haya renombrado.
    async def rename():
        async with database.session() as s:
            (await s.get(db.WatchlistSource, usm.slug)).name = "Marshals"
            await s.commit()
    asyncio.run(rename())
    (folder / "lirusm18112026.csv").unlink()
    (folder / "lirusm19112026.csv").write_bytes(USM.splitlines(keepends=True)[-1])
    asyncio.run(load.main([str(folder)]))
    [again] = asyncio.run(rows())
    assert again.slug == usm.slug and again.name == "Marshals" and again.entry_count == 1


def test_vulnerable_activity_lists_weigh_less():
    from minos.domain.risk import WatchlistHit, watchlist_adjust
    assert load.LEGACY_LISTS["nor"][1] == load.LEGACY_LISTS["cor"][1] == load.LEGACY_LISTS["don"][1] == "vulnerable"
    assert watchlist_adjust(20, [WatchlistHit("vulnerable")]) < watchlist_adjust(20, [WatchlistHit("pep")])
