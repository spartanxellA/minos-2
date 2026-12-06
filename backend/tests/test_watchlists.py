"""Listas negras: lectores de cada formato, descarga y carga, revisión de objetivos, decisiones y efecto en el riesgo."""
import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from minos import db
from minos.bus import MemoryBus
from minos.config import RiskEngineSettings, WatchlistSettings
from minos.domain.risk import SANCTIONS_FLOOR, WatchlistHit, watchlist_adjust
from minos.domain.screening import EntryKind, normalize_date
from minos.main import create_app
from minos.pipeline import RiskEngine
from minos.watchlists import Screener, WatchlistSync
from minos.watchlists.sources import (
    OFFICIAL_SOURCES, _bundle, fetch_fbi, fetch_sat_69, parse_csl, parse_custom_csv, parse_dfat, parse_eu, parse_fbi,
    parse_iadb, parse_ofac, parse_sat_69, parse_sat_69b, parse_uk, parse_un, parse_worldbank,
)
from test_auth import ADMIN, PASSWORD, app, login, settings  # noqa: F401  (fixtures)

OFAC_XML = b"""<?xml version="1.0" standalone="yes"?>
<sdnList xmlns="https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/XML">
  <publshInformation><Publish_Date>10/24/2026</Publish_Date></publshInformation>
  <sdnEntry>
    <uid>9001</uid><firstName>Juan</firstName><lastName>PEREZ GARCIA</lastName><sdnType>Individual</sdnType>
    <programList><program>SDNTK</program></programList>
    <idList>
      <id><uid>1</uid><idType>R.F.C.</idType><idNumber>PEGJ700503AB1</idNumber></id>
      <id><uid>2</uid><idType>Gender</idType><idNumber>Male</idNumber></id>
    </idList>
    <akaList>
      <aka><uid>3</uid><type>a.k.a.</type><category>strong</category><lastName>EL JUANCHO</lastName></aka>
      <aka><uid>4</uid><type>a.k.a.</type><category>weak</category><lastName>JUANITO</lastName></aka>
    </akaList>
    <dateOfBirthList><dateOfBirthItem><uid>5</uid><dateOfBirth>03 May 1970</dateOfBirth></dateOfBirthItem></dateOfBirthList>
    <nationalityList><nationality><uid>6</uid><country>Mexico</country></nationality></nationalityList>
  </sdnEntry>
  <sdnEntry>
    <uid>9002</uid><lastName>TRANSPORTES ILICITOS S.A. DE C.V.</lastName><sdnType>Entity</sdnType>
    <programList><program>SDNTK</program></programList>
  </sdnEntry>
</sdnList>"""

UN_XML = b"""<CONSOLIDATED_LIST><INDIVIDUALS><INDIVIDUAL>
  <DATAID>6908</DATAID><FIRST_NAME>AHMED</FIRST_NAME><SECOND_NAME>ALI</SECOND_NAME><UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
  <REFERENCE_NUMBER>QDi.001</REFERENCE_NUMBER><LISTED_ON>2001-01-25</LISTED_ON>
  <NATIONALITY><VALUE>Somalia</VALUE></NATIONALITY>
  <INDIVIDUAL_ALIAS><QUALITY>Good</QUALITY><ALIAS_NAME>Ahmad Aly; Ahmed Aly</ALIAS_NAME></INDIVIDUAL_ALIAS>
  <INDIVIDUAL_ALIAS><QUALITY>Low</QUALITY><ALIAS_NAME>Abu</ALIAS_NAME></INDIVIDUAL_ALIAS>
  <INDIVIDUAL_DATE_OF_BIRTH><YEAR>1965</YEAR></INDIVIDUAL_DATE_OF_BIRTH>
</INDIVIDUAL></INDIVIDUALS><ENTITIES><ENTITY>
  <DATAID>7001</DATAID><FIRST_NAME>AL-RASHID TRUST</FIRST_NAME><UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
  <ENTITY_ALIAS><QUALITY>a.k.a.</QUALITY><ALIAS_NAME>Al Rasheed Trust</ALIAS_NAME></ENTITY_ALIAS>
</ENTITY></ENTITIES></CONSOLIDATED_LIST>"""

EU_XML = b"""<export xmlns="http://eu.europa.ec/fpi/fsd/export">
  <sanctionEntity logicalId="13" euReferenceNumber="EU.27.28" designationDate="2022-02-28">
    <regulation programme="RUS"/>
    <subjectType code="person"/>
    <nameAlias wholeName="Ivan Ivanovich Petrov" strong="true"/>
    <nameAlias wholeName="&#1048;&#1074;&#1072;&#1085; &#1055;&#1077;&#1090;&#1088;&#1086;&#1074;" strong="true"/>
    <nameAlias wholeName="Vanya" strong="false"/>
    <citizenship countryIso2Code="RU"/>
    <birthdate birthdate="1960-02-01"/>
    <identification number="123456789"/>
  </sanctionEntity>
  <sanctionEntity logicalId="14"><subjectType code="enterprise"/><nameAlias wholeName="Gazprom Example JSC"/></sanctionEntity>
</export>"""

UK_XML = b"""<Designations><Designation>
  <UniqueID>RUS0001</UniqueID><IndividualEntityShip>Individual</IndividualEntityShip><RegimeName>Russia</RegimeName>
  <DateDesignated>15/03/2022</DateDesignated>
  <Names>
    <Name><Name1>Ivan</Name1><Name6>PETROV</Name6><NameType>Primary Name</NameType></Name>
    <Name><Name1>Ioann</Name1><Name6>PETROFF</Name6><NameType>Alias</NameType></Name>
  </Names>
  <IndividualDetails><Individual><DOBs><DOB>01/02/1960</DOB></DOBs>
    <Nationalities><Nationality>Russia</Nationality></Nationalities></Individual></IndividualDetails>
</Designation></Designations>"""

SAT_CSV = (
    "Información actualizada al 20 de octubre de 2026\n"
    "No,RFC,Nombre del Contribuyente,Situación del contribuyente\n"
    "1,AAA010101AB1,EMPRESA FANTASMA S.A. DE C.V.,Definitivo\n"
    "2,BBB020202CD2,OTRA EMPRESA S.C.,Presunto\n"
    "3,CCC030303EF3,EMPRESA LIMPIA SA,Desvirtuado\n"
    "4,PEGJ700503AB1,JUAN PEREZ GARCIA,Sentencia Favorable\n"
).encode("cp1252")

PEP_CSV = (
    "Nombre(s),Apellido paterno,Apellido materno,Cargo,Dependencia,Fecha de nacimiento,CURP\n"
    "Ana,López,Ruiz,Secretaria de Finanzas,Gobierno del Estado,1975-08-09,LORA750809MDFPZN01\n"
    "Pedro,Gómez,,Diputado local,Congreso,,\n"
).encode()


