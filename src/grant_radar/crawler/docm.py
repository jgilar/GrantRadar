"""Crawler del Diario Oficial de Castilla-La Mancha (DOCM).

URL base: https://docm.jccm.es/docm/

DOCM no tiene API REST oficial documentada. Estrategia:
- Para una fecha dada, descargamos el sumario en HTML.
- Parseamos los enlaces a disposiciones que contengan keywords de subvenciones.
- Cada disposición tiene URL del estilo:
    https://docm.jccm.es/docm/descargarArchivo.do?ruta=YYYY/MM/DD/pdf/YYYY_NNNN.pdf

## Cómo se pide una fecha concreta (auditoría 13/08/2026)

`sumario.do?fechaDocm=DD/MM/YYYY` **ignora el parámetro y devuelve siempre el
boletín de hoy** — verificado contra el servidor real: pedir 28/07/2026 devolvía
el Núm. 154 del 13/08/2026, y las dos variantes de ruta (`/docm/sumario.do` y
`/portaldocm/sumario.do`) se comportan igual. Mientras se usó esa URL, el
`--date` del CLI era decorativo, no había backfill posible y el DOCM aportó 0
resultados en el barrido en frío de 90 días.

El endpoint que **sí** respeta la fecha es el que genera el calendario de la
propia página al pinchar un día:

    https://docm.jccm.es/docm/cambiarBoletin.do?fecha=YYYYMMDD

Es stateless (no necesita cookie ni referer) y devuelve el boletín pedido.
Comprobado el 13/08/2026: `fecha=20260728` sirve el Núm. 142 del 28/07/2026 con
sus 32 disposiciones, todas con ruta `2026/07/28`.

Se descartó el ELI (`/docm/eli/es-cm`): indexa normas por tipo y jerarquía, no
boletines por día, así que no cubre anuncios ni extractos de convocatoria — que
es justo lo que se busca aquí.

## Por qué se verifica la fecha servida

El fallo original era **mudo**: el crawler devolvía otro día sin que nadie se
enterara, y por eso sobrevivió hasta una auditoría. Aunque ahora se use el
endpoint bueno, cada respuesta se contrasta contra la fecha pedida y una
discrepancia levanta `DOCMDateMismatchError`. Si JCCM vuelve a cambiar el
comportamiento, el run lo dirá en el log (`crawler.error` del orquestador, que
aísla el fallo sin tumbar el correo diario) en vez de tragárselo.

Como el HTML puede cambiar, dejamos las keywords configurables en sources.yaml
y mantenemos parser simple con selectolax.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

import httpx
import structlog
from selectolax.parser import HTMLParser

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.dedupe import fingerprint as make_fingerprint

log = structlog.get_logger(__name__)

DOCM_BASE = "https://docm.jccm.es"
# El endpoint que respeta la fecha pedida (`fecha=YYYYMMDD`). Ver el docstring.
DOCM_BOLETIN_URL = f"{DOCM_BASE}/docm/cambiarBoletin.do"
# El endpoint histórico, que IGNORA `fechaDocm` y sirve siempre el día de hoy.
# Se conserva nombrado para que quien lo encuentre en un log antiguo sepa por
# qué ya no se usa; no lo llama nadie.
DOCM_SUMARIO_URL_IGNORA_FECHA = f"{DOCM_BASE}/docm/sumario.do"
# Los hrefs en el sumario pueden ser absolutos `/docm/...` o relativos `./...`
# (relativos al sumario). Resolvemos ambos a absolute.
_DOCM_REL_BASE = f"{DOCM_BASE}/docm"

# Keywords default — se sobrescriben desde sources.yaml
DEFAULT_KEYWORDS = [
    "subvención",
    "subvenciones",
    "ayudas",
    "ayuda",
    "convocatoria",
    "bases reguladoras",
]

# `ruta=YYYY/MM/DD/pdf/...` — la fecha va en la ruta de TODOS los PDF del día,
# tanto el del boletín completo (`docm_154.pdf`) como los de cada disposición
# (`2026_5983.pdf`). Es el dato con el que se comprueba qué día han servido:
# es de máquina y lo pone el servidor, no el maquetador.
_RUTA_FECHA_RE = re.compile(r"ruta=(\d{4})/(\d{2})/(\d{2})/pdf/", re.IGNORECASE)
# El PDF del boletín entero: da además el número de diario («Núm. 154»).
_RUTA_BOLETIN_RE = re.compile(
    r"ruta=(\d{4})/(\d{2})/(\d{2})/pdf/docm_(\d+)\.pdf", re.IGNORECASE
)
# Los días sin edición contestan 200 con esta frase y sin ninguna ruta.
_SIN_EDICION_RE = re.compile(
    r"no est[áa]\s+disponible|no se ha publicado", re.IGNORECASE
)
# El identificador de la convocatoria en la Base de Datos Nacional de
# Subvenciones, que el DOCM imprime al final del propio extracto: «… para el
# ejercicio 2026. Extracto BDNS (Identif.): 900123. [NID 2026/5123]».
#
# Es el ÚNICO dato que une las dos mitades del problema. El registro no enlaza
# con el boletín —`anuncios[]` viene vacío y `urlBasesReguladoras` es la cadena
# «DOCM»—, pero el boletín sí cita al registro, y lo hace con el número exacto.
# Guardarlo aparte del título es lo que convierte «¿qué día se publicó esto?» en
# una búsqueda por clave en vez de en un parecido entre dos textos.
_BDNS_ID_RE = re.compile(
    r"BDNS\s*\(\s*Identif[^)]*\)\s*:?\s*(\d+)", re.IGNORECASE
)


class DOCMDateMismatchError(RuntimeError):
    """El servidor ha devuelto un boletín de otro día del que se pidió.

    Es el fallo que estuvo tres meses mudo. Levantarlo lo hace visible: el
    orquestador lo registra como `crawler.error` y sigue con el resto de
    fuentes, así que el correo diario se envía igual pero el agujero consta.
    """

    def __init__(self, *, pedida: date, servida: date | None) -> None:
        self.pedida = pedida
        self.servida = servida
        servida_txt = servida.isoformat() if servida else "indeterminada"
        super().__init__(
            f"El DOCM ha servido el boletín de {servida_txt} "
            f"cuando se pidió el de {pedida.isoformat()}"
        )


class SumarioArchive(Protocol):
    """Lo que el crawler necesita para archivar un sumario. Ver `DOCMSumarioRepo`."""

    async def save(
        self,
        *,
        fecha: date,
        numero: str | None,
        url: str,
        entries: list[dict[str, str]],
    ) -> None: ...


def _matches_any(text: str, keywords: list[str]) -> bool:
    text_low = text.lower()
    return any(kw.lower() in text_low for kw in keywords)


def _extract_organism(text: str) -> str | None:
    """El DOCM organiza el sumario por "Consejería de X" como cabecera previa
    a las disposiciones. Esta heurística no se usa en parse_sumario_html
    porque la estructura del HTML cambia con frecuencia; el organismo se
    rellena vía Tavily/post-procesado en versiones futuras."""
    upper_chunks = [c for c in text.split("\n") if c.strip().isupper()]
    return upper_chunks[0].strip() if upper_chunks else None


def sumario_date(html: str) -> date | None:
    """Qué día ha servido el DOCM de verdad, según las rutas de sus PDF.

    Se lee de `ruta=YYYY/MM/DD/pdf/…` y no del texto («13 de agosto de 2026»)
    porque la ruta la construye el servidor a partir del boletín que ha
    cargado: es la fuente menos manipulable que ofrece la página, y no depende
    de cómo esté maquetada la cabecera ese mes.
    """
    match = _RUTA_FECHA_RE.search(html)
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def sumario_numero(html: str) -> str | None:
    """El número de diario («154»), del nombre del PDF del boletín completo."""
    match = _RUTA_BOLETIN_RE.search(html)
    return match.group(4) if match else None


def sin_edicion(html: str) -> bool:
    """¿Es un día sin boletín (sábado, domingo, festivo)?

    El DOCM no devuelve 404: contesta 200 con «Este Diario Oficial no está
    disponible temporalmente» y ninguna ruta de PDF. Sin esta comprobación,
    un fin de semana sería indistinguible de un fallo del parser.
    """
    return _SIN_EDICION_RE.search(html) is not None and sumario_date(html) is None


def _absolutize(href: str) -> str | None:
    if href.startswith("http"):
        return href
    if href.startswith("/"):
        return f"{DOCM_BASE}{href}"
    if href.startswith("./"):
        return f"{_DOCM_REL_BASE}/{href[2:]}"
    return None


def _iter_dispositions(html: str) -> Iterator[tuple[str, str, str | None]]:
    """Recorre el sumario y va soltando `(url, texto, organismo)`.

    Tolerante a estructura: busca cualquier `<a>` que apunte al PDF de una
    disposición y extrae como descripción tanto el texto del link como el del
    bloque contenedor (li/div/p), que suele incluir la descripción completa.
    Deduplica por URL — cada disposición aparece 2-3 veces en el HTML.
    """
    tree = HTMLParser(html)
    body = tree.body
    if body is None:
        return

    last_heading: str | None = None
    seen_urls: set[str] = set()
    for node in body.traverse(include_text=False):
        tag = node.tag
        if tag in ("h2", "h3", "h4", "strong"):
            text = (node.text(deep=True, separator=" ") or "").strip()
            if text:
                last_heading = text
            continue
        if tag != "a":
            continue
        href = node.attributes.get("href") or ""
        if not href:
            continue
        # Solo nos interesan los enlaces a PDFs de disposiciones DOCM.
        # Filtra los del menú/navegación (a páginas .do) y enlaces externos.
        if "descargarArchivo.do" not in href or "rutaDocm" not in href:
            continue
        # `docm_154.pdf` es el boletín entero, no una disposición.
        if _RUTA_BOLETIN_RE.search(href):
            continue

        link_text = (node.text(deep=True, separator=" ") or "").strip()

        # Subir al primer padre con texto significativo (li, div, p) que
        # contiene la descripción completa de la disposición.
        full_text = link_text
        parent = node.parent
        while parent is not None and parent.tag not in (
            "li", "div", "p", "td", "section", "article"
        ):
            parent = parent.parent
        if parent is not None:
            block_text = (parent.text(deep=True, separator=" ") or "").strip()
            # Solo lo usamos si es notablemente más rico que el link solo
            if len(block_text) > len(link_text) + 30:
                full_text = block_text

        url = _absolutize(href)
        if url is None or url in seen_urls:
            continue
        seen_urls.add(url)

        yield url, full_text, last_heading


def bdns_identificador(texto: str) -> str:
    """El código BDNS que cita el extracto, o cadena vacía. Ver `_BDNS_ID_RE`."""
    match = _BDNS_ID_RE.search(texto)
    return match.group(1) if match is not None else ""


def sumario_entries(html: str) -> list[dict[str, str]]:
    """TODAS las disposiciones del sumario, sin filtrar por keyword.

    Es lo que se archiva. El filtro por keyword sirve al embudo —decide qué
    llega al gate hoy—, pero el archivo tiene que poder responder mañana a
    preguntas que hoy no nos hacemos, y la principal es «¿qué día se publicó
    esto?». Guardar solo lo que hoy matchea sería archivar el filtro, no el
    boletín.

    `bdns` va en su propio campo y no dentro del título por una razón práctica:
    el título se recorta a 500 caracteres y el código va justo al final, así que
    dejarlo ahí es perderlo en cuanto la disposición tiene el nombre largo — que
    es lo que pasa con todas las convocatorias de verdad.
    """
    return [
        {
            "url": url,
            "titulo": texto[:500],
            "organismo": heading or "",
            "bdns": bdns_identificador(texto),
        }
        for url, texto, heading in _iter_dispositions(html)
    ]


def parse_sumario_html(html: str, *, keywords: list[str]) -> list[Opportunity]:
    """Parsea el HTML del sumario DOCM y devuelve Opportunities filtradas
    por keyword.

    La fecha de publicación NO viaja en `registry`, y no es un olvido. Estuvo
    ahí —la del propio boletín, leída de la ruta de sus PDF— y no la leyó nunca
    nadie: quien la necesita es `deadline`, y `deadline.archive` la saca de esa
    misma ruta pero de la URL de ESTA disposición, que es la que ya lleva la
    Opportunity (`descargarArchivo.do?ruta=2026/04/29/pdf/…`). Es el mismo día
    y el mismo dato del servidor, pero por el camino que además lo contrasta
    contra el alta en el registro y lo devuelve con su procedencia, que es lo
    que el correo cita. Un campo aparte solo añadía una segunda copia sin nada
    de eso, y las dos copias podían separarse.
    """
    detected_at = datetime.now(UTC)
    opportunities: list[Opportunity] = []

    for url, full_text, heading in _iter_dispositions(html):
        if not _matches_any(full_text, keywords):
            continue

        opportunities.append(
            Opportunity(
                fingerprint=make_fingerprint(url, full_text),
                source="docm",
                url=url,
                title=full_text[:300],   # corto para listados; completo en raw_text
                organism=heading,
                raw_text=full_text,
                detected_at=detected_at,
            )
        )

    return opportunities


@dataclass(frozen=True)
class Sumario:
    """El boletín de un día, ya verificado y parseado.

    Existe para que la descarga tenga UN solo sitio: el crawler diario y el
    backfill piden lo mismo al mismo endpoint y con la misma verificación de
    fecha, así que compartirla es lo que impide que una de las dos vías se
    quede sin la guarda cuando alguien toque la otra.
    """

    fecha: date
    numero: str | None
    url: str
    entries: list[dict[str, str]]
    html: str
    hay_edicion: bool = True


def boletin_url(fecha: date) -> str:
    """La URL del boletín de un día, tal cual se pide y se archiva."""
    return f"{DOCM_BOLETIN_URL}?fecha={fecha.strftime('%Y%m%d')}"


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={"User-Agent": "GrantRadar/1.0"},
    )


async def fetch_sumario(
    fecha: date, *, client: httpx.AsyncClient | None = None
) -> Sumario | None:
    """Descarga el sumario de un día. `None` si el DOCM contesta 404.

    Levanta `DOCMDateMismatchError` si el servidor sirve otro día, que es la
    guarda del hallazgo 8: sin ella el fallo vuelve a ser mudo.

    Un día sin edición (fin de semana, festivo) NO es un fallo y vuelve con
    `hay_edicion=False` y sin disposiciones — el DOCM contesta 200 con el aviso
    de «no disponible» y ninguna ruta de PDF, así que no hay fecha servida que
    contrastar y tampoco nada que pueda salir mal archivándolo.
    """
    owns_client = client is None
    http = client or _new_client()
    try:
        response = await http.get(
            DOCM_BOLETIN_URL, params={"fecha": fecha.strftime("%Y%m%d")}
        )
        if response.status_code == 404:
            log.info("docm.sumario.no_publication", date=fecha.isoformat())
            return None
        response.raise_for_status()
        html = response.text
    finally:
        if owns_client:
            await http.aclose()

    if sin_edicion(html):
        log.info("docm.sumario.sin_edicion", date=fecha.isoformat())
        return Sumario(
            fecha=fecha,
            numero=None,
            url=boletin_url(fecha),
            entries=[],
            html=html,
            hay_edicion=False,
        )

    servida = sumario_date(html)
    if servida != fecha:
        # El fallo que estuvo mudo. Ahora se oye.
        log.error(
            "docm.fecha_no_coincide",
            pedida=fecha.isoformat(),
            servida=servida.isoformat() if servida else None,
            numero=sumario_numero(html),
        )
        raise DOCMDateMismatchError(pedida=fecha, servida=servida)

    return Sumario(
        fecha=servida,
        numero=sumario_numero(html),
        url=boletin_url(fecha),
        entries=sumario_entries(html),
        html=html,
    )


async def archivar(sumario: Sumario, archive: SumarioArchive) -> None:
    """Guarda un sumario en el archivo, tenga edición o no.

    Los días sin boletín se archivan con cero disposiciones a propósito: «ese
    día no hubo DOCM» es un hecho, y archivarlo es lo que deja saber que el
    archivo está COMPLETO en un tramo en vez de tener un agujero indistinguible
    de un día que nadie pidió. También es lo que hace que el backfill no vuelva
    a pedir todos los sábados en cada pasada.
    """
    await archive.save(
        fecha=sumario.fecha,
        numero=sumario.numero,
        url=sumario.url,
        entries=sumario.entries,
    )


class DOCMCrawler:
    """Crawler del DOCM por boletín diario, pidiendo la fecha de verdad."""

    name = "docm"

    def __init__(
        self,
        *,
        keywords: list[str] | None = None,
        target_date: date | None = None,
        client: httpx.AsyncClient | None = None,
        archive: SumarioArchive | None = None,
    ) -> None:
        self.keywords = keywords or DEFAULT_KEYWORDS
        self.target_date = target_date or datetime.now(UTC).date()
        self._client = client
        self._archive = archive

    async def discover(self) -> list[Opportunity]:
        log.info("docm.discover.start", date=self.target_date.isoformat())

        sumario = await fetch_sumario(self.target_date, client=self._client)
        if sumario is None:
            return []

        if self._archive is not None:
            await archivar(sumario, self._archive)

        if not sumario.hay_edicion:
            # Fin de semana o festivo. No es un fallo y no debe contar como tal.
            return []

        opportunities = parse_sumario_html(sumario.html, keywords=self.keywords)
        log.info(
            "docm.discover.done",
            date=self.target_date.isoformat(),
            numero=sumario.numero,
            count=len(opportunities),
        )
        return opportunities


# --- Backfill del archivo -------------------------------------------------

# Espaciado entre peticiones del backfill. El crawler diario pide UN sumario al
# día; el backfill pide ciento ochenta seguidos contra la misma sede pública, así
# que va más despacio que el `HOST_MIN_INTERVAL_SECONDS` (1 s) del resolutor. No
# se paraleliza: son 180 GET, no hay ninguna prisa que justifique abrir varias
# conexiones a la vez contra el DOCM.
BACKFILL_MIN_INTERVAL_SECONDS: float = 1.5

# Fallos seguidos tras los que se abandona. Si la sede empieza a contestar mal
# —corte de red, WAF, rediseño del HTML— seguir pidiendo días es insistir contra
# algo que ya ha dicho que no. Lo traído hasta ahí queda archivado.
MAX_FALLOS_SEGUIDOS: int = 5


@dataclass
class BackfillReport:
    """Qué trajo el backfill. Se imprime tal cual: es la medida del encargo."""

    pedidos: int = 0
    archivados: int = 0
    sin_edicion: int = 0
    saltados: int = 0
    errores: list[tuple[date, str]] = field(default_factory=list)
    segundos: float = 0.0
    abortado: bool = False

    @property
    def con_edicion(self) -> int:
        return self.archivados - self.sin_edicion


async def backfill_sumarios(
    archive: SumarioArchive,
    *,
    desde: date,
    hasta: date,
    ya_archivadas: Collection[date] = (),
    delay: float = BACKFILL_MIN_INTERVAL_SECONDS,
    client: httpx.AsyncClient | None = None,
    on_day: Callable[[date, Sumario | None, str | None], None] | None = None,
) -> BackfillReport:
    """Rellena el archivo del DOCM hacia atrás, un día y un GET cada vez.

    De lo MÁS RECIENTE a lo más antiguo, y no al revés: los plazos que hay que
    arreglar cuentan desde publicaciones de las últimas semanas, así que si la
    pasada se corta a medias lo que ha entrado ya es lo que sirve.

    Idempotente: lo que ya consta en `ya_archivadas` no se vuelve a pedir. Los
    días sin edición cuentan como archivados (ver `archivar`), de modo que una
    segunda pasada no vuelve a gastar un GET por cada sábado del tramo.

    Un día que falla no tumba la pasada —se anota y se sigue—, pero
    `MAX_FALLOS_SEGUIDOS` fallos consecutivos sí la abortan: a esas alturas lo
    que falla no es el día, es la sede.
    """
    report = BackfillReport()
    conocidas = set(ya_archivadas)
    dias = [
        hasta - timedelta(days=n)
        for n in range((hasta - desde).days + 1)
    ]
    log.info(
        "docm.backfill.start",
        desde=desde.isoformat(),
        hasta=hasta.isoformat(),
        dias=len(dias),
        ya_archivadas=len(conocidas),
    )

    owns_client = client is None
    http = client or _new_client()
    inicio = asyncio.get_running_loop().time()
    fallos_seguidos = 0
    try:
        for fecha in dias:
            if fecha in conocidas:
                report.saltados += 1
                continue
            if report.pedidos:
                await asyncio.sleep(delay)
            report.pedidos += 1
            try:
                sumario = await fetch_sumario(fecha, client=http)
            except Exception as exc:  # red, HTTP, fecha que no cuadra
                fallos_seguidos += 1
                report.errores.append((fecha, str(exc)))
                log.warning(
                    "docm.backfill.error", date=fecha.isoformat(), error=str(exc)
                )
                if on_day is not None:
                    on_day(fecha, None, str(exc))
                if fallos_seguidos >= MAX_FALLOS_SEGUIDOS:
                    report.abortado = True
                    log.error("docm.backfill.abortado", fallos=fallos_seguidos)
                    break
                continue

            fallos_seguidos = 0
            if sumario is None:
                # 404: el DOCM no tiene nada para ese día y lo dice con claridad.
                report.errores.append((fecha, "404"))
                if on_day is not None:
                    on_day(fecha, None, "404")
                continue

            await archivar(sumario, archive)
            report.archivados += 1
            if not sumario.hay_edicion:
                report.sin_edicion += 1
            if on_day is not None:
                on_day(fecha, sumario, None)
    finally:
        report.segundos = asyncio.get_running_loop().time() - inicio
        if owns_client:
            await http.aclose()

    log.info(
        "docm.backfill.done",
        pedidos=report.pedidos,
        archivados=report.archivados,
        sin_edicion=report.sin_edicion,
        saltados=report.saltados,
        errores=len(report.errores),
        segundos=round(report.segundos, 1),
    )
    return report


def build_docm_crawler(
    sources_yaml: dict[str, Any],
    target_date: date | None = None,
    *,
    archive: SumarioArchive | None = None,
) -> DOCMCrawler | None:
    cfg = sources_yaml.get("docm") or {}
    if not cfg.get("enabled", True):
        return None
    return DOCMCrawler(
        keywords=cfg.get("keywords") or DEFAULT_KEYWORDS,
        target_date=target_date,
        archive=archive,
    )
