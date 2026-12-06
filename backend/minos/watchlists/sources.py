"""Lectores de cada lista oficial y de las listas propias (CSV).

Cada lector recibe el archivo tal como se descargó y devuelve registros ya normalizados. Los formatos son los que
publica cada autoridad; si cambian, el lector falla con un mensaje claro y el error aparece en el panel de listas.
"""
import csv
import hashlib
import io
import itertools
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta

from ..domain.screening import EntryKind, WatchlistRecord, ascii_fold


class Category:
    SANCTIONS = "sanctions"
    PEP = "pep"
    TAX = "tax"
    DEBARMENT = "debarment"
    OTHER = "other"
    # Actividades vulnerables (Ley antilavado): notarios, corredores públicos, donatarias. Solo exponen, pesan poco.
    VULNERABLE = "vulnerable"


CATEGORY_LABEL = {
    Category.SANCTIONS: "Sanciones", Category.PEP: "Persona políticamente expuesta", Category.TAX: "Fiscal (SAT)",
    Category.DEBARMENT: "Inhabilitación", Category.OTHER: "Otra",
    Category.VULNERABLE: "Actividad vulnerable",
}

Parser = Callable[[bytes, str], Iterable[WatchlistRecord]]
# Descarga un archivo y devuelve su contenido (ya con los encabezados de la lista y sus reintentos).
Getter = Callable[[str], Awaitable[bytes]]
# Descarga de las listas que no vienen en un solo archivo (varias partes o páginas): recibe la dirección configurada
# y devuelve un solo contenido para el lector.
Fetcher = Callable[[Getter, str], Awaitable[bytes]]


@dataclass(frozen=True)
class OfficialSource:
    slug: str
    name: str
    publisher: str
    category: str
    url: str
    # Página pública para citar la fuente y revisar el registro a mano.
    info_url: str
    license: str
    parser: Parser
    refresh_every: timedelta = timedelta(hours=24)
    # Encabezados extra para la descarga (el Banco Mundial pide una llave pública).
    headers: tuple[tuple[str, str], ...] = ()
    # Sin fetch se descarga url tal cual.
    fetch: Fetcher | None = None
    # Para la verificación diaria: qué se agrega a url para pedir una muestra pequeña (una parte o una página).
    probe_suffix: str = ""
    # Si el archivo no cambia en este lapso, la verificación diaria avisa: la fuente pudo dejar de actualizarse (el SAT
    # dejó su dirección vieja sirviendo un listado congelado de 2025 cuando se mudó a Azure).
    stale_after: timedelta = timedelta(days=60)
    # Cómo empieza un archivo válido (sin espacios ni BOM, en minúsculas); vacío = solo se revisa que no sea HTML.
    starts_with: tuple[str, ...] = ()


# --- XML ------------------------------------------------------------------------------------------


def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def _xml(data: bytes) -> ET.Element:
    try:
        return _strip_ns(ET.fromstring(data))
    except ET.ParseError as ex:
        raise ValueError(f"El archivo no es un XML válido: {ex}") from None