def test_ofac_reader():
    juan, company = list(parse_ofac(OFAC_XML, "ofac-sdn"))
    assert (juan.external_id, juan.kind, juan.name) == ("9001", EntryKind.PERSON, "Juan PEREZ GARCIA")
    assert juan.aliases == ["EL JUANCHO"]  # los alias débiles no se usan
    assert juan.identifiers == ["PEGJ700503AB1"] and juan.birth_dates == ["03 May 1970"]
    assert juan.nationalities == ["Mexico"] and juan.programs == ["SDNTK"] and "9001" in juan.url
    assert company.kind == EntryKind.ORGANIZATION


def test_un_eu_uk_readers():
    person, entity = list(parse_un(UN_XML, "un-sc"))
    assert person.name == "AHMED ALI" and person.aliases == ["Ahmad Aly", "Ahmed Aly"] and person.birth_dates == ["1965"]
    assert entity.kind == EntryKind.ORGANIZATION and entity.aliases == ["Al Rasheed Trust"]

    petrov, company = list(parse_eu(EU_XML, "eu-fsf"))
    assert petrov.name == "Ivan Ivanovich Petrov" and petrov.aliases == ["Иван Петров"]
    assert petrov.nationalities == ["RU"] and petrov.identifiers == ["123456789"] and petrov.programs == ["RUS"]
    assert company.kind == EntryKind.ORGANIZATION

    [uk] = list(parse_uk(UK_XML, "uk-fcdo"))
    assert uk.name == "Ivan PETROV" and uk.aliases == ["Ioann PETROFF"] and uk.birth_dates == ["01/02/1960"]


def test_sat_reader_skips_cleared_taxpayers():
    rows = list(parse_sat_69b(SAT_CSV, "sat-69b"))
    assert [(r.external_id, r.status, r.kind) for r in rows] == [
        ("AAA010101AB1", "Definitivo", EntryKind.ORGANIZATION), ("BBB020202CD2", "Presunto", EntryKind.ORGANIZATION),
    ]


def test_worldbank_reader():
    data = b'{"response":{"ZPROCSUPP":[{"SUPP_ID":"1","SUPP_NAME":"ACME CONSTRUCTORA","COUNTRY_NAME":"Mexico",' \
           b'"DEBAR_FROM_DATE":"2024-01-01","DEBAR_TO_DATE":"2027-01-01","DEBAR_REASON":"Fraudulent Practice"}]}}'
    [r] = list(parse_worldbank(data, "worldbank"))
    assert r.name == "ACME CONSTRUCTORA" and r.programs == ["Fraudulent Practice"]
    with pytest.raises(ValueError):
        list(parse_worldbank(b"{}", "worldbank"))


CSL_CSV = (
    "_id,source,entity_number,type,programs,name,title,addresses,federal_register_notice,start_date,end_date,"
    "standard_order,license_requirement,license_policy,call_sign,vessel_type,gross_tonnage,gross_registered_tonnage,"
    "vessel_flag,vessel_owner,remarks,source_list_url,alt_names,citizenships,dates_of_birth,nationalities,"
    "places_of_birth,source_information_url,ids\n"
    "a1,Entity List (EL) - Bureau of Industry and Security,,,,ACME TRADING LTD,,\"Hong Kong, HK\",85 FR 1,2020-03-16,,,,,,"
    ",,,,,,https://www.bis.gov/el,ACME HK; ACME Trading,,,,,,\n"
    "a2,Denied Persons List (DPL) - Bureau of Industry and Security,,,,OLD EXPORTER INC,,,,1992-03-20,2000-10-04,"
    ",,,,,,,,,,,,,,,,,\n"
    "a3,Specially Designated Nationals (SDN) - Treasury Department,,Individual,SDNTK,Juan PEREZ,,,,,,,,,,,,,,,,,,,,,,,\n"
    "a4,ITAR Debarred (DTC) - State Department,,Individual,,John SMITH,,,83 FR 2,,,,,,,,,,,,,,,US,1970-01-01,,,,\n"
).encode()

SAT_69_FIRMES = ("RFC,RAZON SOCIAL,TIPO PERSONA,SUPUESTO,FECHA DE PRIMERA PUBLICACION,ENTIDAD FEDERATIVA\n"
                 "AAG090703QT6,APLICA AGUASCALIENTES SA DE CV,M,FIRMES,01/01/2014,CIUDAD DE MEXICO\n").encode("cp1252")
SAT_69_NO_LOC = ("RFC,RAZÓN SOCIAL,TIPO PERSONA,SUPUESTO,FECHAS DE PRIMERA PUBLICACION,ENTIDAD FEDERATIVA\n"
                 "AAG090703QT6,APLICA AGUASCALIENTES SA DE CV,M,NO LOCALIZADOS,01/02/2015,CIUDAD DE MEXICO\n"
                 "AAGL5405077Y7,JOSÉ LUIS ANDRADE GARCÍA,F,NO LOCALIZADOS,01/01/2014,NUEVO LEON\n").encode("cp1252")

IADB_CSV = (
    "\ufeff_id,Title,Entity,Nationality,Country,From,To,Prohibited Practice,Source,Tipo de sancion del BID,"
    "IDB Sanction Source,Other Name\n"
    "1,Constructora Andina SA,Firm,Bolivia, Bolivia,2014-06-25 00:00:00.000000000,Ongoing, Collusion,IDB,Debarment,,\n"
    "2,Ana Pérez,Individual,Peru, Peru,2020-01-01 00:00:00.000000000,2099-01-01 00:00:00, Fraud,WBG cross debarment,,,\n"
    "3,Vieja SA,Firm,Peru, Peru,2015-01-01 00:00:00.000000000,2016-01-01 00:00:00, Fraud,IDB,,,\n"
).encode()


def _fbi_item(uid, title, poster="default", person="Main", subjects=("Criminal Enterprise Investigations",), **extra):
    return {"uid": uid, "title": title, "poster_classification": poster, "person_classification": person,
            "subjects": list(subjects), "aliases": None, "dates_of_birth_used": None, "nationality": None,
            "status": "na", "url": f"https://www.fbi.gov/wanted/{uid}", "publication": "2024-09-25T09:00:00",
            "caution": None, **extra}


def _xlsx(rows: list[list[str]]) -> bytes:
    """Un .xlsx mínimo con cadenas en línea, como el que publica DFAT."""
    import io
    import zipfile
    from xml.sax.saxutils import escape

    def cell(ref, v):
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(v)}</t></is></c>' if v else ""
    body = "".join(f'<row r="{n}">' + "".join(cell(f"{chr(65 + i)}{n}", v) for i, v in enumerate(r)) + "</row>"
                   for n, r in enumerate(rows, start=1))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/'
                   f'2006/main"><sheetData>{body}</sheetData></worksheet>')
    return out.getvalue()


