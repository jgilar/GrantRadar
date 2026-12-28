"""Crawler de la Base de Datos Nacional de Subvenciones (BDNS).

BDNS es un **registro**, no una web que raspar: por ley toda subvención
estatal, autonómica y local pasa por aquí, con campos estructurados. Eso
permite filtrar región, elegibilidad y plazo de forma DETERMINISTA, sin gastar
una sola llamada LLM.

API pública sin autenticación, verificada en vivo el 2026-08-10:

- `GET /api/convocatorias/busqueda?vpd=GE&fechaDesde=DD/MM/YYYY&fechaHasta=…`
  Lista ligera y paginada: `numeroConvocatoria`, `descripcion`, `fechaRecepcion`
  y `nivel1/nivel2/nivel3` planos. Acepta filtros de servidor: `regiones`
  (repetible) y `tipoAdministracion` (C=estatal, A=autonómica, L=local).
  Medido sobre 71 días: sin filtro 14.560 registros; `regiones=39..44` (CLM y
  sus 5 provincias) 962; `tipoAdministracion=C` 351. El parámetro
  `beneficiarios` **se ignora** — la elegibilidad hay que sacarla del detalle.

- `GET /api/convocatorias?vpd=GE&numConv=<código>`
  Detalle: `organo{nivel1,2,3}`, `tiposBeneficiarios[]`, `descripcionFinalidad`,
  `fechaInicioSolicitud`, `fechaFinSolicitud`, `abierto`, `tipoConvocatoria`,
  `presupuestoTotal`, `urlBasesReguladoras`, `sedeElectronica`.

  Y tres campos más que la primera versión ignoraba y resultaron ser los que
  llevan el plazo cuando `fechaFinSolicitud` viene vacía (verificado el
  2026-08-11 sobre las 120 convocatorias de CLM de los últimos 60 días):

  - `textFin` / `textInicio` — el plazo REDACTADO («15 días hábiles desde el día
    siguiente a su publicación en el DOCM»). De las 72 sin `fechaFinSolicitud`,
    71 traen `textFin`; la mayoría con la coletilla «Sin plazo de solicitud»
    —son las nominativas, que ya cae `is_competitive`— pero las que sí tienen
    plazo lo dicen aquí. Gratis y sin descargar nada.
  - `documentos[]` — el texto de la CONVOCATORIA (`id` + `nombreFic`),
    descargable por `document_url()`. Presente en las 72. Es el documento que
    fija la fecha; `urlBasesReguladoras` no, porque las bases reguladoras
    remiten a la convocatoria en vez de fijar plazo.
  - `anuncios[]` — el anuncio en el diario oficial, con `datPublicacion`. Solo
    aparece en una minoría (1 de 72), pero es la fecha exacta desde la que
    cuentan los plazos relativos.

  Ojo con `urlBasesReguladoras`: no siempre es una URL. Ver `normalize_registry_url`.

El endpoint viejo `/convocatorias/ultimas` **no** servía: devuelve el organismo
plano (no el dict `organo` que se parseaba) y sin `fechaPublicacion`, así que
todas las opportunities entraban con `organism=None` y el lookback nunca se
aplicaba.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.dedupe import fingerprint as make_fingerprint
from grant_radar.crawler.docm import bdns_identificador
from grant_radar.deadline.rules import parse_api_date
from grant_radar.observability.trace import trace, trace_key

log = structlog.get_logger(__name__)

BDNS_API_BASE = "https://www.infosubvenciones.es/bdnstrans/api"
BDNS_DETAIL_BASE = "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria"
# Descarga de un documento del detalle por su `documentos[].id`. Verificado en
# vivo el 2026-08-11: responde el PDF con `content-type: application/octet-stream`.
BDNS_DOCUMENT_URL = f"{BDNS_API_BASE}/convocatorias/documentos"


def document_url(document_id: int | str) -> str:
    """URL de descarga de un documento del registro."""
    return f"{BDNS_DOCUMENT_URL}?idDocumento={document_id}"


# Valores que el registro mete en `urlBasesReguladoras` y que NO son una URL:
# el nombre del diario donde se publicó, o directamente que no hay bases. Se
# miran normalizados (sin tildes, en minúsculas) y por igualdad, no por
# `in`: «boe» como subcadena aparece dentro de dominios legítimos.
_NOT_A_URL: frozenset[str] = frozenset({
    "docm", "boe", "bop", "boc", "bocm", "dogv", "no procede", "no existe",
    "pendiente", "sin determinar", "n/a", "na", "-", "no",
})


def normalize_registry_url(value: str | None) -> str | None:
    """Convierte en URL usable lo que el registro pone en un campo de URL.

    Tres cosas distintas llegan por aquí y solo una es una URL:

    1. Una URL de verdad — se devuelve tal cual.
    2. Un HOSTNAME pelado («www.madridejos.es», «jccm.es»). Le falta el esquema,
       y sin él el cliente HTTP lo rechaza. No es una ruta relativa: resolverlo
       con `urljoin` contra la ficha de BDNS daría
       `infosubvenciones.es/bdnstrans/GE/es/www.madridejos.es`, un 404 en el
       host equivocado. Lo que necesita es `https://` delante.
    3. El nombre del diario oficial («DOCM») o una coletilla («No procede»).
       Eso no se arregla: se descarta antes de gastar una petición.
    """
    raw = (value or "").strip()
    if not raw:
        return None

    from grant_radar.deadline.rules import normalize

    if normalize(raw) in _NOT_A_URL:
        return None

    if raw.startswith(("http://", "https://")):
        return raw

    # Hostname pelado: exige un punto y nada de espacios ni barras iniciales,
    # para no convertir en URL una frase suelta.
    if re.match(r"^[\w-]+(?:\.[\w-]+)+(?:[/?#].*)?$", raw):
        return f"https://{raw}"

    return None

# Ids del catálogo `/api/regiones`: CLM y sus cinco provincias.
CLM_REGION_IDS: tuple[int, ...] = (39, 40, 41, 42, 43, 44)

# Tipos de beneficiario compatibles con una entidad sin ánimo de lucro.
# `SIN INFORMACION ESPECIFICA` se conserva a propósito: la ausencia de dato no
# es una exclusión, y que lo juzgue el gate sale más barato que perder una
# convocatoria real.
ELIGIBLE_BENEFICIARY_TYPES: frozenset[str] = frozenset({
    "PERSONAS JURÍDICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA",
    "SIN INFORMACION ESPECIFICA",
})

# Marcas de subvención nominativa en `tipoConvocatoria`. Con y sin tilde: el
# registro devuelve "Concesión directa - instrumental", pero el campo es texto
# libre y no conviene fiarse de la acentuación.
DIRECT_AWARD_MARKERS: tuple[str, ...] = ("concesión directa", "concesion directa")

# Margen para dar por viva una convocatoria sin fecha de fin registrada. Cubre
# los plazos contados desde la publicación en el diario oficial sin arrastrar
# el catálogo de años anteriores.
RECENT_RECEPTION_DAYS = 60

MAX_PAGE_SIZE = 200
# Cortesía con un API público sin autenticación.
DETAIL_DELAY_SECONDS = 0.25


def _parse_date(value: str | None) -> date | None:
    """Alias del parser compartido: la resolución de plazos lee los mismos
    campos del `registry`, y dos copias del formato acabarían divergiendo."""
    return parse_api_date(value)


def _parse_amount(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return None


def _descriptions(values: Any) -> list[str]:
    """Aplana las listas de `{"descripcion": ...}` del detalle."""
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for entry in values:
        if isinstance(entry, dict):
            text = str(entry.get("descripcion") or "").strip()
            if text:
                out.append(text)
        elif isinstance(entry, str) and entry.strip():
            out.append(entry.strip())
    return out


def is_eligible_beneficiary(tipos: list[str]) -> bool:
    """Determinista: ¿puede pedirla una entidad sin ánimo de lucro?

    Sin información de beneficiarios se deja pasar (no se puede excluir por un
    dato que el registro no da).
    """
    if not tipos:
        return True
    normalized = {t.strip().upper() for t in tipos}
    return bool(normalized & ELIGIBLE_BENEFICIARY_TYPES)


def is_competitive(detail: dict[str, Any]) -> bool:
    """Determinista: ¿se puede concurrir, o ya tiene beneficiario nombrado?

    Las de «concesión directa» son nominativas: se conceden a una entidad
    concreta por convenio o por ley, así que no hay nada que solicitar. No son
    un caso raro — en la primera medición (ago-2026) eran 42 de 46 de todo lo
    que devolvía el registro.

    El gate ya tenía instrucción de descartarlas, pero con lotes de 18 items se
    diluía y colaban. Una regla sobre un campo estructurado del registro no
    debe depender del criterio de un modelo, así que se corta aquí, antes de
    gastar llamada de LLM.

    Sin el dato se deja pasar: no se excluye por algo que el registro no da.
    """
    tipo = str(detail.get("tipoConvocatoria") or "").strip().lower()
    if not tipo:
        return True
    return not any(marker in tipo for marker in DIRECT_AWARD_MARKERS)


def is_open(detail: dict[str, Any], *, today: date | None = None) -> bool:
    """Determinista: ¿sigue vivo el plazo de presentación?

    `abierto` del API se refiere al estado en el momento de la consulta, pero a
    veces llega `false` en convocatorias cuyo plazo empieza mañana. Por eso
    manda la fecha de fin cuando existe.

    Y cuando no existe, `abierto=false` tampoco basta para descartar. Las
    convocatorias que cuentan el plazo desde su publicación en el diario
    oficial —«15 días hábiles desde el DOCM», habitual en lo autonómico— se
    registran sin fechas de solicitud y el registro las da por cerradas. Así se
    perdía BDNS 900123 (Fundación Asistencial de CLM, bienes de inversión; caso
    real con el organismo, el tema y los números cambiados), que estaba viva y
    era el mejor encaje del catálogo.

    Sin fecha de fin se mira la de recepción: si el registro es reciente, se
    deja pasar y que juzgue el gate. Es el mismo criterio de
    `is_eligible_beneficiary` y `is_competitive` — la falta de dato no es una
    exclusión.
    """
    reference = today or datetime.now(UTC).date()
    fin = _parse_date(detail.get("fechaFinSolicitud"))
    if fin is not None:
        return fin >= reference
    if detail.get("abierto", True):
        return True
    recepcion = _parse_date(detail.get("fechaRecepcion"))
    if recepcion is not None:
        return (reference - recepcion).days <= RECENT_RECEPTION_DAYS
    return False


# Documentos de maquetación o anexos que no llevan el articulado. El plazo vive
# en la resolución de convocatoria, no en el modelo de solicitud ni en la ficha.
_ANNEX_DOC_RE = re.compile(
    r"anexo|modelo|solicitud|instancia|formulario|declaraci[óo]n|ficha\s+de\s+terceros"
    r"|memoria|presupuesto|logo|plantilla",
    re.IGNORECASE,
)
# Lo contrario: el documento que SÍ fija el plazo.
_CONVOCATORIA_DOC_RE = re.compile(
    r"convocatoria|resoluci[óo]n|extracto|orden|acuerdo|decreto", re.IGNORECASE
)


def _documents(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Documentos del detalle, ORDENADOS por probabilidad de traer el plazo.

    Es el arreglo del fallo que dejó la primera pasada en producción a 0 de 8:
    se bajaba `urlBasesReguladoras`, y las bases reguladoras por definición NO
    fijan la fecha —remiten a la convocatoria—. El registro publica aparte, en
    `documentos[]`, el texto de la convocatoria, que es donde está el plazo.
    """
    raw = detail.get("documentos")
    if not isinstance(raw, list):
        return []

    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict) or entry.get("id") is None:
            continue
        etiqueta = f"{entry.get('nombreFic') or ''} {entry.get('descripcion') or ''}"
        out.append({
            "id": entry.get("id"),
            "nombre": (entry.get("nombreFic") or "").strip() or None,
            "descripcion": (entry.get("descripcion") or "").strip() or None,
            "fecha_publicacion": entry.get("datPublicacion"),
            "url": document_url(entry["id"]),
            "_rank": (
                0 if _CONVOCATORIA_DOC_RE.search(etiqueta)
                else 2 if _ANNEX_DOC_RE.search(etiqueta)
                else 1
            ),
        })

    out.sort(key=lambda d: d.pop("_rank"))
    return out