def _text(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    found = el.findtext(path)
    return " ".join(found.split()) if found and found.strip() else None


def _join(*parts: str | None) -> str:
    return " ".join(p.strip() for p in parts if p and p.strip())


def _texts(el: ET.Element, path: str) -> list[str]:
    return [" ".join(x.text.split()) for x in el.findall(path) if x.text and x.text.strip()]


# Tipos de "identificación" de OFAC que no son documentos.
_OFAC_NOT_IDS = re.compile(r"website|email|gender|phone|digital currency|vessel|aircraft|organization|secondary|"
                           r"additional sanctions|executive order|effective date|listing date|subject to",
                           re.IGNORECASE)


def parse_ofac(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Formato clásico de OFAC (sdn.xml y consolidated.xml): <sdnEntry> con nombre, alias, fechas e identificaciones."""
    root = _xml(data)
    entries = root.findall(".//sdnEntry")
    if not entries:
        raise ValueError("No se encontraron registros <sdnEntry> en el archivo de OFAC.")
    for e in entries:
        uid = _text(e, "uid")
        kind = {"individual": EntryKind.PERSON, "entity": EntryKind.ORGANIZATION, "vessel": EntryKind.VESSEL}.get(
            (_text(e, "sdnType") or "").lower(), EntryKind.OTHER)
        name = _join(_text(e, "firstName"), _text(e, "lastName"))
        if not uid or not name:
            continue
        aliases = [
            _join(_text(a, "firstName"), _text(a, "lastName")) for a in e.findall("./akaList/aka")
            if (_text(a, "category") or "strong").lower() == "strong"
        ]
        ids = [
            _text(i, "idNumber") for i in e.findall("./idList/id")
            if _text(i, "idNumber") and not _OFAC_NOT_IDS.search(_text(i, "idType") or "")
        ]
        yield WatchlistRecord(
            source=source, external_id=uid, kind=kind, name=name, aliases=[a for a in aliases if a],
            birth_dates=_texts(e, "./dateOfBirthList/dateOfBirthItem/dateOfBirth"),
            nationalities=_texts(e, "./nationalityList/nationality/country") + _texts(e, "./citizenshipList/citizenship/country"),
            identifiers=[i for i in ids if i], programs=_texts(e, "./programList/program"),
            url=f"https://sanctionssearch.ofac.treas.gov/Details.aspx?id={uid}", notes=_text(e, "remarks"),
        )


def parse_un(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Lista consolidada del Consejo de Seguridad de la ONU (consolidated.xml)."""
    root = _xml(data)
    individuals, entities = root.findall(".//INDIVIDUAL"), root.findall(".//ENTITY")
    if not individuals and not entities:
        raise ValueError("No se encontraron registros INDIVIDUAL ni ENTITY en la lista de la ONU.")
    for node, kind, alias_tag in [(n, EntryKind.PERSON, "INDIVIDUAL_ALIAS") for n in individuals] + \
                                 [(n, EntryKind.ORGANIZATION, "ENTITY_ALIAS") for n in entities]:
        name = _join(*(_text(node, t) for t in ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")))
        data_id = _text(node, "DATAID") or _text(node, "REFERENCE_NUMBER")
        if not name or not data_id:
            continue
        aliases = []
        for a in node.findall(alias_tag):
            # Los alias de calidad baja ("Low") generan muchos falsos positivos.
            if (_text(a, "QUALITY") or "").lower() == "low":
                continue
            aliases += [x.strip() for x in (_text(a, "ALIAS_NAME") or "").split(";") if x.strip()]
        dates = [_text(d, "DATE") or _text(d, "YEAR") for d in node.findall("INDIVIDUAL_DATE_OF_BIRTH")]
        yield WatchlistRecord(
            source=source, external_id=data_id, kind=kind, name=name, aliases=aliases,
            birth_dates=[d for d in dates if d], nationalities=_texts(node, "NATIONALITY/VALUE"),
            identifiers=[x for x in (_text(d, "NUMBER") for d in node.findall("INDIVIDUAL_DOCUMENT")) if x],
            programs=[x for x in [_text(node, "UN_LIST_TYPE"), _text(node, "REFERENCE_NUMBER")] if x],
            listed_on=_text(node, "LISTED_ON"), notes=_text(node, "COMMENTS1"),
            url="https://main.un.org/securitycouncil/es/content/un-sc-consolidated-list",
        )


def parse_eu(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Lista consolidada de sanciones financieras de la UE (xmlFullSanctionsList_1_1)."""
    root = _xml(data)
    entries = root.findall(".//sanctionEntity")
    if not entries:
        raise ValueError("No se encontraron registros <sanctionEntity> en la lista de la UE.")
    for e in entries:
        code = ((e.find("subjectType").get("code") if e.find("subjectType") is not None else "") or "").lower()
        kind = {"person": EntryKind.PERSON, "enterprise": EntryKind.ORGANIZATION}.get(code, EntryKind.OTHER)
        names = []
        for n in e.findall("nameAlias"):
            whole = n.get("wholeName") or _join(n.get("firstName"), n.get("middleName"), n.get("lastName"))
            if whole and (n.get("strong", "true").lower() == "true" or not names):
                names.append(" ".join(whole.split()))
        logical_id = e.get("logicalId") or e.get("euReferenceNumber")
        if not names or not logical_id:
            continue
        dates = [b.get("birthdate") or b.get("year") for b in e.findall("birthdate")]
        yield WatchlistRecord(
            source=source, external_id=logical_id, kind=kind, name=names[0], aliases=names[1:],
            birth_dates=[d for d in dates if d],
            nationalities=[c.get("countryIso2Code") or c.get("countryDescription") for c in e.findall("citizenship")
                           if c.get("countryIso2Code") or c.get("countryDescription")],
            identifiers=[i.get("number") or i.get("latinNumber") for i in e.findall("identification")
                         if i.get("number") or i.get("latinNumber")],
            programs=sorted({r.get("programme") for r in e.findall("regulation") if r.get("programme")}),
            listed_on=e.get("designationDate"), notes=_text(e, "remark"),
            url="https://data.europa.eu/data/datasets/consolidated-list-of-persons-groups-and-entities-subject-to-eu-financial-sanctions",
        )


def parse_uk(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """UK Sanctions List de la FCDO (UK-Sanctions-List.xml), la lista única del Reino Unido desde enero de 2026."""
    root = _xml(data)
    designations = root.findall(".//Designation")
    if not designations:
        raise ValueError("No se encontraron registros <Designation> en la lista del Reino Unido.")
    for d in designations:
        uid = _text(d, "UniqueID")
        kind = {"individual": EntryKind.PERSON, "entity": EntryKind.ORGANIZATION, "ship": EntryKind.VESSEL}.get(
            (_text(d, "IndividualEntityShip") or "").lower(), EntryKind.OTHER)
        primary, aliases = None, []
        for n in d.findall("./Names/Name"):
            full = _text(n, "Name") or _join(*(_text(n, f"Name{i}") for i in range(1, 7)))
            if not full:
                continue
            if primary is None and "primary" in (_text(n, "NameType") or "").lower():
                primary = full
            else:
                aliases.append(full)
        primary = primary or (aliases.pop(0) if aliases else None)
        if not uid or not primary:
            continue
        yield WatchlistRecord(
            source=source, external_id=uid, kind=kind, name=primary, aliases=aliases,
            birth_dates=_texts(d, ".//IndividualDetails//DOB"), nationalities=_texts(d, ".//Nationalities/Nationality"),
            programs=_texts(d, ".//RegimeName"), listed_on=_text(d, "DateDesignated"),
            notes=_text(d, "OtherInformation"),
            url="https://www.gov.uk/government/publications/the-uk-sanctions-list",
        )


# --- CSV ------------------------------------------------------------------------------------------


def decode_text(data: bytes) -> str:
    """Los archivos del SAT y los que salen de Excel suelen venir en Windows-1252, no en UTF-8. Excel también guarda
    "texto Unicode" en UTF-16."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    if data[1:2] == b"\x00" and data[:4].count(b"\x00") >= 2:
        return data.decode("utf-16-le")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _header_key(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", ascii_fold(value)).split())


def _rows_after_header(text: str, required: Callable[[list[str]], bool]) -> tuple[list[str], Iterator[list[str]]]:
    """Algunos CSV traen líneas de título antes del encabezado: se busca la primera fila que lo parezca."""
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    for row in reader:
        keys = [_header_key(c) for c in row]
        if required(keys):
            return keys, reader
    raise ValueError("No se encontró la fila de encabezados del archivo.")


def _col(keys: list[str], *options: str, exact: bool = False) -> int | None:
    for opt in options:
        for i, k in enumerate(keys):
            if (k == opt) if exact else (k == opt or k.startswith(opt + " ") or f" {opt}" in f" {k}"):
                return i
    return None


def _cell(row: list[str], i: int | None) -> str:
    if i is None or i >= len(row) or not row[i]:
        return ""
    value = " ".join(row[i].split())
    # Excel deja "Column1", "Column2"… en celdas que venían vacías.
    return "" if value.startswith("Column") and value[6:].isdigit() else value


SAT_INFO_URL = "https://www.sat.gob.mx/minisitio/DatosAbiertos/contribuyentes_publicados.html"
# Desde 2026 el SAT publica sus listados en este almacenamiento; la dirección vieja (omawww.sat.gob.mx) da error.
SAT_FILES = "https://wu1agsprosta001.blob.core.windows.net/agsc-publicaciones/Datos_abiertos"

# Situaciones del 69-B que ya no son lista negra: el contribuyente desvirtuó la presunción o ganó en tribunales.
SAT_CLEARED = ("desvirtuado", "sentencia favorable")


def parse_sat_69b(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Listado completo del artículo 69-B del CFF (EFOS): presuntos y definitivos. Se omiten los desvirtuados."""
    keys, rows = _rows_after_header(decode_text(data), lambda k: "rfc" in k and any("nombre" in x for x in k))
    rfc, name = _col(keys, "rfc", exact=True), _col(keys, "nombre del contribuyente", "nombre")
    status = _col(keys, "situacion del contribuyente", "situacion")
    for row in rows:
        r, n, s = _cell(row, rfc).upper(), _cell(row, name), _cell(row, status)
        if not r or not n or any(c in ascii_fold(s) for c in SAT_CLEARED):
            continue
        yield WatchlistRecord(
            source=source, external_id=r, kind=EntryKind.ORGANIZATION if len(r) == 12 else EntryKind.PERSON,
            name=n, identifiers=[r], status=s or None, programs=["CFF art. 69-B"], url=SAT_INFO_URL,
        )


def parse_worldbank(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Empresas e individuos inhabilitados por el Banco Mundial (API de su página de debarred firms)."""
    try:
        payload = json.loads(data)
        rows = payload["response"]["ZPROCSUPP"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("Formato inesperado en la respuesta del Banco Mundial.") from None
    for row in rows:
        name = " ".join(str(row.get("SUPP_NAME") or "").split())
        sid = str(row.get("SUPP_ID") or name)
        if not name:
            continue
        aliases = [a.strip() for a in re.split(r";|\ba\.?k\.?a\.?\b|\bf\.?k\.?a\.?\b", str(row.get("ADD_SUPP_INFO") or ""),
                                                flags=re.IGNORECASE) if len(a.strip()) > 3]
        yield WatchlistRecord(
            source=source, external_id=sid, kind=EntryKind.OTHER, name=name, aliases=aliases,
            nationalities=[row["COUNTRY_NAME"]] if row.get("COUNTRY_NAME") else [],
            programs=[x for x in [row.get("DEBAR_REASON")] if x],
            listed_on=row.get("DEBAR_FROM_DATE"), status=f"Hasta {row['DEBAR_TO_DATE']}" if row.get("DEBAR_TO_DATE") else None,
            url="https://www.worldbank.org/en/projects-operations/procurement/debarred-firms",
        )


def _still_in_force(until: str, today: date | None = None) -> bool:
    """Una sanción con fecha de término ya pasada no es lista negra. Sin fecha (o "Ongoing") sigue vigente."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", until.strip())
    return not m or date(*map(int, m.groups())) >= (today or date.today())


def _bundle(parts: dict[str, bytes]) -> bytes:
    """Junta varios archivos descargados en un zip: la huella cubre todos y el lector recibe un solo contenido."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            # Fecha fija: el mismo contenido da el mismo zip y la misma huella, y no se reprocesa sin cambios.
            z.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), data)
    return out.getvalue()


def _unbundle(data: bytes) -> Iterator[tuple[str, bytes]]:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("Se esperaba el paquete con las partes de la lista.") from None
    for name in z.namelist():
        yield name, z.read(name)


# Lista consolidada del gobierno de EE. UU. (trade.gov). Las listas del Tesoro (SDN y no SDN) ya llegan completas
# desde OFAC: aquí se toman solo las de Comercio (BIS) y Estado (DDTC, no proliferación).
CSL_SKIP = "treasury department"


def parse_csl(data: bytes, source: str, today: date | None = None) -> Iterator[WatchlistRecord]:
    """Consolidated Screening List de trade.gov (CSV): Entity List, Denied Persons, Unverified, Military End User,
    ITAR Debarred y sanciones de no proliferación. Se omiten las órdenes vencidas."""
    keys, rows = _rows_after_header(decode_text(data), lambda k: "source" in k and "name" in k)
    col = {k: _col(keys, k, exact=True) for k in (
        "id", "source", "type", "name", "programs", "alt names", "dates of birth", "nationalities", "citizenships",
        "ids", "start date", "end date", "federal register notice", "source list url", "addresses", "remarks")}
    for row in rows:
        get = lambda f: _cell(row, col[f])  # noqa: E731
        name, origin = get("name"), get("source")
        if not name or not origin or CSL_SKIP in origin.lower() or not _still_in_force(get("end date"), today):
            continue
        births = [x.strip() for x in get("dates of birth").split(";") if x.strip()]
        kind = EntryKind.PERSON if births or get("type").lower() == "individual" else (
            EntryKind.ORGANIZATION if get("type").lower() == "entity" else EntryKind.OTHER)
        list_name = origin.split(" - ")[0]
        yield WatchlistRecord(
            source=source, external_id=get("id") or hashlib.sha1(f"{origin}|{name}".encode()).hexdigest(),
            kind=kind, name=name, aliases=[a.strip() for a in get("alt names").split(";") if a.strip()],
            birth_dates=births,
            nationalities=list(dict.fromkeys(x.strip() for x in f"{get('nationalities')};{get('citizenships')}"
                                             .split(";") if x.strip())),
            identifiers=[x.strip() for x in get("ids").split(";") if x.strip()][:20],
            programs=[x for x in [list_name, get("programs")] if x], listed_on=get("start date") or None,
            status=f"Hasta {get('end date')}" if get("end date") else None,
            url=get("source list url") or "https://www.trade.gov/consolidated-screening-list",
            notes="; ".join(x for x in (get("federal register notice"), get("addresses"), get("remarks")) if x) or None,
        )


# Supuestos del artículo 69 del CFF que se descargan (los condonados y reducciones no son lista negra).
SAT_69_PARTS = ("Firmes", "Exigibles", "No_localizados", "Cancelados", "Sentencias")


async def fetch_sat_69(get: Getter, url: str) -> bytes:
    base = url.rstrip("/")
    return _bundle({f"{p}.csv": await get(f"{base}/{p}.csv") for p in SAT_69_PARTS})


def parse_sat_69(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Contribuyentes incumplidos del artículo 69 del CFF: créditos firmes y exigibles, no localizados, créditos
    cancelados y sentencias. Un RFC que aparece en varios supuestos queda una vez con todos ellos."""
    found: dict[str, dict] = {}
    for _, part in _unbundle(data):
        keys, rows = _rows_after_header(decode_text(part), lambda k: "rfc" in k and any("razon social" in x for x in k))
        rfc, name, case = _col(keys, "rfc", exact=True), _col(keys, "razon social"), _col(keys, "supuesto")
        first = _col(keys, "fecha de primera publicacion", "fechas de primera publicacion", "fecha de publicacion")
        state = _col(keys, "entidad federativa")
        for row in rows:
            r, n = _cell(row, rfc).upper(), _cell(row, name)
            if not r or not n:
                continue
            item = found.setdefault(r, {"name": n, "cases": [], "first": _cell(row, first), "state": _cell(row, state)})
            c = _cell(row, case).capitalize()
            if c and c not in item["cases"]:
                item["cases"].append(c)
    for r, item in found.items():
        yield WatchlistRecord(
            source=source, external_id=r, kind=EntryKind.ORGANIZATION if len(r) == 12 else EntryKind.PERSON,
            name=item["name"], identifiers=[r], programs=["CFF art. 69"], status=", ".join(item["cases"])[:64] or None,
            listed_on=item["first"] or None, notes=item["state"] or None, url=SAT_INFO_URL,
        )


def parse_iadb(data: bytes, source: str, today: date | None = None) -> Iterator[WatchlistRecord]:
    """Empresas e individuos sancionados por el BID, con las inhabilitaciones cruzadas de otros bancos de desarrollo
    (Banco Mundial, BAsD, BERD, BAfD). Se omiten las sanciones ya terminadas."""
    keys, rows = _rows_after_header(decode_text(data), lambda k: "title" in k and "entity" in k)
    col = {k: _col(keys, k, exact=True) for k in (
        "title", "entity", "nationality", "country", "from", "to", "prohibited practice", "source")}
    for row in rows:
        get = lambda f: _cell(row, col[f])  # noqa: E731
        name, until = get("title"), get("to")
        if not name or not _still_in_force(until, today):
            continue
        since = get("from")[:10]
        entity = get("entity").lower()
        yield WatchlistRecord(
            # El _id del portal cambia cuando se recarga la tabla: la llave sale de los datos de la sanción.
            source=source, external_id=hashlib.sha1(f"{name}|{entity}|{since}|{get('source')}".encode()).hexdigest(),
            kind=EntryKind.PERSON if entity == "individual" else EntryKind.ORGANIZATION if entity == "firm"
            else EntryKind.OTHER,
            name=name, nationalities=list(dict.fromkeys(x for x in (get("nationality"), get("country")) if x)),
            programs=[x for x in (get("source"), get("prohibited practice")) if x], listed_on=since or None,
            status="Vigente" if not until or until.lower() == "ongoing" else f"Hasta {until[:10]}",
            url="https://www.iadb.org/en/who-we-are/transparency/sanctions-system/sanctioned-firms-and-individuals",
        )


FBI_PAGE = 50
# Carteles de personas buscadas (no los de desaparecidos, víctimas o solicitudes de información).
FBI_POSTERS = {"default", "ten", "terrorist", "fraudster", "crimes-against-children"}
FBI_NOT_WANTED = ("missing", "unidentified", "seeking information", "vicap", "kidnapping", "victim")
FBI_UNNAMED = re.compile(r"\b(unknown|unidentified|john doe|jane doe|subjects?|suspects?)\b", re.IGNORECASE)
FBI_CLOSED = ("captured", "located", "recovered", "surrendered", "deceased")


async def fetch_fbi(get: Getter, url: str) -> bytes:
    """La API del FBI entrega 50 carteles por página: se recorren todas y se devuelven juntas."""
    items: list = []
    sep = "&" if "?" in url else "?"
    for page in itertools.count(1):
        payload = json.loads(await get(f"{url}{sep}pageSize={FBI_PAGE}&page={page}"))
        batch = payload.get("items") or []
        items += batch
        if not batch or len(items) >= int(payload.get("total") or 0) or page >= 200:
            break
    return json.dumps(items, ensure_ascii=False).encode()


def parse_fbi(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Personas buscadas por el FBI (api.fbi.gov/wanted). Se omiten carteles sin nombre y los ya cerrados."""
    try:
        items = json.loads(data)
        if isinstance(items, dict):
            items = items["items"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("Formato inesperado en la respuesta del FBI.") from None
    for i in items:
        title = " ".join(str(i.get("title") or "").split(" - ")[0].split())
        subjects = [str(s) for s in i.get("subjects") or []]
        if (not title or not i.get("uid") or i.get("person_classification") != "Main"
                or i.get("poster_classification") not in FBI_POSTERS or FBI_UNNAMED.search(title)
                or any(b in s.lower() for s in subjects for b in FBI_NOT_WANTED)
                or str(i.get("status") or "").lower() in FBI_CLOSED):
            continue
        aliases = []
        for a in i.get("aliases") or []:
            for x in str(a).split(","):
                x = x.strip()
                # Los apodos entre comillas ("Mano") solos generan muchos falsos positivos.
                if len(x) > 3 and not x.startswith(('"', "“")) and x.lower() != title.lower():
                    aliases.append(x)
        yield WatchlistRecord(
            source=source, external_id=str(i["uid"]), kind=EntryKind.PERSON, name=title, aliases=aliases,
            birth_dates=[str(d) for d in i.get("dates_of_birth_used") or []],
            nationalities=[i["nationality"]] if i.get("nationality") else [],
            programs=subjects or ["FBI Most Wanted"], listed_on=(i.get("publication") or "")[:10] or None,
            url=i.get("url") or "https://www.fbi.gov/wanted",
            notes=" ".join(re.sub(r"<[^>]+>", " ", i.get("caution") or "").split())[:2000] or None,
        )


def xlsx_rows(data: bytes) -> Iterator[list[str]]:
    """Filas de la primera hoja de un .xlsx, sin dependencias: el archivo es un zip con XML."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("El archivo no es un Excel (.xlsx).") from None
    tag = lambda el: el.tag.split("}", 1)[-1]  # noqa: E731
    text = lambda el: "".join(t.text or "" for t in el.iter() if tag(t) == "t")  # noqa: E731
    shared = [text(si) for si in ET.fromstring(z.read("xl/sharedStrings.xml"))] \
        if "xl/sharedStrings.xml" in z.namelist() else []
    sheets = sorted((n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    if not sheets:
        raise ValueError("El Excel no trae hojas.")
    for _, row in ET.iterparse(io.BytesIO(z.read(sheets[0]))):
        if tag(row) != "row":
            continue
        cells: dict[int, str] = {}
        for c in row:
            ref = re.match(r"[A-Z]+", c.get("r", "")) or None
            index = 0
            for ch in ref.group() if ref else "":
                index = index * 26 + ord(ch) - 64
            index = index - 1 if ref else len(cells)
            value = next((x.text or "" for x in c if tag(x) == "v"), None)
            if value is None:
                value = next((text(x) for x in c if tag(x) == "is"), "")
            if c.get("t") == "s" and value:
                value = shared[int(value)]
            cells[index] = value
        row.clear()
        yield [cells.get(i, "") for i in range(max(cells) + 1)] if cells else []


def _excel_date(value: str) -> str:
    """Excel guarda algunas fechas como número de días desde 1899-12-30."""
    if re.fullmatch(r"\d{5}(\.0+)?", value):
        return (date(1899, 12, 30) + timedelta(days=int(float(value)))).isoformat()
    return value


def parse_dfat(data: bytes, source: str) -> Iterator[WatchlistRecord]:
    """Lista consolidada de sanciones de Australia (DFAT). Cada persona o entidad trae una fila por nombre: la
    referencia "12" es el nombre principal y "12a", "12b"… sus alias. Se omiten los alias débiles y los buques."""
    rows = xlsx_rows(data)
    keys = None
    for row in rows:
        k = [_header_key(c) for c in row]
        if "reference" in k and any(x.startswith("name of individual") for x in k):
            keys = k
            break
    if keys is None:
        raise ValueError("No se encontró la fila de encabezados de la lista de Australia.")
    col = {k: _col(keys, k) for k in (
        "reference", "name of individual or entity", "type", "name type", "alias strength", "date of birth",
        "citizenship", "committees", "listing information", "additional information")}
    found: dict[str, dict] = {}
    for row in rows:
        get = lambda f: _cell(row, col[f])  # noqa: E731
        ref, name, kind = get("reference"), get("name of individual or entity"), get("type").lower()
        if not ref or not name or kind == "vessel":
            continue
        base = re.sub(r"[a-z]+$", "", ref.strip(), flags=re.IGNORECASE)
        item = found.get(base)
        if item is None:
            item = found[base] = {"name": None, "aliases": [], "kind": kind, "births": [], "citizenship": [],
                                  "programs": [], "listed": get("listing information"),
                                  "notes": get("additional information")}
        primary = get("name type").lower().startswith("primary") or ref.strip() == base
        if primary and item["name"] is None:
            item["name"] = name
        elif get("alias strength").lower() != "weak" and name not in item["aliases"]:
            item["aliases"].append(name)
        for field, cell in (("births", "date of birth"), ("citizenship", "citizenship")):
            for x in get(cell).split(","):
                x = _excel_date(x.strip()) if field == "births" else x.strip()
                if x and x not in item[field]:
                    item[field].append(x)
        if get("committees") and get("committees") not in item["programs"]:
            item["programs"].append(get("committees"))
    for base, item in found.items():
        name = item["name"] or (item["aliases"].pop(0) if item["aliases"] else None)
        if not name:
            continue
        yield WatchlistRecord(
            source=source, external_id=base,
            kind=EntryKind.PERSON if item["kind"] == "individual" else EntryKind.ORGANIZATION if item["kind"] == "entity"
            else EntryKind.OTHER,
            name=name, aliases=[a for a in item["aliases"] if a != name], birth_dates=item["births"][:10],
            nationalities=item["citizenship"], programs=item["programs"],
            notes=item["listed"] or item["notes"] or None,
            url="https://www.dfat.gov.au/international-relations/security/sanctions/consolidated-list",
        )


# Encabezados que acepta una lista propia. Se comparan sin acentos ni mayúsculas.
CUSTOM_COLUMNS = {
    "name": ("nombre completo", "nombre", "name", "razon social", "denominacion"),
    "given": ("nombres", "nombre s"),
    "last1": ("apellido paterno", "primer apellido", "paterno"),
    "last2": ("apellido materno", "segundo apellido", "materno"),
    "kind": ("tipo de persona", "tipo persona", "tipo", "type"),
    "aliases": ("alias", "aliases", "aka"),
    "birth": ("fecha de nacimiento", "nacimiento", "birth date", "date of birth", "dob"),
    "nationality": ("nacionalidad", "nationality", "pais", "country"),
    "rfc": ("rfc",),
    "curp": ("curp",),
    "id": ("id", "id num", "folio", "clave", "identificador"),
    "list": ("list", "lista"),
    "position": ("cargo", "puesto", "position"),
    "agency": ("dependencia", "institucion", "entidad", "organismo", "department"),
    "reason": ("motivo", "programa", "program", "observaciones", "notas"),
    "location": ("location", "ubicacion", "estado", "municipio"),
    "listed_on": ("publication date", "fecha de publicacion", "fecha de alta"),
    "status": ("status", "estatus", "situacion"),
    "url": ("url", "enlace", "liga", "fuente"),
}
# Columnas que traen algunos archivos exportados de búsquedas y que no describen a la persona.
_IGNORED_SUFFIX = " similarity"


def _custom_rows(data: bytes, legacy: str | None = None) -> tuple[list[str], Iterable[list[str]]]:
    """Encabezados y filas de un CSV o de un JSON (lista de objetos, {"results": [...]} o un objeto por línea)."""
    text = decode_text(data).strip()
    if legacy and not any(line.count("|") >= 3 for line in text.splitlines()[:50]):
        first = next(csv.reader(io.StringIO(text[:4096])), [])
        if not any(_header_key(c).startswith(("nombre", "name", "razon social")) for c in first):
            return _legacy_rows(text, LEGACY_LAYOUTS[legacy])
    if text[:1] in "[{":
        try:
            payload = json.loads(text)
        except ValueError:
            payload = [json.loads(line) for line in text.splitlines() if line.strip()]
        if isinstance(payload, dict):
            payload = next((v for v in payload.values() if isinstance(v, list)), [payload])
        items = [x for x in payload if isinstance(x, dict)]
        if not items:
            raise ValueError("El JSON no trae una lista de registros.")
        names = list(dict.fromkeys(k for item in items for k in item))

        def value(v) -> str:
            if v is None:
                return ""
            if isinstance(v, list):
                return "; ".join(value(x) for x in v if x is not None)
            if isinstance(v, dict):
                return "; ".join(value(x) for x in v.values() if x is not None)
            return str(v)

        return [_header_key(n) for n in names], ([value(item.get(n)) for n in names] for item in items)
    is_header = lambda k: any(x.startswith(("nombre", "name", "razon social")) for x in k)  # noqa: E731
    lines = [line for line in text.splitlines() if line.strip()]
    if any(line.count("|") >= 3 for line in lines[:50]):
        # Separado por "|". Si trae encabezado se usa; si no, las columnas van en el orden fijo del archivo PEP.
        # Las líneas sin "|" (títulos, notas al final) se ignoran.
        # Algunas exportaciones cierran cada línea con una coma de más ("...|MX|0,").
        rows = csv.reader((line.rstrip().removesuffix(",") for line in lines if line.count("|") >= 3), delimiter="|",
                          quoting=csv.QUOTE_NONE)
        first = next(rows)
        keys = [_header_key(c) for c in first]
        if is_header(keys):
            return keys, rows
        sample = [first, *itertools.islice(rows, 200)]
        return list(_pipe_layout(sample)), itertools.chain(sample, rows)
    return _rows_after_header(text, is_header)


LOOKS_LIKE_DATE = re.compile(r"\d{1,4}[/-]\d{1,2}[/-]\d{1,4}")
# RFC de persona física (13) o moral (12): letras, fecha aaMMdd y homoclave.
LOOKS_LIKE_RFC = re.compile(r"[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}")
LOOKS_LIKE_CURP = re.compile(r"[A-Z]{4}\d{6}[HMX][A-Z]{5}[A-Z0-9]\d")

# El archivo PEP marca el estatus con 1 (activo) o 0 (inactivo: ya no ocupa el cargo, pesa la mitad en el índice).
STATUS_CODES = {"1": "Activo", "0": "Inactivo"}

# Orden de las columnas en los archivos PEP sin encabezado separados por "|" (los mismos campos de referencia del
# archivo PEP: name, position, department, rfc, birth_date, nationality, status).
PIPE_LAYOUT = ("nombre", "cargo", "dependencia", "rfc", "fecha de nacimiento", "nacionalidad", "status")
# El archivo de PEP internacionales: nombre|fecha de nacimiento|cargo|país|estatus|(vacía)|dependencia.
PIPE_LAYOUT_INTL = ("nombre", "fecha de nacimiento", "cargo", "nacionalidad", "status", "", "dependencia")


def _pipe_layout(sample: list[list[str]]) -> tuple[str, ...]:
    """Cuál de los dos órdenes trae el archivo: se ve en qué columna vienen el país (dos letras) y el estatus."""
    def votes(country: int, status: int) -> int:
        return sum(1 for r in sample if len(r) > status and re.fullmatch(r"[A-Za-z]{2}", r[country].strip())
                   and r[status].strip().removesuffix(",") in STATUS_CODES)
    return PIPE_LAYOUT_INTL if votes(3, 4) > votes(5, 6) else PIPE_LAYOUT


# --- Archivos de la versión anterior de minOS ------------------------------------------------------
# Se llaman lirXXXddmmaaaa.csv (XXX es el acrónimo de la lista), no traen encabezado y van todos los campos entre
# comillas. Las columnas de cada lista son las del layout de "Listas Negras Totales" (hoja Global Lists), revisadas
# contra los archivos reales del 18/11/2026. Una persona con varios alias ocupa una fila por alias.
# Varios campos pueden ir a "motivo" o a "ubicacion": se juntan en ese orden.
LEGACY_FILE = re.compile(r"(?:^|[\\/])lir([a-z]{3,4})\d{8}(?:\.[a-z]+)?$", re.IGNORECASE)
_N, _A, _T, _B, _C, _R = "nombre", "alias", "tipo", "fecha de nacimiento", "nacionalidad", "rfc"
_P, _D, _M, _U, _S = "cargo", "dependencia", "motivo", "ubicacion", "status"
LEGACY_LAYOUTS: dict[str, tuple[str, ...]] = {
    "apa": (_N, _U, _C, _M, _S),                      # Patriot Act: nombre, dirección, país, regulación
    "atf": (_N, _A, _M, _U, _S),                      # ATF: nombre, alias, delito, distrito
    "bam": (_N, _U, _C, _M, _S),                      # Banco Mundial: nombre, dirección, país, inhabilitación
    "bid": (_N, _T, _M, _C, _M, _M, _S),              # BID: nombre, tipo, observaciones, país, periodo, causas
    "bis": (_N, _T, _M, _C, _S),                      # BIS: nombre, tipo, programa, país
    "boe": (_N, _B, _C, _M, _S),                      # Bank of England: nombre, nacimiento, país, programa
    "bsn": (_N, _C, _M, _M, _M, _S),                  # ISN: nombre, país, imposición, vigencia, referencia
    "cia": (_N, _P, _C, _S),                          # CIA (jefes de Estado y gabinetes): nombre, cargo, país
    "cor": (_N, _P, _U, _S),                          # Corredores públicos: nombre, plaza, estado
    "dea": (_N, _A, _B, _C, _S),
    "dfa": (_N, _T, _B, _C, _S),
    "don": (_N, _R, _M, _U, _C, _S),                  # Donatarias: nombre, RFC, representante legal, estado
    "dtc": (_N, _B, _M, _C, _S),                      # DDTC: nombre, nacimiento, referencia, país
    "epa": (_N, _A, _B, _C, _S),
    "eun": (_N, _B, _C, _M, _S),                      # UE: nombre, nacimiento, país, programa
    "fbi": (_N, _A, _B, _C, _S),
    "fps": (_N, _M, _D, _D, _M, _S),                  # Servidores públicos sancionados: causa, autoridad, dependencia, periodo
    "fse": (_N, _A, _C, _M, _S),
    "ice": (_N, _B, _M, _C, _S),                      # ICE: nombre, nacimiento, delito, país
    "itp": (_N, _A, _B, _C, _S),                      # Interpol
    "kpn": (_N, _A, _B, _P, _U, _U, _C, _M, _M, _S, _R),  # Kingpin, mismo layout que OFAC
    "lmw": (_N, _A, _M, _C, _S),
    "mem": (_N, _P, _C, _S, "fecha de alta"),         # Misiones extranjeras: nombre, cargo, país, estatus, alta
    "nor": (_N, _R, _P, _U, _C, _S),                  # Notarios: nombre, RFC, notaría, estado
    "not": (_N, _R, _P, _U, _C, _S),
    "ofc": (_N, _A, _B, _P, _U, _U, _C, _M, _M, _S, _R),  # OFAC: ..., dirección, ciudad, país, observaciones, programa
    "onu": (_N, _A, _B, _C, _S, _R),
    "pap": (_N, _A, _P, _B, _C, _S),                  # Alto perfil: nombre, alias, profesión, nacimiento, país
    "pcs": (_N, "id", _M, _M, _S),                    # Proveedores sancionados: nombre, expediente, procedimiento, ley
    "pgj": (_N, _A, _U, _C, _S),
    "pgr": (_N, _A, _M, _C, _S),
    "pis": (_N, _A, _B, _C, _S),
    "ppe": (_N, _P, _D, _B, _R, _S),                  # PEP nacionales
    "ppf": (_N, _B, _P, _S, _R, _D),                  # Funcionarios que no son PEP
    "ppi": (_N, _B, _P, _C, _S, _R, _D),              # PEP internacionales
    "ppx": (_N, _B, _P, _S, _R, _D),                  # Ex PEP
    "sat": (_N, _R, _T, _M, _S),                      # SAT 69: nombre, RFC, M/F, supuesto
    "satb": (_N, _R, _M, _S),                         # SAT 69-B: nombre, RFC, situación
    "ssi": (_N, _A, _C, _M, _S),
    "usm": (_N, _A, _M, _C, _S),
}
# Tipos de persona del SAT en una letra.
_LEGACY_KIND = {"m": "moral", "f": "fisica"}
# Fechas desconocidas: "00/00/0000"; con solo el año: "00/00/1964".
_UNKNOWN_DAY = re.compile(r"00[/-]00[/-](\d{4})")


def legacy_code(file_name: str | None) -> str | None:
    """Acrónimo de la lista si el archivo es de la versión anterior de minOS (lirppe18112026.csv → ppe)."""
    m = LEGACY_FILE.search((file_name or "").strip())
    code = m and m.group(1).lower()
    return code if code in LEGACY_LAYOUTS else None


def _legacy_rows(text: str, layout: tuple[str, ...]) -> tuple[list[str], Iterator[list[str]]]:
    keys = list(dict.fromkeys(f for f in layout if f))

    def merged(row: list[str]) -> list[str]:
        values: dict[str, list[str]] = {k: [] for k in keys}
        for field, cell in zip(layout, row):
            cell = " ".join(cell.split())
            if field and cell and not (cell.startswith("Column") and cell[6:].isdigit()):
                values[field].append(cell)
        if values.get(_T) and values[_T][0].lower() in _LEGACY_KIND:
            values[_T] = [_LEGACY_KIND[values[_T][0].lower()]]
        if values.get(_B):
            birth = values[_B][0]
            values[_B] = [] if birth.startswith("00/00/0000") else [_UNKNOWN_DAY.sub(r"\1", birth)]
        return [" · ".join(values[k]) for k in keys]

    def rows() -> Iterator[list[str]]:
        # Las filas seguidas de la misma persona que solo cambian en el alias son una sola persona.
        alias = keys.index(_A) if _A in keys else None
        current: list[str] | None = None
        aliases: list[str] = []
        for raw in csv.reader(io.StringIO(text)):
            if not any(c.strip() for c in raw):
                continue
            row = merged(raw)
            if alias is None:
                yield row
                continue
            same = current is not None and row[:alias] + row[alias + 1:] == current[:alias] + current[alias + 1:]
            if not same:
                if current is not None:
                    yield current[:alias] + ["; ".join(aliases)] + current[alias + 1:]
                current, aliases = row, []
            if row[alias] and row[alias] not in aliases:
                aliases.append(row[alias])
        if current is not None:
            yield current[:alias] + ["; ".join(aliases)] + current[alias + 1:]

    return keys, rows()


def parse_custom_csv(data: bytes, source: str, file_name: str | None = None) -> Iterator[WatchlistRecord]:
    """Lista propia (PEP, lista de la UIF para sujetos obligados, sancionados de la SESNA, etc.) en CSV o JSON.

    Necesita una columna de nombre ("nombre"/"name", o "nombre(s)" + "apellido paterno" + "apellido materno"); las
    demás son opcionales: tipo, alias (separados por ;), fecha de nacimiento, nacionalidad, RFC, CURP, id, lista,
    cargo, dependencia, motivo o programa, ubicación, fecha de publicación, estatus y URL.

    Los archivos de la versión anterior de minOS (lirXXXddmmaaaa.csv, sin encabezado) se leen con el layout de su
    lista, que se toma del nombre del archivo.
    """
    keys, rows = _custom_rows(data, legacy_code(file_name))
    keys = ["" if k.endswith(_IGNORED_SUFFIX) else k for k in keys]
    cols = {field: _col(keys, *options, exact=True) for field, options in CUSTOM_COLUMNS.items()}
    # Encabezados más largos, como "Nombre del servidor público" o "Fecha de nacimiento (dd/mm/aaaa)".
    for field in ("name", "birth", "nationality", "position", "agency"):
        if cols[field] is None and not (field == "name" and cols["given"] is not None):
            cols[field] = _col(keys, *CUSTOM_COLUMNS[field])
    if cols["name"] is None and cols["given"] is None:
        raise ValueError("No se encontró la columna con el nombre (nombre, name o nombre(s) + apellidos).")
    seen: set[str] = set()
    for number, row in enumerate(rows, start=1):
        get = lambda f: _cell(row, cols[f])  # noqa: E731
        name = get("name") or _join(get("given"), get("last1"), get("last2"))
        if not name:
            continue
        rfc, curp, birth = get("rfc").upper(), get("curp").upper(), get("birth")
        # En el archivo PEP nacional real unas 19 mil filas traen la fecha de nacimiento en la columna del RFC y el
        # RFC en la de la fecha. Se acomoda por contenido: una fecha nunca es RFC y un RFC nunca es fecha.
        if LOOKS_LIKE_DATE.fullmatch(rfc) and not LOOKS_LIKE_DATE.fullmatch(birth):
            rfc, birth = birth.upper() if LOOKS_LIKE_RFC.fullmatch(birth.upper()) else "", rfc
        elif LOOKS_LIKE_RFC.fullmatch(birth.upper()) and not rfc:
            rfc, birth = birth.upper(), ""
        kind_text = ascii_fold(get("kind"))
        if any(w in kind_text for w in ("moral", "empresa", "entidad", "organizacion", "company", "entity", "firma")) or len(rfc) == 12:
            kind = EntryKind.ORGANIZATION
        elif any(w in kind_text for w in ("fisica", "persona", "individu", "person")) or curp or len(rfc) == 13:
            kind = EntryKind.PERSON
        else:
            kind = EntryKind.OTHER
        position = _join(get("position"), f"({get('agency')})" if get("agency") else None)
        # Sin id, RFC ni CURP, la misma persona aparece una vez por cada cargo: el cargo entra en la llave para que
        # no dependa del orden de las filas y la lista del día siguiente conserve las mismas llaves.
        # Con RFC o CURP también: una misma persona puede tener dos cargos en la lista con el mismo RFC.
        cargo = f"|{hashlib.sha1(ascii_fold(position).encode()).hexdigest()[:12]}" if position else ""
        external = get("id") or ((curp or rfc) + cargo if curp or rfc else f"{ascii_fold(name)}|{birth}{cargo}")
        if external in seen:
            external = f"{external}#{number}"
        seen.add(external)
        yield WatchlistRecord(
            source=source, external_id=external[:200], kind=kind, name=name,
            aliases=[a.strip() for a in re.split(r"[;|]", get("aliases")) if a.strip() and a.strip() != name],
            birth_dates=[birth] if birth else [],
            nationalities=[get("nationality")] if get("nationality") else [],
            identifiers=[x for x in (rfc, curp) if x],
            programs=[x for x in (get("list"), position, get("reason")) if x],
            listed_on=get("listed_on") or None,
            status=STATUS_CODES.get(get("status").rstrip(",;}]) "), get("status")) or None,
            url=get("url") or None,
            notes=get("location") or None,
        )


# --- Catálogo -------------------------------------------------------------------------------------

OFFICIAL_SOURCES: dict[str, OfficialSource] = {s.slug: s for s in [
    OfficialSource(
        "ofac-sdn", "OFAC: Specially Designated Nationals (SDN)", "Departamento del Tesoro de EE. UU.",
        Category.SANCTIONS, "https://www.treasury.gov/ofac/downloads/sdn.xml",
        "https://sanctionssearch.ofac.treas.gov/", "Dominio público (gobierno de EE. UU.).", parse_ofac,
        timedelta(hours=6),
        starts_with=("<",),
    ),
    OfficialSource(
        "ofac-cons", "OFAC: lista consolidada (no SDN)", "Departamento del Tesoro de EE. UU.",
        Category.SANCTIONS, "https://www.treasury.gov/ofac/downloads/consolidated/consolidated.xml",
        "https://ofac.treasury.gov/consolidated-sanctions-list-non-sdn-lists", "Dominio público (gobierno de EE. UU.).",
        parse_ofac, timedelta(hours=6),
        starts_with=("<",),
    ),
    OfficialSource(
        "un-sc", "ONU: lista consolidada del Consejo de Seguridad", "Consejo de Seguridad de las Naciones Unidas",
        Category.SANCTIONS, "https://scsanctions.un.org/resources/xml/en/consolidated.xml",
        "https://main.un.org/securitycouncil/es/content/un-sc-consolidated-list",
        "Información pública de la ONU; citar la fuente.", parse_un,
        starts_with=("<",),
    ),
    OfficialSource(
        "eu-fsf", "UE: sanciones financieras consolidadas", "Comisión Europea",
        Category.SANCTIONS,
        "https://webgate.ec.europa.eu/fsd/fsf/public/files/xmlFullSanctionsList_1_1/content?token=dG9rZW4tMjAxNw",
        "https://data.europa.eu/data/datasets/consolidated-list-of-persons-groups-and-entities-subject-to-eu-financial-sanctions",
        "Reutilización permitida citando la fuente (Decisión 2011/833/UE).", parse_eu,
        starts_with=("<",),
    ),
    OfficialSource(
        "uk-fcdo", "Reino Unido: UK Sanctions List", "Foreign, Commonwealth & Development Office",
        Category.SANCTIONS, "https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.xml",
        "https://www.gov.uk/government/publications/the-uk-sanctions-list",
        "Open Government Licence v3.0; citar la fuente.", parse_uk,
        starts_with=("<",),
    ),
    OfficialSource(
        "sat-69b", "SAT: artículo 69-B (EFOS presuntos y definitivos)", "Servicio de Administración Tributaria",
        Category.TAX, f"{SAT_FILES}/Documents_AGAFF/Listado_completo_69-B.csv", SAT_INFO_URL,
        "Información pública del SAT (art. 69-B del CFF).", parse_sat_69b,
    ),
    OfficialSource(
        "sat-69", "SAT: artículo 69 (contribuyentes incumplidos)", "Servicio de Administración Tributaria",
        # Carpeta con los listados por supuesto: créditos firmes y exigibles, no localizados, cancelados y sentencias.
        Category.TAX, f"{SAT_FILES}/Documents_AGR", SAT_INFO_URL,
        "Información pública del SAT (art. 69 del CFF).", parse_sat_69, fetch=fetch_sat_69,
        probe_suffix="/Firmes.csv",
    ),
    OfficialSource(
        "worldbank", "Banco Mundial: empresas e individuos inhabilitados", "Grupo Banco Mundial",
        Category.DEBARMENT, "https://apigwproxy.worldbank.org/sanctionsList/v1/sanctionsList",
        "https://www.worldbank.org/en/projects-operations/procurement/debarred-firms",
        "Información pública del Banco Mundial; citar la fuente.", parse_worldbank,
        # Solo se descarga si se configura MINOS_WATCHLISTS__WORLDBANK_API_KEY.
        headers=(("apikey", "{worldbank_api_key}"),),
        starts_with=("{",),
    ),
    OfficialSource(
        "us-csl", "EE. UU.: lista consolidada de Comercio y Estado (BIS, DDTC, no proliferación)",
        "International Trade Administration (trade.gov)", Category.SANCTIONS,
        "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.csv",
        "https://www.trade.gov/consolidated-screening-list", "Dominio público (gobierno de EE. UU.).", parse_csl,
    ),
    OfficialSource(
        "iadb", "BID: empresas e individuos sancionados", "Banco Interamericano de Desarrollo", Category.DEBARMENT,
        "https://data.iadb.org/datastore/dump/cd0bd9ac-18c6-44bc-8592-9be468c2efd9",
        "https://www.iadb.org/en/who-we-are/transparency/sanctions-system/sanctioned-firms-and-individuals",
        "Datos abiertos del BID; citar la fuente.", parse_iadb,
    ),
    OfficialSource(
        "fbi-wanted", "FBI: personas más buscadas", "Federal Bureau of Investigation", Category.OTHER,
        "https://api.fbi.gov/wanted/v1/list", "https://www.fbi.gov/wanted",
        "Dominio público (gobierno de EE. UU.).", parse_fbi, fetch=fetch_fbi,
        probe_suffix="?pageSize=1", starts_with=("{",),
    ),
    OfficialSource(
        "au-dfat", "Australia: lista consolidada de sanciones (DFAT)", "Department of Foreign Affairs and Trade",
        Category.SANCTIONS, "https://www.dfat.gov.au/sites/default/files/Australian_Sanctions_Consolidated_List.xlsx",
        "https://www.dfat.gov.au/international-relations/security/sanctions/consolidated-list",
        "Información pública del gobierno de Australia; citar la fuente.", parse_dfat,
        starts_with=("pk",),
    ),
]}