def test_csl_reader_keeps_commerce_and_state_lists():
    acme, smith = list(parse_csl(CSL_CSV, "us-csl"))
    # El SDN ya llega desde OFAC y la orden vencida de 2000 no cuenta.
    assert acme.name == "ACME TRADING LTD" and acme.aliases == ["ACME HK", "ACME Trading"]
    assert acme.programs == ["Entity List (EL)"] and acme.listed_on == "2020-03-16" and acme.url == "https://www.bis.gov/el"
    assert smith.kind == EntryKind.PERSON and smith.birth_dates == ["1970-01-01"] and smith.nationalities == ["US"]


def test_sat_69_reader_merges_cases_per_rfc():
    data = _bundle({"Firmes.csv": SAT_69_FIRMES, "No_localizados.csv": SAT_69_NO_LOC})
    company, person = list(parse_sat_69(data, "sat-69"))
    assert (company.external_id, company.kind, company.status) == (
        "AAG090703QT6", EntryKind.ORGANIZATION, "Firmes, No localizados")
    assert person.name == "JOSÉ LUIS ANDRADE GARCÍA" and person.kind == EntryKind.PERSON
    with pytest.raises(ValueError):
        list(parse_sat_69(SAT_69_FIRMES, "sat-69"))


def test_sat_69_fetch_downloads_every_case():
    asked = []

    async def get(url):
        asked.append(url)
        return SAT_69_FIRMES

    data = run(fetch_sat_69(get, "https://sat.example/AGR/"))
    assert [u.rsplit("/", 1)[1] for u in asked] == [
        "Firmes.csv", "Exigibles.csv", "No_localizados.csv", "Cancelados.csv", "Sentencias.csv"]
    assert data == run(fetch_sat_69(get, "https://sat.example/AGR"))  # misma descarga, misma huella
    assert len(list(parse_sat_69(data, "sat-69"))) == 1


def test_iadb_reader_skips_finished_sanctions():
    firm, ana = list(parse_iadb(IADB_CSV, "iadb"))
    assert firm.kind == EntryKind.ORGANIZATION and firm.status == "Vigente" and firm.programs == ["IDB", "Collusion"]
    assert ana.kind == EntryKind.PERSON and ana.status == "Hasta 2099-01-01" and ana.listed_on == "2020-01-01"
    # La llave no depende del _id del portal, que cambia al recargar la tabla.
    assert firm.external_id == next(parse_iadb(IADB_CSV.replace(b"\n1,", b"\n99,"), "iadb")).external_id


def test_fbi_reader_keeps_named_fugitives():
    items = [
        _fbi_item("1", "JASON DEREK BROWN", aliases=['"Jay"', "Jason D. Brown, Derek Brown"],
                  dates_of_birth_used=["July 1, 1969"], nationality="American", caution="<p>Armed</p>"),
        _fbi_item("2", "UNKNOWN SUSPECT 3 - PUERTO RICO"),
        _fbi_item("3", "MARIA LOPEZ", poster="missing", subjects=["ViCAP Missing Persons"]),
        _fbi_item("4", "PEDRO RUIZ", person="Victim"),
        _fbi_item("5", "MANJIT SINGH BEDI", poster="fraudster", status="captured"),
    ]
    [brown] = list(parse_fbi(json.dumps(items).encode(), "fbi-wanted"))
    assert brown.aliases == ["Jason D. Brown", "Derek Brown"] and brown.birth_dates == ["July 1, 1969"]
    assert brown.listed_on == "2024-09-25" and brown.notes == "Armed"


def test_fbi_fetch_walks_every_page():
    pages = {1: [_fbi_item(str(i), f"PERSON {i}") for i in range(50)], 2: [_fbi_item("x", "LAST ONE")]}
    asked = []

    async def get(url):
        asked.append(url)
        page = int(url.rsplit("page=", 1)[1])
        return json.dumps({"total": 51, "items": pages.get(page, [])}).encode()

    data = run(fetch_fbi(get, "https://api.fbi.gov/wanted/v1/list"))
    assert len(json.loads(data)) == 51 and len(asked) == 2 and "pageSize=50&page=1" in asked[0]


def test_dfat_reader_groups_aliases_by_reference():
    header = ["Reference", "Name of Individual or Entity", "Type", "Name Type", "Alias Strength", "Date of Birth",
              "Place of Birth", "Citizenship", "Address", "Additional Information", "Listing Information",
              "IMO Number", "Committees"]
    data = _xlsx([header,
                  ["3", "Abdul Kabir Mohammad Jan", "Individual", "Primary Name", "", "Approximately 1963, 29240", "",
                   "Afghanistan", "", "", "Listed on 25 Jan. 2001", "", "1988 (Taliban)"],
                  ["3a", "A. Kabir", "Individual", "Alias", "Strong", "", "", "", "", "", "", "", "1988 (Taliban)"],
                  ["3b", "Kabir", "Individual", "Alias", "Weak", "", "", "", "", "", "", "", ""],
                  ["7", "Ocean Star", "Vessel", "Primary Name", "", "", "", "", "", "", "", "9000001", "DPRK"],
                  ["8", "Acme Shipping", "Entity", "Primary Name", "", "", "", "", "", "", "", "", "Russia"]])
    kabir, acme = list(parse_dfat(data, "au-dfat"))
    assert kabir.external_id == "3" and kabir.aliases == ["A. Kabir"]  # el alias débil no se usa
    assert kabir.birth_dates == ["Approximately 1963", "1980-01-20"] and kabir.programs == ["1988 (Taliban)"]
    assert kabir.notes == "Listed on 25 Jan. 2001" and acme.kind == EntryKind.ORGANIZATION
    with pytest.raises(ValueError):
        list(parse_dfat(b"no es excel", "au-dfat"))


def test_sync_uses_the_source_fetcher(database):
    asked = []

    def handler(request: httpx.Request):
        asked.append(str(request.url))
        return httpx.Response(200, content=SAT_69_FIRMES)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            sync = WatchlistSync(database, MemoryBus(), http, WatchlistSettings(
                sources=["sat-69"], urls={"sat-69": "https://espejo.example/agr"}))
            await sync.refresh(OFFICIAL_SOURCES["sat-69"])
        async with database.session() as s:
            return await s.get(db.WatchlistSource, "sat-69")

    row = run(scenario())
    assert len(asked) == 5 and all(u.startswith("https://espejo.example/agr/") for u in asked)
    assert row.entry_count == 1 and row.last_error is None


def test_custom_csv_reader_joins_name_parts():
    ana, pedro = list(parse_custom_csv(PEP_CSV, "propia-pep"))
    assert ana.name == "Ana López Ruiz" and ana.kind == EntryKind.PERSON
    assert ana.identifiers == ["LORA750809MDFPZN01"] and ana.birth_dates == ["1975-08-09"]
    assert ana.programs == ["Secretaria de Finanzas (Gobierno del Estado)"]
    assert pedro.name == "Pedro Gómez" and pedro.external_id != ana.external_id
    with pytest.raises(ValueError):
        list(parse_custom_csv(b"a,b\n1,2\n", "x"))