def _announcements(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Anuncios publicados en el diario oficial.

    Solo llega relleno en una minoría de convocatorias, pero cuando llega trae
    `datPublicacion`, que es LA fecha desde la que cuentan los plazos relativos
    («15 días hábiles desde el día siguiente a su publicación en el DOCM»). No
    hay mejor base que esa, así que merece la pena guardarla.
    """
    raw = detail.get("anuncios")
    if not isinstance(raw, list):
        return []
    return [
        {
            "titulo": (entry.get("titulo") or "").strip() or None,
            "diario": (entry.get("desDiarioOficial") or "").strip() or None,
            "fecha_publicacion": entry.get("datPublicacion"),
            "url": normalize_registry_url(entry.get("url")),
        }
        for entry in raw
        if isinstance(entry, dict)
    ]


def detail_to_opportunity(detail: dict[str, Any]) -> Opportunity | None:
    """Convierte el detalle de una convocatoria en `Opportunity`."""
    codigo = detail.get("codigoBDNS") or detail.get("numeroConvocatoria")
    if not codigo:
        return None

    title = str(
        detail.get("descripcion")
        or detail.get("descripcionLeng")
        or "Convocatoria BDNS sin descripción"
    ).strip()

    organo = detail.get("organo") or {}
    if isinstance(organo, dict):
        organism = (
            organo.get("nivel3") or organo.get("nivel2") or organo.get("nivel1")
        )
    else:
        organism = str(organo).strip() or None

    tipos_beneficiarios = _descriptions(detail.get("tiposBeneficiarios"))
    finalidad = str(detail.get("descripcionFinalidad") or "").strip() or None
    tipo_convocatoria = str(detail.get("tipoConvocatoria") or "").strip() or None
    # Se normaliza AQUÍ, en la frontera con el registro, y no en quien descarga:
    # así el resto del sistema puede dar por hecho que lo que hay en `registry`
    # o es una URL utilizable o no está.
    bases_url = normalize_registry_url(detail.get("urlBasesReguladoras"))
    sede_url = normalize_registry_url(detail.get("sedeElectronica"))
    documentos = _documents(detail)
    anuncios = _announcements(detail)
    # Plazo tal y como lo redacta el registro. `fechaFinSolicitud` viene vacía en
    # buena parte de lo autonómico, pero `textFin` sí trae la regla en texto
    # («15 días hábiles desde el día siguiente a su publicación en el DOCM»), y
    # eso el catálogo de `deadline.rules` sí sabe convertirlo en fecha. Es gratis
    # y no hace falta descargar nada.
    text_fin = str(detail.get("textFin") or "").strip() or None
    text_inicio = str(detail.get("textInicio") or "").strip() or None

    url = f"{BDNS_DETAIL_BASE}/{codigo}"
    # Se parsea antes de construir para que la marca de procedencia dependa de
    # la fecha real y no de que el campo venga relleno: el registro devuelve a
    # veces valores que `_parse_date` no reconoce, y ahí no hay plazo registral.
    fin_solicitud = _parse_date(detail.get("fechaFinSolicitud"))

    raw_parts = [title]
    if finalidad:
        raw_parts.append(f"Finalidad: {finalidad}")
    # El plazo en texto entra en `raw_text` para que el gate lo vea y para que
    # `resolve_offline` lo pueda leer sin tocar la red.
    if text_fin:
        raw_parts.append(f"Plazo de presentación: {text_fin}")
    if tipos_beneficiarios:
        raw_parts.append(f"Beneficiarios: {'; '.join(tipos_beneficiarios)}")
    if tipo_convocatoria:
        raw_parts.append(f"Tipo: {tipo_convocatoria}")
    if bases_url:
        raw_parts.append(f"Bases: {bases_url}")

    return Opportunity(
        fingerprint=make_fingerprint(url, title),
        source="bdns",
        url=url,
        title=title,
        organism=str(organism).strip() if organism else None,
        deadline=fin_solicitud,
        deadline_origin="registro" if fin_solicitud else "desconocido",
        deadline_confidence=1.0 if fin_solicitud else None,
        amount_eur=_parse_amount(detail.get("presupuestoTotal")),
        raw_text="\n".join(raw_parts),
        detected_at=datetime.now(UTC),
        registry={
            "codigo_bdns": str(codigo),
            "tipo_convocatoria": tipo_convocatoria,
            "tipos_beneficiarios": tipos_beneficiarios,
            "finalidad": finalidad,
            "bases_url": bases_url,
            "sede_electronica": sede_url,
            "fecha_inicio": detail.get("fechaInicioSolicitud"),
            "fecha_fin": detail.get("fechaFinSolicitud"),
            # Texto del plazo tal cual lo publica el registro. Es la fuente que
            # resuelve la 900123 sin descargar ni un byte.
            "text_inicio": text_inicio,
            "text_fin": text_fin,
            # El documento de la convocatoria y, si consta, el anuncio en el
            # diario oficial con su fecha de publicación.
            "documentos": documentos,
            "anuncios": anuncios,
            # Fecha de alta en el registro. Es lo más parecido a la publicación
            # en el diario oficial que da el API, y por tanto la base con la
            # que se calculan los plazos relativos («15 días hábiles desde el
            # DOCM») de las que llegan sin `fechaFinSolicitud`.
            "fecha_recepcion": detail.get("fechaRecepcion"),
            # Región y plazo salen del registro: son los campos que permiten
            # notificar aunque el gate LLM esté caído.
            "regiones": _descriptions(detail.get("regiones")),
            "elegible_determinista": is_eligible_beneficiary(tipos_beneficiarios),
        },
    )


_CODIGO_EN_URL_RE = re.compile(r"/convocatoria/(\d+)")


def codigo_bdns_from_url(url: str | None) -> str | None:
    """Código de la convocatoria a partir de la URL de su ficha."""
    match = _CODIGO_EN_URL_RE.search(url or "")
    return match.group(1) if match is not None else None


def codigo_bdns_of(opp: Opportunity) -> str | None:
    """El código de su ficha, o el que cita el extracto si viene de un diario."""
    return (
        codigo_bdns_from_url(opp.url)
        or bdns_identificador(f"{opp.title} {opp.raw_text or ''}")
        or None
    )


async def refresh_registry(opp: Opportunity, *, client: httpx.AsyncClient) -> bool:
    """Vuelve a pedir el detalle al registro y repuebla `registry` y `raw_text`.

    `registry` no se persiste a propósito —el registro es la fuente de verdad y
    guardar una copia solo sirve para quedarse con datos rancios—, pero eso deja
    a quien trabaja sobre lo YA guardado sin `documentos[]`, sin `bases_url` y
    sin `textFin`. Al barrido diario no le afecta, porque el crawler las
    construye recién traídas del API; a `resolve-deadlines` sí, porque lee de la
    base de datos, y entonces la única URL que le queda es `opp.url` — la ficha
    del registro, que no lleva enlace directo al PDF. Es exactamente lo que dejó
    la primera pasada de `--force` en 0 documentos de 70 intentos.

    Repoblar tiene además un premio que la caché no puede dar:
    `fechaFinSolicitud` y `textFin` se rellenan a menudo DESPUÉS de la
    publicación inicial, así que una convocatoria guardada sin plazo puede
    tenerlo ya sin necesidad de descargar nada.

    Devuelve si lo consiguió. No levanta nunca: que el registro deje de servir
    una convocatoria no puede tumbar la revisión de las demás.
    """
    codigo = codigo_bdns_of(opp)
    if codigo is None:
        return False
    try:
        response = await client.get(
            f"{BDNS_API_BASE}/convocatorias", params={"vpd": "GE", "numConv": codigo}
        )
        response.raise_for_status()
        detail = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.info("bdns.registry.refresh_error", codigo=codigo, error=str(exc))
        return False

    if isinstance(detail, list):
        detail = detail[0] if detail else {}
    if not isinstance(detail, dict) or not detail:
        return False

    fresca = detail_to_opportunity(detail)
    if fresca is None:
        return False

    # Solo se copia lo que viene del registro. El id, el fingerprint y el estado
    # de triaje son de la fila guardada y no se tocan: esto refresca el contexto
    # para resolver el plazo, no vuelve a descubrir la convocatoria.
    opp.registry = fresca.registry
    if fresca.raw_text:
        opp.raw_text = fresca.raw_text
    return True


async def refresh_registries(
    opps: list[Opportunity],
    *,
    client: httpx.AsyncClient | None = None,
    cited: bool = False,
) -> int:
    """Repuebla el registro de varias convocatorias. Devuelve cuántas.

    Secuencial y con el mismo espaciado que el barrido de detalle: son las
    mismas fichas del mismo servidor público, y no hay motivo para ser menos
    cortés aquí que allí.

    Con `cited` entran también las que vienen de un diario oficial y citan su
    código BDNS.
    """
    objetivo = [
        o for o in opps
        if not o.registry
        and (o.source == "bdns" or (cited and codigo_bdns_of(o) is not None))
    ]
    if not objetivo:
        return 0

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    repobladas = 0
    try:
        for opp in objetivo:
            if DETAIL_DELAY_SECONDS:
                await asyncio.sleep(DETAIL_DELAY_SECONDS)
            if await refresh_registry(opp, client=http):
                repobladas += 1
    finally:
        if owns_client:
            await http.aclose()

    log.info("bdns.registry.refreshed", pedidas=len(objetivo), repobladas=repobladas)
    return repobladas


class BDNSCrawler:
    """Crawler registry-first: dos barridos filtrados en servidor + detalle."""

    name = "bdns"

    def __init__(
        self,
        *,
        lookback_days: int = 14,
        page_size: int = MAX_PAGE_SIZE,
        max_pages: int = 10,
        region_ids: tuple[int, ...] = CLM_REGION_IDS,
        include_estatal: bool = True,
        client: httpx.AsyncClient | None = None,
        known_fingerprints: set[str] | None = None,
        detail_delay_seconds: float = DETAIL_DELAY_SECONDS,
    ) -> None:
        self.lookback_days = lookback_days
        self.page_size = min(page_size, MAX_PAGE_SIZE)
        self.max_pages = max_pages
        self.region_ids = region_ids
        self.include_estatal = include_estatal
        self._client = client
        # Fingerprints ya en DB: evitan gastar una llamada de detalle en algo
        # que ya conocemos.
        self.known_fingerprints = known_fingerprints or set()
        self.detail_delay_seconds = detail_delay_seconds

    async def discover(self) -> list[Opportunity]:
        today = datetime.now(UTC).date()
        since = today - timedelta(days=self.lookback_days)
        log.info(
            "bdns.discover.start",
            lookback_days=self.lookback_days,
            since=since.isoformat(),
            regions=list(self.region_ids),
        )

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=30.0,
            follow_redirects=True,
            headers={"Accept": "application/json"},
        )

        try:
            listings = await self._collect_listings(client, since, today)
            opportunities = await self._fetch_details(client, listings, today)
        finally:
            if owns_client:
                await client.aclose()

        log.info("bdns.discover.done", count=len(opportunities))
        return opportunities

    async def _collect_listings(
        self,
        client: httpx.AsyncClient,
        since: date,
        today: date,
    ) -> dict[str, dict[str, Any]]:
        """Une los dos barridos (estatal + CLM) deduplicando por código."""
        queries: list[dict[str, Any]] = []
        if self.include_estatal:
            queries.append({"tipoAdministracion": "C"})
        if self.region_ids:
            queries.append({"regiones": list(self.region_ids)})

        found: dict[str, dict[str, Any]] = {}
        for extra in queries:
            for record in await self._search(client, since, today, extra):
                code = str(
                    record.get("numeroConvocatoria") or record.get("codigoBDNS") or ""
                ).strip()
                if code and code not in found:
                    found[code] = record
        log.info("bdns.listings", unique=len(found), queries=len(queries))
        return found

    async def _search(
        self,
        client: httpx.AsyncClient,
        since: date,
        today: date,
        extra_params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for page in range(self.max_pages):
            params: dict[str, Any] = {
                "vpd": "GE",
                "pageSize": self.page_size,
                "page": page,
                "fechaDesde": since.strftime("%d/%m/%Y"),
                "fechaHasta": today.strftime("%d/%m/%Y"),
                **extra_params,
            }
            try:
                response = await client.get(
                    f"{BDNS_API_BASE}/convocatorias/busqueda", params=params
                )
                response.raise_for_status()
                data = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                log.error("bdns.search.error", page=page, error=str(exc))
                break

            content = data.get("content") or []
            records.extend(content)

            total_pages = int(data.get("totalPages") or 0)
            if data.get("last") or not content or page + 1 >= total_pages:
                break
        return records

    async def _fetch_details(
        self,
        client: httpx.AsyncClient,
        listings: dict[str, dict[str, Any]],
        today: date,
    ) -> list[Opportunity]:
        opportunities: list[Opportunity] = []
        skipped_known = 0
        dropped_closed = 0
        dropped_direct_award = 0
        dropped_beneficiary = 0
        tracer = trace()

        for code, record in listings.items():
            key = trace_key(None, codigo=code)
            # El fingerprint es derivable del listado (url = código, título =
            # descripción), así que lo ya visto no gasta llamada de detalle.
            title = str(record.get("descripcion") or "").strip()
            tracer.record(key, "crawler", titulo=title, codigo=code)
            if title:
                fp = make_fingerprint(f"{BDNS_DETAIL_BASE}/{code}", title)
                if fp in self.known_fingerprints:
                    skipped_known += 1
                    tracer.record(key, "crawler", resultado="ya_conocido")
                    continue

            detail = await self._fetch_detail(client, code)
            if detail is None:
                tracer.record(key, "crawler", resultado="sin_detalle")
                continue

            tracer.record(
                key,
                "crawler",
                organo=(detail.get("organo") or {}).get("nivel1")
                if isinstance(detail.get("organo"), dict)
                else None,
                tipo_convocatoria=detail.get("tipoConvocatoria"),
                fecha_fin=detail.get("fechaFinSolicitud"),
                text_fin=detail.get("textFin"),
                fecha_recepcion=detail.get("fechaRecepcion"),
                abierto=detail.get("abierto"),
                tipos_beneficiarios=_descriptions(detail.get("tiposBeneficiarios")),
            )

            if not is_open(detail, today=today):
                dropped_closed += 1
                tracer.record(key, "crawler", resultado="descartado_plazo")
                continue

            if not is_competitive(detail):
                dropped_direct_award += 1
                tracer.record(key, "crawler", resultado="descartado_concesion_directa")
                continue

            tipos = _descriptions(detail.get("tiposBeneficiarios"))
            if not is_eligible_beneficiary(tipos):
                dropped_beneficiary += 1
                tracer.record(key, "crawler", resultado="descartado_beneficiario")
                continue

            opp = detail_to_opportunity(detail)
            if opp is not None:
                opportunities.append(opp)
                tracer.record(key, "crawler", resultado="aceptada")
            else:
                tracer.record(key, "crawler", resultado="sin_codigo")

        log.info(
            "bdns.details.done",
            candidatos=len(listings),
            ya_conocidos=skipped_known,
            descartados_plazo=dropped_closed,
            descartados_concesion_directa=dropped_direct_award,
            descartados_beneficiario=dropped_beneficiary,
            resultantes=len(opportunities),
        )
        return opportunities

    async def _fetch_detail(
        self, client: httpx.AsyncClient, code: str
    ) -> dict[str, Any] | None:
        """Detalle con un reintento. Un fallo puntual no tumba el barrido."""
        for attempt in (1, 2):
            if self.detail_delay_seconds:
                await asyncio.sleep(self.detail_delay_seconds)
            try:
                response = await client.get(
                    f"{BDNS_API_BASE}/convocatorias",
                    params={"vpd": "GE", "numConv": code},
                )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                if attempt == 2:
                    log.warning("bdns.detail.error", code=code, error=str(exc))
                    return None
        return None


def build_bdns_crawler(
    sources_yaml: dict[str, Any],
    *,
    known_fingerprints: set[str] | None = None,
) -> BDNSCrawler | None:
    """Factory desde sources.yaml. Devuelve None si está deshabilitado."""
    cfg = sources_yaml.get("bdns") or {}
    if not cfg.get("enabled", True):
        return None
    regions = cfg.get("region_ids")
    return BDNSCrawler(
        lookback_days=cfg.get("lookback_days", 14),
        page_size=cfg.get("page_size", MAX_PAGE_SIZE),
        max_pages=cfg.get("max_pages", 10),
        region_ids=tuple(regions) if regions else CLM_REGION_IDS,
        include_estatal=cfg.get("include_estatal", True),
        known_fingerprints=known_fingerprints,
    )