def test_watchlist_adjust():
    assert watchlist_adjust(20, []) == 20
    assert watchlist_adjust(20, [WatchlistHit("sanctions")]) == SANCTIONS_FLOOR
    assert watchlist_adjust(90, [WatchlistHit("sanctions")]) == 100
    assert watchlist_adjust(20, [WatchlistHit("tax", "Definitivo")]) == 40
    assert watchlist_adjust(20, [WatchlistHit("tax", "Presunto")]) == 30
    assert watchlist_adjust(20, [WatchlistHit("pep"), WatchlistHit("pep")]) == 30  # la mayor por tipo, no la suma
    assert watchlist_adjust(20, [WatchlistHit("pep"), WatchlistHit("tax")]) == 50
    assert watchlist_adjust(20, [WatchlistHit("pep", "Inactivo")]) == 25  # ya no ocupa el cargo
    assert watchlist_adjust(20, [WatchlistHit("pep", "Activo")]) == 30


@pytest.fixture
def database(tmp_path):
    database = db.Database(f"sqlite+aiosqlite:///{tmp_path / 'minos.db'}")
    asyncio.run(database.create_schema())
    return database


def run(coro):
    return asyncio.run(coro)


def test_sync_downloads_once_and_applies_changes(database):
    calls = []
    files = {"sdn.xml": OFAC_XML}

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(200, content=files["sdn.xml"])

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            sync = WatchlistSync(database, MemoryBus(), http, WatchlistSettings(sources=["ofac-sdn"]))
            source = OFFICIAL_SOURCES["ofac-sdn"]
            await sync.refresh(source)
            await sync.refresh(source)  # mismo archivo: no se vuelve a procesar
            files["sdn.xml"] = OFAC_XML.replace(b"<uid>9002</uid>", b"<uid>9003</uid>")
            await sync.refresh(source)
            files["sdn.xml"] = b"<html>mantenimiento</html>"
            await sync.refresh(source)
        async with database.session() as s:
            row = await s.get(db.WatchlistSource, "ofac-sdn")
            ids = sorted((await s.scalars(select(db.WatchlistEntry.external_id))).all())
        return row, ids

    row, ids = run(scenario())
    assert len(calls) == 4
    assert ids == ["9001", "9003"]  # 9002 salió de la lista; la descarga mala no borró nada
    assert row.entry_count == 2 and "sdnEntry" in row.last_error


def test_worldbank_needs_its_key():
    sync = WatchlistSync(None, None, None, WatchlistSettings())
    assert "worldbank" not in [s.slug for s in sync.sources]
    assert "worldbank" in [s.slug for s in WatchlistSync(None, None, None, WatchlistSettings(worldbank_api_key="k")).sources]


async def _seed(database, kind="Person", **target):
    from minos.watchlists.sync import save_list

    await save_list(database, "ofac-sdn", list(parse_ofac(OFAC_XML, "ofac-sdn")), "v1", datetime.now(UTC),
                    official=OFFICIAL_SOURCES["ofac-sdn"])
    t = db.Target(name=target.pop("name", "Juan Pérez García"), kind=kind, aliases=[], keywords=[], excluded_terms=[],
                  handles={}, identifiers={}, **target)
    async with database.session() as s:
        s.add(t)
        await s.commit()
    return t


def test_screener_finds_reopens_and_retires_matches(database):
    async def scenario():
        bus = MemoryBus()
        target = await _seed(database, birth_date="1970-05-03")
        screener = Screener(database, bus, WatchlistSettings())
        assert await screener.cycle() == 1
        assert await screener.cycle() == 0  # nada cambió
        async with database.session() as s:
            [m] = (await s.scalars(select(db.ScreeningMatch))).all()
            alerts = (await s.scalars(select(db.AlertRecord))).all()
        assert (m.status, m.strength, m.external_id, m.category) == ("pending", "strong", "9001", "sanctions")
        assert any("Fecha de nacimiento igual" in r for r in m.reasons)
        assert [a.kind for a in alerts] == ["WatchlistMatch"]

        # Descartada: no vuelve a avisar mientras el registro no cambie.
        async with database.session() as s:
            row = await s.get(db.ScreeningMatch, m.id)
            row.status = "dismissed"
            t = await s.get(db.Target, target.id)
            t.aliases = ["Juanito"]
            await s.commit()
        await screener.cycle()
        async with database.session() as s:
            assert (await s.get(db.ScreeningMatch, m.id)).status == "dismissed"

        # El registro cambia en la lista: la coincidencia descartada se reabre.
        from minos.watchlists.sync import save_list
        changed = OFAC_XML.replace(b"<program>SDNTK</program>", b"<program>SDNTK</program><program>ILLICIT-DRUGS</program>", 1)
        await save_list(database, "ofac-sdn", list(parse_ofac(changed, "ofac-sdn")), "v2", datetime.now(UTC),
                        official=OFFICIAL_SOURCES["ofac-sdn"])
        await screener.cycle()
        async with database.session() as s:
            again = await s.get(db.ScreeningMatch, m.id)
            assert again.status == "pending" and "Reabierta" in again.review_note

        # El objetivo cambia de nombre: la coincidencia deja de estar vigente.
        async with database.session() as s:
            t = await s.get(db.Target, target.id)
            t.name, t.aliases = "María Fernández", []
            await s.commit()
        await screener.cycle()
        async with database.session() as s:
            assert (await s.get(db.ScreeningMatch, m.id)).active is False

    run(scenario())


def test_countries_are_not_screened(database):
    async def scenario():
        await _seed(database, kind="Country", name="Juan Perez Garcia")
        await Screener(database, MemoryBus(), WatchlistSettings()).cycle()
        async with database.session() as s:
            return (await s.scalars(select(db.ScreeningMatch))).all()

    assert run(scenario()) == []


def test_confirmed_match_raises_the_index(database):
    async def scenario():
        target = await _seed(database)
        engine = RiskEngine(database, MemoryBus(), RiskEngineSettings())
        before = await engine.recompute(target.id)
        await Screener(database, MemoryBus(), WatchlistSettings(), risk_engine=engine).cycle()
        async with database.session() as s:
            m = (await s.scalars(select(db.ScreeningMatch))).one()
            m.status = "confirmed"
            await s.commit()
        return before, await engine.recompute(target.id)

    before, after = run(scenario())
    assert before.index == 0 and before.watchlist_impact == 0
    assert after.index == SANCTIONS_FLOOR and after.level == "High" and after.watchlist_impact == SANCTIONS_FLOOR


def test_review_api_roles_audit_and_custom_lists(app):
    with TestClient(app()) as admin, TestClient(app()) as viewer:
        login(admin, *ADMIN)
        admin.post("/api/users", json={"email": "lector@minos.mx", "role": "viewer", "password": PASSWORD})
        login(viewer, "lector@minos.mx", PASSWORD)

        target = admin.post("/api/targets", json={
            "name": "Ana López Ruiz", "kind": "Person", "birthDate": "1975-08-09", "nationality": "México",
            "identifiers": {"curp": " lora750809mdfpzn01 "},
        }).json()
        assert target["identifiers"] == {"curp": "LORA750809MDFPZN01"} and target["birthDate"] == "1975-08-09"
        assert admin.post("/api/targets", json={"name": "X", "birthDate": "09/08/1975"}).status_code == 422
        assert admin.get(f"/api/targets/{target['id']}/screening").json()["status"] == "not_screened"

        # Solo un administrador sube listas propias.
        body = {"name": "PEP estatales", "category": "pep", "csv": PEP_CSV.decode()}
        assert viewer.post("/api/watchlists/custom", json=body).status_code == 403
        r = admin.post("/api/watchlists/custom", json=body)
        assert r.status_code == 201 and r.json()["entries"] == 2
        lists = {w["slug"]: w for w in admin.get("/api/watchlists").json()}
        assert lists["propia-pep-estatales"]["entryCount"] == 2 and lists["propia-pep-estatales"]["category"] == "pep"
        assert lists["ofac-sdn"]["license"] and lists["worldbank"]["configured"] is False

        runtime = admin.app.state.runtime

        admin.portal.call(runtime.screener.cycle)
        screening = admin.get(f"/api/targets/{target['id']}/screening").json()
        assert screening["status"] == "possible" and screening["disclaimer"]
        [match] = screening["matches"]
        assert match["strength"] == "strong" and match["categoryLabel"] == "Persona políticamente expuesta"
        assert [m["id"] for m in admin.get("/api/screening/matches").json()] == [match["id"]]

        url = f"/api/screening/matches/{match['id']}/review"
        assert viewer.post(url, json={"decision": "confirmed", "note": "es ella"}).status_code == 403
        assert admin.post(url, json={"decision": "confirmed"}).status_code == 422  # sin nota
        reviewed = admin.post(url, json={"decision": "confirmed", "note": "Misma CURP"}).json()
        assert reviewed["status"] == "confirmed" and reviewed["reviewedByEmail"] == ADMIN[0]
        risk = admin.get(f"/api/targets/{target['id']}/risk/latest").json()
        assert risk["watchlistImpact"] == 10

        events = admin.get("/api/audit", params={"action": "screening."}).json()["events"]
        assert events[0]["changes"] == {"status": ["pending", "confirmed"]} and events[0]["detail"]["note"] == "Misma CURP"
        assert admin.get("/api/audit", params={"action": "watchlist."}).json()["events"][0]["action"] == "watchlist.uploaded"

        # Borrar la lista retira la coincidencia y el índice vuelve a la normalidad.
        assert admin.delete("/api/watchlists/custom/propia-pep-estatales").status_code == 204
        assert admin.get(f"/api/targets/{target['id']}/risk/latest").json()["watchlistImpact"] == 0
        assert admin.get(f"/api/targets/{target['id']}/screening").json()["status"] == "clear"


def test_custom_json_with_the_pep_export_fields():
    data = b"""[
      {"alias": ["Pepe Gomez"], "alias_similarity": 0.91, "birth_date": "1968-04-12", "department": "Senado",
       "id_num": "PEP-1", "list": "PEP Nacional", "location": null, "name": "Jose Gomez Hernandez",
       "name_similarity": 1.0, "nationality": "Mexico", "position": "Senador", "program": null,
       "publication_date": null, "rfc": "GOHJ680412AB1", "status": "Activo"},
      {"alias": null, "birth_date": null, "department": "Congreso", "id_num": "PEP-2", "list": "PEP Estatal",
       "name": "Laura Diaz", "nationality": null, "position": "Diputada", "rfc": null, "status": "Inactivo"}
    ]"""
    jose, laura = list(parse_custom_csv(data, "propia-pep"))
    assert (jose.external_id, jose.name, jose.kind) == ("PEP-1", "Jose Gomez Hernandez", EntryKind.PERSON)
    assert jose.aliases == ["Pepe Gomez"] and jose.identifiers == ["GOHJ680412AB1"] and jose.birth_dates == ["1968-04-12"]
    assert jose.programs == ["PEP Nacional", "Senador (Senado)"] and jose.status == "Activo"
    assert laura.aliases == [] and laura.status == "Inactivo" and laura.nationalities == []
    # El mismo archivo en CSV.
    csv_data = ("alias,alias_similarity,birth_date,department,id_num,list,location,name,name_similarity,nationality,"
                "position,program,publication_date,rfc,status\n"
                "Pepe Gomez,0.91,1968-04-12,Senado,PEP-1,PEP Nacional,,Jose Gomez Hernandez,1,Mexico,Senador,,,"
                "GOHJ680412AB1,Activo\n").encode()
    [same] = list(parse_custom_csv(csv_data, "propia-pep"))
    assert same == jose


def test_custom_pipe_file_without_header():
    data = ("ALFONSO TORRES JIMENEZ|DIRECCION DE PLANEACION|COMISION NACIONAL DE BUSQUEDA DE PERSONAS|||MX|0\n"
            "MARÍA \"LA JEFA\" PÉREZ|DIRECTORA GENERAL|SECRETARÍA DE ECONOMÍA|||MX|1\n\n").encode("cp1252")
    alfonso, maria = list(parse_custom_csv(data, "propia-pep"))
    assert alfonso.name == "ALFONSO TORRES JIMENEZ" and alfonso.nationalities == ["MX"]
    assert alfonso.programs == ["DIRECCION DE PLANEACION (COMISION NACIONAL DE BUSQUEDA DE PERSONAS)"]
    assert maria.name == 'MARÍA "LA JEFA" PÉREZ'  # las comillas no rompen la fila
    assert (alfonso.status, alfonso.identifiers, alfonso.birth_dates) == ("Inactivo", [], [])
    [full] = list(parse_custom_csv(b"LUIS RUIZ|SENADOR|SENADO|RUIL700101AB1|1970-01-01|MX|1\n", "x"))
    assert (full.identifiers, full.birth_dates, full.status) == (["RUIL700101AB1"], ["1970-01-01"], "Activo")
    # Con encabezado y "|" también funciona por nombre de columna.
    [r] = list(parse_custom_csv(b"name|position|nationality\nAna Ruiz|Senadora|MX\n", "x"))
    assert (r.name, r.programs, r.nationalities) == ("Ana Ruiz", ["Senadora"], ["MX"])


def test_pep_upload_of_the_pipe_file_screens_people(app):
    with TestClient(app()) as admin:
        login(admin, *ADMIN)
        target = admin.post("/api/targets", json={"name": "Alfonso Torres Jiménez", "kind": "Person"}).json()
        company = admin.post("/api/targets", json={"name": "Alfonso Torres Jimenez", "kind": "Company"}).json()
        csv = "ALFONSO TORRES JIMENEZ|DIRECCION DE PLANEACION|COMISION NACIONAL DE BUSQUEDA DE PERSONAS|||MX|0\n"
        r = admin.post("/api/watchlists/custom", json={"name": "PEP", "category": "pep", "csv": csv})
        assert r.status_code == 201 and r.json()["entries"] == 1
        admin.portal.call(admin.app.state.runtime.screener.cycle)
        [m] = admin.get(f"/api/targets/{target['id']}/screening").json()["matches"]
        assert m["entry"]["kind"] == "person" and m["entry"]["nationalities"] == ["MX"]
        assert admin.get(f"/api/targets/{company['id']}/screening").json()["matches"] == []


def test_pipe_file_variations_from_excel_and_other_systems():
    row = "ALFONSO TORRES JIMÉNEZ|DIRECCION DE PLANEACION|COMISION NACIONAL DE BUSQUEDA DE PERSONAS|||MX|0"
    for data in [
        ("Lista PEP al 27/10/2026\n\n" + row + "\nTotal: 1 registro\n").encode("cp1252"),  # título y nota al final
        ("﻿" + row + "\r\n").encode("utf-8"),  # UTF-8 con BOM y fin de línea de Windows
        (row + "\r\n").encode("utf-16"),  # "texto Unicode" de Excel
        ("NOMBRE|CARGO|DEPENDENCIA|RFC|FECHA NACIMIENTO|PAIS|ESTATUS\n" + row + "\n").encode(),  # con encabezado
    ]:
        [r] = list(parse_custom_csv(data, "x"))
        assert (r.name, r.nationalities, r.status) == ("ALFONSO TORRES JIMÉNEZ", ["MX"], "Inactivo"), data[:30]


def test_pep_export_with_trailing_comma_and_stable_ids():
    rows = [
        "A EMILIO POLANCO SERVIN|EXMAGISTRADO DE LA QUINTA SALA|TRIBUNAL SUPERIOR DE JUSTICIA DE VERACRUZ|||MX|0,",
        "ANDRES LOPEZ|PRESIDENTE MUNICIPAL|AYUNTAMIENTO DE TEPIC|||MX|1,",
        "ANDRES LOPEZ|DIPUTADO LOCAL|CONGRESO DE NAYARIT|||MX|0,",
    ]
    first = list(parse_custom_csv("\n".join(rows).encode(), "x"))
    assert [r.status for r in first] == ["Inactivo", "Activo", "Inactivo"]
    # La misma persona con dos cargos son dos registros, y su llave no depende del orden de las filas.
    again = list(parse_custom_csv("\n".join(reversed(rows)).encode(), "x"))
    assert {r.external_id: r.programs for r in first} == {r.external_id: r.programs for r in again}
    assert len({r.external_id for r in first}) == 3 and not any("#" in r.external_id for r in first)


def test_raw_file_upload_and_bad_file_keeps_the_list(app):
    with TestClient(app()) as admin:
        login(admin, *ADMIN)
        url = "/api/watchlists/custom/file"
        rows = "".join(f"PERSONA NUMERO {i} GOMEZ|CARGO {i}|DEPENDENCIA|||MX|{i % 2},\r\n" for i in range(4500))
        r = admin.post(url, params={"name": "PEP México", "category": "pep"}, content=rows.encode("cp1252"))
        assert r.status_code == 201 and r.json()["entries"] == 4500 and r.json()["added"] == 4500
        r = admin.post(url, params={"name": "PEP México", "category": "pep"}, content=rows.encode())
        assert {k: r.json()[k] for k in ("slug", "entries", "added", "changed", "unchanged", "removed")} == {
            "slug": "propia-pep-mexico", "entries": 4500, "added": 0, "changed": 0, "unchanged": 4500, "removed": 0}

        # Un archivo que no se puede leer no borra la lista que ya estaba.
        r = admin.post(url, params={"name": "PEP México"}, content=b"a,b\n1,2\n")
        assert r.status_code == 422 and "encabezados" in r.json()["detail"]
        assert admin.post(url, params={"name": "PEP México"}, content=b"").status_code == 422
        lists = {w["slug"]: w for w in admin.get("/api/watchlists").json()}
        assert lists["propia-pep-mexico"]["entryCount"] == 4500
        assert admin.post(url, params={"name": "X"}, content=rows.encode()).status_code == 422  # nombre muy corto


def test_common_name_keeps_the_closest_matches_and_one_alert(database):
    from minos.watchlists.screener import MAX_MATCHES
    from minos.watchlists.sync import save_list

    async def scenario():
        # 80 homónimos exactos (la misma persona con distintos cargos, o personas distintas sin más datos).
        rows = "".join(f"MARIA HERNANDEZ|CARGO {i}|DEPENDENCIA {i}|||MX|1\n" for i in range(80))
        await save_list(database, "propia-pep", list(parse_custom_csv(rows.encode(), "propia-pep")), "v1",
                        datetime.now(UTC), name="PEP", category="pep")
        async with database.session() as s:
            s.add(db.Target(name="María Hernández", kind="Person", aliases=[], keywords=[], excluded_terms=[],
                            handles={}, identifiers={}))
            await s.commit()
        await Screener(database, MemoryBus(), WatchlistSettings()).cycle()
        async with database.session() as s:
            matches = (await s.scalars(select(db.ScreeningMatch))).all()
            alerts = (await s.scalars(select(db.AlertRecord))).all()
        assert len(matches) == MAX_MATCHES
        [alert] = alerts
        assert alert.message.startswith(f"{MAX_MATCHES} posibles coincidencias nuevas")

    asyncio.run(scenario())


def test_international_pep_file_layout():
    data = (
        "\r\nA K ANTONY||MEMBER OF THE ASSEMBLY OF INDIA|IN|0||\r\n"
        "JOSH HARDER|01/08/1986|REPRESENTATIVE OF CALIFORNIA|US|1||HOUSE OF REPRESENTATIVES\r\n"
        "NORBERT NEMETH|00/00/1969|MEMBER OF THE PARLIAMENT OF AUSTRIA|AT|1||PARLIAMENT OF AUSTRIA\r\n"
        "MANUEL MARRERO CRUZ|Column1|MINISTRO DE TURISMO|CU|0|Column2|CONSEJO DE MINISTROS\r\n"
    ).encode()
    antony, harder, nemeth, marrero = parse_custom_csv(data, "x")
    assert (antony.name, antony.nationalities, antony.status, antony.birth_dates) == (
        "A K ANTONY", ["IN"], "Inactivo", [])
    assert harder.birth_dates == ["01/08/1986"] and harder.programs == [
        "REPRESENTATIVE OF CALIFORNIA (HOUSE OF REPRESENTATIVES)"] and harder.status == "Activo"
    assert nemeth.birth_dates == ["00/00/1969"] and normalize_date(nemeth.birth_dates[0]) == "1969"
    assert marrero.birth_dates == [] and marrero.programs == ["MINISTRO DE TURISMO (CONSEJO DE MINISTROS)"]
    # El orden nacional sigue igual, aunque el estatus traiga basura al final.
    [r] = parse_custom_csv(b"SALVADOR EQUIHUA|UNIDAD JURIDICA|SECRETARIA DE LAS MUJERES|||MX|1},\n", "x")
    assert (r.nationalities, r.status, r.programs) == (["MX"], "Activo", ["UNIDAD JURIDICA (SECRETARIA DE LAS MUJERES)"])


PEP_BASE = (
    "LUIS RUIZ PEREZ|SENADOR|SENADO DE LA REPUBLICA|RUPL700101AB1|1970-01-01|MX|1,\n"
    "ANDREA SOTO DIAZ|PRESIDENTA MUNICIPAL|AYUNTAMIENTO DE TEPIC|||MX|1,\n"
    "MARIO LUNA GIL|DIPUTADO LOCAL|CONGRESO DE NAYARIT|||MX|1,\n"
    "MARIO LUNA GIL|REGIDOR|AYUNTAMIENTO DE XALISCO|||MX|0,\n"
    "ROSA PAZ LEON|DIRECTORA|SECRETARIA DE SALUD||02/02/1980|MX|1,\n"
)
# Archivo de actualizaciones: mismo formato, solo altas y cambios. Quien deja el cargo llega con estatus 0.
PEP_UPDATE = (
    "LUIS RUIZ PEREZ|SENADOR|SENADO DE LA REPUBLICA|RUPL700101AB1|1970-01-01|MX|0,\n"  # RFC: dejó el cargo
    "ANDREA SOTO DIAZ|PRESIDENTA MUNICIPAL|AYUNTAMIENTO DE TEPIC|||MX|0,\n"  # sin RFC: mismo nombre y cargo
    "ROSA PAZ LEON|SUBSECRETARIA|SECRETARIA DE SALUD||02/02/1980|MX|1,\n"  # sin RFC, con fecha: cambió de cargo
    "MARIO LUNA GIL|DIPUTADO LOCAL|CONGRESO DE NAYARIT|||MX|1,\n"  # sin cambio
    "JORGE VEGA MORA|GOBERNADOR|GOBIERNO DE COLIMA|VEMJ650505CD2|1965-05-05|MX|1,\n"  # alta
)


def test_update_file_adds_and_changes_without_removing(app):
    with TestClient(app()) as admin:
        login(admin, *ADMIN)
        luis = admin.post("/api/targets", json={"name": "Luis Ruiz Pérez", "kind": "Person"}).json()
        url = "/api/watchlists/custom/file"
        r = admin.post(url, params={"name": "PEP México"}, content=PEP_BASE.encode())
        assert r.json()["entries"] == 5 and r.json()["mode"] == "full"
        runtime = admin.app.state.runtime
        admin.portal.call(runtime.screener.cycle)
        [m] = admin.get(f"/api/targets/{luis['id']}/screening").json()["matches"]
        admin.post(f"/api/screening/matches/{m['id']}/review", json={"decision": "confirmed", "note": "Mismo RFC"})
        assert admin.get(f"/api/targets/{luis['id']}/risk/latest").json()["watchlistImpact"] == 10

        # Una actualización de una lista que no existe se rechaza: no se crea una lista con solo las novedades.
        r = admin.post(url, params={"name": "PEP Otra", "mode": "update"}, content=PEP_UPDATE.encode())
        assert r.status_code == 404 and "completa" in r.json()["detail"]

        r = admin.post(url, params={"name": "PEP México", "mode": "update", "fileName": "lirppe03112026.csv"},
                       content=PEP_UPDATE.encode())
        assert r.status_code == 201
        body = r.json()
        assert {k: body[k] for k in ("mode", "rows", "added", "changed", "statusChanged", "unchanged", "removed",
                                     "entries")} == {
            "mode": "update", "rows": 5, "added": 1, "changed": 3, "statusChanged": 2, "unchanged": 1, "removed": 0,
            "entries": 6}
        assert admin.get("/api/watchlists").json()[-1]["entryCount"] == 6

        # El mismo archivo otra vez no cambia nada (ni la versión de la lista).
        again = admin.post(url, params={"name": "PEP México", "mode": "update"}, content=PEP_UPDATE.encode()).json()
        assert (again["added"], again["changed"], again["unchanged"]) == (0, 0, 5)

        # Historial de cargas y detalle descargable.
        uploads = admin.get("/api/watchlists/custom/propia-pep-mexico/uploads").json()
        assert [u["mode"] for u in uploads] == ["update", "update", "full"]
        assert uploads[1]["fileName"] == "lirppe03112026.csv" and uploads[1]["statusChanged"] == 2
        detail = admin.get(f"/api/watchlists/uploads/{uploads[1]['id']}/changes.csv").text
        assert "Cambio de estatus,LUIS RUIZ PEREZ,RUPL700101AB1|" in detail and ",Estatus,Activo,Inactivo" in detail
        assert "Otro cambio,ROSA PAZ LEON" in detail and "SUBSECRETARIA (SECRETARIA DE SALUD)" in detail
        assert "Alta,JORGE VEGA MORA" in detail and "MARIO LUNA GIL" not in detail

        # La coincidencia confirmada toma el estatus nuevo: el PEP inactivo pesa la mitad y queda un aviso.
        admin.portal.call(runtime.screener.cycle)
        [m] = admin.get(f"/api/targets/{luis['id']}/screening").json()["matches"]
        assert m["entry"]["status"] == "Inactivo" and m["status"] == "confirmed"
        assert admin.get(f"/api/targets/{luis['id']}/risk/latest").json()["watchlistImpact"] == 5
        alerts = admin.get(f"/api/targets/{luis['id']}/alerts").json()
        assert any(a["kind"] == "WatchlistStatusChanged" and "Activo → Inactivo" in a["message"] for a in alerts)
        [h] = admin.get(f"/api/screening/matches/{m['id']}/history").json()
        assert h["change"] == "status" and h["fields"]["status"] == ["Activo", "Inactivo"]
        assert h["fileName"] == "lirppe03112026.csv"

        events = admin.get("/api/audit", params={"action": "watchlist."}).json()["events"]
        assert events[0]["action"] == "watchlist.updated" and events[0]["detail"]["mode"] == "update"


def test_update_keeps_the_key_of_a_person_who_changed_position(database):
    from minos.watchlists.sync import save_list

    async def scenario():
        parse = lambda text: list(parse_custom_csv(text.encode(), "propia-pep"))  # noqa: E731
        await save_list(database, "propia-pep", parse(PEP_BASE), "v1", datetime.now(UTC), name="PEP", category="pep")
        async with database.session() as s:
            before = dict((await s.execute(select(db.WatchlistEntry.name, db.WatchlistEntry.id)
                                           .where(db.WatchlistEntry.name == "ROSA PAZ LEON"))).all())
        counts, _ = await save_list(database, "propia-pep", parse(PEP_UPDATE), "v2", datetime.now(UTC),
                                    name="PEP", category="pep", mode="update")
        async with database.session() as s:
            rosa = (await s.scalars(select(db.WatchlistEntry).where(db.WatchlistEntry.name == "ROSA PAZ LEON"))).all()
            mario = (await s.scalars(select(db.WatchlistEntry).where(db.WatchlistEntry.name == "MARIO LUNA GIL"))).all()
        return before, counts, rosa, mario

    before, counts, rosa, mario = run(scenario())
    # Rosa cambió de cargo: es el mismo registro (toma la llave del cargo nuevo), no una persona nueva.
    [r] = rosa
    assert r.id == before["ROSA PAZ LEON"] and r.programs == ["SUBSECRETARIA (SECRETARIA DE SALUD)"]
    assert r.external_id == next(x.external_id for x in parse_custom_csv(PEP_UPDATE.encode(), "p") if x.name == r.name)
    assert counts.rekeyed == 1
    # Mario tiene dos cargos: los dos siguen en la lista.
    assert len(mario) == 2 and counts.removed == 0


def test_real_national_file_with_birth_date_in_the_rfc_column(database):
    """El archivo PEP nacional trae en ~19 mil filas la fecha en la columna del RFC y el RFC en la de la fecha."""
    from minos.watchlists.sync import save_list
    rows = ("AARON IRIZAR LOPEZ|EXSENADOR|SENADO DE LA REPUBLICA|28/02/1950|IALA500228BK1|MX|0,\n"
            "ABDIES PINEDA MORIN|EXDIPUTADO|H CONGRESO DE LA UNION|31/10/1957|PIMA571031A70|MX|0,\n"
            "OTRA PERSONA|REGIDORA|AYUNTAMIENTO|28/02/1950||MX|1,\n")
    aaron, abdies, otra = parse_custom_csv(rows.encode(), "p")
    assert (aaron.identifiers, aaron.birth_dates) == (["IALA500228BK1"], ["28/02/1950"])
    assert aaron.external_id.startswith("IALA500228BK1|")
    assert abdies.identifiers == ["PIMA571031A70"] and otra.identifiers == [] and otra.birth_dates == ["28/02/1950"]

    async def scenario():
        # Lo que dejó la versión anterior: la fecha como llave y como documento.
        async with database.session() as s:
            s.add(db.WatchlistSource(slug="propia-pep", name="PEP", category="pep", custom=True, entry_count=2))
            for ext, name, rfc, birth in [("28/02/1950", "AARON IRIZAR LOPEZ", "28/02/1950", "IALA500228BK1"),
                                          ("31/10/1957", "ABDIES PINEDA MORIN", "31/10/1957", "PIMA571031A70")]:
                s.add(db.WatchlistEntry(source="propia-pep", external_id=ext, kind="person", name=name, aliases=[],
                                        birth_dates=[birth], nationalities=["MX"], identifiers=[rfc], programs=[],
                                        status="Inactivo", fingerprint="x"))
            s.add(db.ScreeningMatch(target_id=__import__("uuid").uuid4(), source="propia-pep", external_id="28/02/1950",
                                    category="pep", source_name="PEP", listed_name="AARON IRIZAR LOPEZ",
                                    matched_name="x", score=99, strength="strong", reasons=[], entry={},
                                    entry_fingerprint="x", status="confirmed"))
            await s.commit()
        counts, _ = await save_list(database, "propia-pep", parse_custom_csv(rows.encode(), "propia-pep"), "v2",
                                    datetime.now(UTC), name="PEP", category="pep")
        async with database.session() as s:
            keys = sorted((await s.scalars(select(db.WatchlistEntry.external_id))).all())
            match = (await s.scalars(select(db.ScreeningMatch))).one()
        return counts, keys, match

    counts, keys, match = run(scenario())
    # Las dos personas conservan su registro con la llave correcta (RFC) y la coincidencia confirmada la sigue.
    assert counts.rekeyed == 2 and counts.removed == 0 and counts.added == 1
    assert [k.split("|")[0] for k in keys] == ["IALA500228BK1", "PIMA571031A70", "otra persona"]
    assert match.external_id == keys[0]


def test_two_positions_with_the_same_rfc_and_namesakes_without_data(database):
    from minos.watchlists.sync import save_list
    base = ("ANA MORA RIOS|SENADORA|SENADO|MORA800101AB1|01/01/1980|MX|1,\n"
            "ANA MORA RIOS|CONSEJERA|PARTIDO X|MORA800101AB1|01/01/1980|MX|1,\n"
            "JUAN PEREZ LOPEZ|REGIDOR|AYUNTAMIENTO DE TEPIC|||MX|1,\n")
    update = ("ANA MORA RIOS|SENADORA|SENADO|MORA800101AB1|01/01/1980|MX|0,\n"  # deja solo uno de sus dos cargos
              "JUAN PEREZ LOPEZ|DIPUTADO|CONGRESO DE COLIMA|||MX|1,\n")  # sin fecha ni RFC: puede ser otro Juan

    async def scenario():
        parse = lambda text: parse_custom_csv(text.encode(), "propia-pep")  # noqa: E731
        await save_list(database, "propia-pep", parse(base), "v1", datetime.now(UTC), name="PEP", category="pep")
        counts, _ = await save_list(database, "propia-pep", parse(update), "v2", datetime.now(UTC), name="PEP",
                                    category="pep", mode="update")
        async with database.session() as s:
            rows = (await s.execute(select(db.WatchlistEntry.name, db.WatchlistEntry.programs, db.WatchlistEntry.status)
                                    .order_by(db.WatchlistEntry.id))).all()
        return counts, rows

    counts, rows = run(scenario())
    assert (counts.added, counts.status_changed, counts.rekeyed) == (1, 1, 0)
    assert [(n, p[0], st) for n, p, st in rows] == [
        ("ANA MORA RIOS", "SENADORA (SENADO)", "Inactivo"), ("ANA MORA RIOS", "CONSEJERA (PARTIDO X)", "Activo"),
        ("JUAN PEREZ LOPEZ", "REGIDOR (AYUNTAMIENTO DE TEPIC)", "Activo"),
        ("JUAN PEREZ LOPEZ", "DIPUTADO (CONGRESO DE COLIMA)", "Activo"),
    ]
