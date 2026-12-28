"""Localiza la FECHA DE PUBLICACIÓN en el diario oficial buscando en la web.

Existe por el hallazgo de la auditoría del 12-13/08/2026, demostrado sobre la
BDNS 900123 (Fundación Asistencial de CLM; es un caso real con el organismo, el
tema y los números cambiados): cuando una convocatoria cuenta su
plazo «desde su publicación en el DOCM», esa fecha no está en ningún sitio al que
se pueda llegar leyendo mejor.

- `fechaRecepcion` (2026-07-22) es el alta en el registro, no la publicación. El
  PDF firma «Toledo, a 22 de julio de 2026»: la misma fecha, y por el mismo
  motivo — es la firma.
- La publicación real en el DOCM fue el 28/07/2026. Seis días de diferencia.
- El campo `anuncios[]` de BDNS, que sí traería `datPublicacion`, viene VACÍO, y
  seguía vacío tres semanas después. No llega tarde: no llega.
- El documento NO PUEDE contener su propia fecha de publicación: se firma antes
  de publicarse.

**Corrección del 13/08/2026 (hallazgo 8): para el DOCM, el sumario SÍ es
recuperable por fecha.** Lo que no funciona es `sumario.do?fechaDocm=...`, cuyo
parámetro es decorativo; el endpoint del calendario,
`cambiarBoletin.do?fecha=YYYYMMDD`, devuelve el boletín pedido. El caso de
control de arriba está ahí: la convocatoria de la Fundación Asistencial
aparece en el sumario del 28/07/2026 como `2026_5123.pdf`, con la fecha en la
propia ruta del PDF. Desde ese arreglo, `crawler.docm` archiva cada sumario
(`storage.repos.DOCMSumarioRepo`) y la fecha de publicación de una disposición
del DOCM se puede responder de forma determinista y gratis con
`find_publication_date()`.

**Desde el 14/08/2026 este módulo es el SEGUNDO intento, no el primero.** El
resolutor pregunta antes a `deadline.archive`, que responde del archivo del DOCM
sin gastar nada, y solo llega aquí lo que allí no consta. Determinista y gratis
gana a probabilístico y con cuota, siempre. Lo que queda para esta vía es
exactamente lo que el archivo no puede cubrir: el BOE, los boletines
provinciales, y las convocatorias del DOCM cuyo cruce por texto no llega al
listón —para las que el razonamiento de abajo sigue intacto—.

Para todo lo que no está archivado, el dato existe en la web pero no en ningún
campo estructurado. Por eso hace falta BUSCAR, y buscar de verdad: una consulta fija
sobre el nombre de la convocatoria devuelve notas de prensa y ediciones de años
anteriores. Lo que resuelve el caso es que el modelo pueda reformular la
consulta, y eso lo pone el backend (`enrichment.tavily_search`), que entra por el
protocolo `WebSearch`: este módulo no sabe cómo se busca, solo qué pide y qué
acepta.

El candidato natural era el grounding de Google Search de Gemini, y se descartó
MEDIDO: el 13/08/2026, con la clave del proyecto, la misma llamada al mismo
modelo devuelve 200 sin `tools` y 429 con `tools: [{google_search: {}}]`, en
`gemini-flash-lite-latest` y en `gemini-flash-latest`. No está en la capa
gratuita, y este proyecto no paga APIs.

**La herramienta devuelve la fecha de publicación y su URL. NUNCA el plazo.** El
vencimiento lo sigue calculando `deadline.rules`, que es determinista y
auditable. No es una preferencia de estilo: en el barrido auditado el único
plazo de origen `llm` fue una fecha de 2025 presentada como vigente en agosto de
2026. Dejar que el modelo concluya la fecha final reintroduce el fallo más caro
que tiene este sistema. Aquí el modelo aporta una fecha de ENTRADA a un cálculo
que sigue siendo nuestro, y viene con guardas que la contrastan contra el
registro antes de aceptarla.

Si la búsqueda no encuentra la publicación con una fuente citable, el resultado
es `None` y el plazo se queda como estaba. Una fecha inventada es peor que
ninguna fecha, porque la usuaria se fía.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal

import structlog

from grant_radar.deadline import rules
from grant_radar.enrichment.base import (
    ProviderError,
    RateLimitError,
    SearchAnswer,
    WebSearch,
    date_in_url,
    domain_of,
)
from grant_radar.gate.prompt import extract_json_object

if TYPE_CHECKING:  # pragma: no cover
    from grant_radar.config.settings import Settings

log = structlog.get_logger(__name__)

# Presupuesto de salida por ronda. Holgado a propósito: un corte por presupuesto
# deja el JSON a medias y se lleva la respuesta entera, y el modelo tiene que
# poder devolver una URL larga de boletín sin quedarse sin sitio.
SEARCH_MAX_TOKENS: Final[int] = 900

# Antigüedad máxima de una publicación admisible, el mismo criterio que
# `rules._PUBLICATION_MAX_AGE_DAYS`: si de verdad se publicó hace más de medio
# año, ningún plazo relativo contado desde ella sigue abierto, y lo que ha
# encontrado la búsqueda es la edición de otro año.
MAX_AGE_DAYS: Final[int] = 180

MAX_EVIDENCE_CHARS: Final[int] = 200
MAX_URL_CHARS: Final[int] = 300

# Hosts que valen como respaldo de una publicación oficial.
#
# La lista es corta y está centrada en Castilla-La Mancha a propósito — es el
# ámbito de la ONG, y el mismo del calendario de festivos de `rules`. Una nota
# de prensa de la Junta o un portal de ayudas NO respaldan una fecha de
# publicación por mucho que la mencionen, que es exactamente el ruido que
# devuelve una búsqueda genérica sobre estas convocatorias.
#
# Cuando aparezca un boletín legítimo que no esté aquí, el log lo dice
# (`publication.host_no_oficial`) y se añade con el caso delante. Ampliarla por
# adivinación —un patrón que acepte cualquier cosa que suene a boletín— es
# justo como se cuelan las notas de prensa.
OFFICIAL_HOSTS: Final[frozenset[str]] = frozenset({
    "boe.es",
    "docm.jccm.es",
    "docm.castillalamancha.es",
    # Boletines provinciales de las cinco provincias de CLM.
    "dipualba.es",
    "dipucr.es",
    "dipucuenca.es",
    "dguadalajara.es",
    "diputoledo.es",
})

# Sufijo de la administración general del Estado. Un `.gob.es` es una sede
# oficial; no es un boletín, pero cuando publica el extracto de su propia
# convocatoria la fecha que da es tan buena como la del BOE.
OFFICIAL_SUFFIXES: Final[tuple[str, ...]] = (".gob.es",)

_DIARIO_HINT_RE = re.compile(
    r"\b(D\.?O\.?C\.?M\.?|B\.?O\.?E\.?|B\.?O\.?P\.?"
    r"|Diario\s+Oficial\s+de\s+Castilla[-\s]La\s+Mancha"
    r"|Bolet[íi]n\s+Oficial\s+del\s+Estado"
    r"|Bolet[íi]n\s+Oficial\s+de\s+la\s+Provincia)\b",
    re.IGNORECASE,
)

# Saneado de lo que escribe el modelo antes de que viaje al correo: solo
# letras, dígitos y puntuación de nombre propio. El nombre del diario acaba
# renderizado en el aviso, y no hay ninguna razón para que lleve markup.
_DIARIO_SAFE_RE = re.compile(r"[^\w .·/()-]", re.UNICODE)
MAX_DIARIO_CHARS: Final[int] = 40


@dataclass(frozen=True)
class PublishedOn:
    """Una publicación en el diario oficial, localizada y con respaldo.

    No lleva plazo ni nada calculado: es un dato de entrada para `rules`.

    `via` dice CÓMO se localizó, y no es decorativo: acaba escrito en la
    evidencia del correo. Una fecha leída del sumario que archivamos nosotros y
    una fecha que ha encontrado una búsqueda en internet no se han ganado la
    misma confianza, y quien lee el aviso tiene derecho a saber cuál está
    mirando sin abrir nada.
    """

    fecha: date
    url: str
    diario: str = ""
    evidencia: str = ""
    consultas: tuple[str, ...] = ()
    via: Literal["busqueda", "archivo"] = "busqueda"

    @property
    def etiqueta(self) -> str:
        """Cómo se cuenta esto en la evidencia del plazo derivado.

        Sin fecha dentro: la pinta `rules` a continuación de la etiqueta, igual
        que con las demás bases. Lo que sí dice es de dónde salió —«localizada
        por búsqueda», «según el sumario archivado»—, porque quien recibe el
        correo tiene que poder distinguirla de la que publica el registro sin
        abrir nada.
        """
        nombre = f"el {self.diario}" if self.diario else "el diario oficial"
        if self.via == "archivo":
            return f"la publicación en {nombre} según el sumario archivado"
        return f"la publicación en {nombre} localizada por búsqueda"


def diario_hint(*textos: str | None) -> str | None:
    """En qué boletín dice la convocatoria que se publica, si lo dice.

    Sale de `textFin` («…su publicación en el DOCM») y del texto del registro.
    Acota la búsqueda al boletín correcto en vez de dejar que el modelo lo
    adivine, que es de donde salen las notas de prensa.
    """
    for texto in textos:
        match = _DIARIO_HINT_RE.search(texto or "")
        if match is not None:
            return match.group(1).strip()
    return None


def is_official(url: str) -> bool:
    """¿El host respalda una publicación oficial? Ver `OFFICIAL_HOSTS`."""
    host = domain_of(url)
    if not host:
        return False
    if any(host == known or host.endswith("." + known) for known in OFFICIAL_HOSTS):
        return True
    return any(host.endswith(suffix) for suffix in OFFICIAL_SUFFIXES)


SYSTEM_PROMPT: Final[str] = """Eres un localizador de publicaciones en diarios \
oficiales españoles. Recibes los datos públicos de una convocatoria de subvención \
y tienes que averiguar, BUSCANDO EN LA WEB, en qué fecha se publicó su extracto o \
su resolución en el diario oficial que corresponda (DOCM, BOE, boletín provincial…).

Busca las veces que haga falta y reformula la consulta si los primeros resultados \
no son el diario oficial. Una búsqueda por el nombre de la convocatoria suele \
devolver notas de prensa, portales de ayudas y ediciones de años anteriores: nada \
de eso respalda una fecha de publicación. Prueba por el número de la convocatoria, \
por el organismo, por el sumario del boletín en las fechas posibles.

NO calcules plazos. NO digas hasta cuándo se pueden presentar solicitudes, ni \
cuántos días hay, ni cuándo vence. Esa cuenta la hace otro componente a partir de \
lo que tú devuelvas; lo único que se te pide es la FECHA DE PUBLICACIÓN y la URL \
donde consta.

La publicación es SIEMPRE posterior o igual al alta en la Base de Datos Nacional \
de Subvenciones que se te indica, y anterior o igual a la fecha de hoy. Si la \
fecha que encuentras cae fuera de esa ventana, has dado con otra edición o con \
otra convocatoria: sigue buscando o responde que no la encuentras.

La `url` tiene que ser del PROPIO BOLETÍN (docm.jccm.es, boe.es, el boletín \
provincial…). Un portal de ayudas, un agregador de subvenciones o una nota de \
prensa que cuenten la misma fecha NO sirven de respaldo y se rechazan, así que \
contestar con uno de ellos es tirar el trabajo. Si el enlace del boletín lleva \
la fecha en la dirección, ese es el bueno.

Si no la localizas con una fuente oficial que la respalde, responde \
`{"encontrada": false}`. Quedarse sin fecha es la respuesta correcta cuando no la \
hay: una fecha inventada es peor que ninguna.

FORMATO DE SALIDA
Devuelve SOLO un objeto JSON, sin markdown ni comentarios:
{"encontrada": true|false,
 "fecha_publicacion": "YYYY-MM-DD" o null,
 "diario": "<nombre corto del boletín, p. ej. DOCM>" o null,
 "url": "<URL de la página del boletín donde consta>" o null,
 "evidencia": "<qué has visto que lo dice, en una línea>"}"""


_MESES: Final[tuple[str, ...]] = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)

# Tope de meses que se enumeran. Con más, la lista deja de acotar nada y el
# modelo se queda otra vez con el año a secas.
_MAX_MONTHS_IN_PROMPT: Final[int] = 4


def _months_between(desde: date, hasta: date) -> str:
    """Los meses en los que puede caer la publicación, en letra y en español."""
    if desde > hasta:
        return ""
    meses: list[str] = []
    year, month = desde.year, desde.month
    while (year, month) <= (hasta.year, hasta.month):
        meses.append(f"{_MESES[month - 1]} de {year}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        if len(meses) > _MAX_MONTHS_IN_PROMPT:
            return ""
    if len(meses) == 1:
        return meses[0]
    return f"{', '.join(meses[:-1])} o {meses[-1]}"


def seed_query(
    *,
    titulo: str,
    organismo: str | None = None,
    diario: str | None = None,
    ventana: str = "",
) -> str:
    """La primera consulta, construida y no adivinada.

    El orden y las piezas están MEDIDOS sobre el caso de control (13/08/2026,
    Tavily). Con «título + organismo + siglas del diario + mes en letra» el PDF
    del DOCM sale como primer resultado con 0,93 y sin competencia; quitando el
    organismo no sale nada, y quitando las tildes tampoco — la misma consulta
    escrita «Fundacion ... adquisicion» devuelve notas de prensa. Por eso el
    texto viaja tal cual llega del registro, sin normalizar.

    Dejar esto al modelo era la diferencia entre acertar 1 de 6 y acertar
    siempre: no es una consulta difícil de escribir, es que hay que saber esto.
    """
    partes = [titulo.strip()]
    if organismo:
        partes.append(organismo.strip())
    if diario:
        partes.append(diario.strip())
    if ventana:
        partes.append(ventana)
    return " ".join(p for p in partes if p)


def build_user_prompt(
    *,
    titulo: str,
    organismo: str | None = None,
    codigo_bdns: str | None = None,
    ficha_url: str | None = None,
    diario: str | None = None,
    alta_bdns: date | None = None,
    today: date,
) -> str:
    """Monta la consulta SOLO con datos públicos del registro.

    Invariante RGPD del proyecto: la consulta que sale a internet no se
    construye jamás con datos de la ONG ni de su corpus. Aquí eso se garantiza
    por la forma de la firma —no hay ningún parámetro por el que pueda entrar
    ese material— y lo verifica `tests/unit/test_rgpd_invariant.py`. Título,
    organismo convocante, código BDNS y ficha del registro son públicos: los
    publica la propia Base de Datos Nacional de Subvenciones.
    """
    lines = [f"Convocatoria: {titulo}"]
    if organismo:
        lines.append(f"Organismo convocante: {organismo}")
    if codigo_bdns:
        lines.append(f"Código BDNS: {codigo_bdns}")
    if diario:
        lines.append(f"Diario oficial en el que se publica: {diario}")
    if alta_bdns is not None:
        lines.append(
            f"Alta en la Base de Datos Nacional de Subvenciones: "
            f"{alta_bdns.isoformat()} (la publicación NO puede ser anterior a "
            "esta fecha, y normalmente son días después)"
        )
    if ficha_url:
        lines.append(f"Ficha en el registro: {ficha_url}")
    lines.append(f"Fecha de hoy: {today.isoformat()}")
    # El mes es lo que más acota la búsqueda, y no hay que adivinarlo: la
    # ventana sale del alta y de hoy. Dárselo escrito en letra le ahorra
    # deducirlo —que es donde se equivocaba, poniendo solo el año— y le pone en
    # la mano el término que hace que aparezca el boletín.
    ventana = _months_between(alta_bdns or today, today)
    if ventana:
        lines.append(f"La publicación es de {ventana}.")
    lines.append(
        "¿En qué fecha se publicó esta convocatoria en el diario oficial, y "
        "dónde consta?"
    )
    return "\n".join(lines)


def _as_dict(payload: dict[str, Any] | list[Any]) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        return payload
    for entry in payload:
        if isinstance(entry, dict):
            return entry
    return None


def _clean_diario(raw: str) -> str:
    return _DIARIO_SAFE_RE.sub("", raw).strip()[:MAX_DIARIO_CHARS]


def parse_answer(
    answer: SearchAnswer,
    *,
    today: date,
    alta_bdns: date | None,
) -> PublishedOn | None:
    """Convierte la respuesta de la búsqueda en una publicación, o en nada.

    Seis guardas en orden. Cualquier fallo devuelve `None`: no hay confianza
    degradada ni «casi», porque un «casi» acabaría siendo la base de un cálculo
    de plazo que la usuaria lee como si fuera un dato.
    """
    try:
        payload = _as_dict(extract_json_object(answer.text))
    except ValueError:
        log.info("publication.sin_json", raw=(answer.text or "")[:200])
        return None
    if payload is None:
        return None

    if payload.get("encontrada") is False:
        log.info("publication.no_encontrada", consultas=list(answer.queries))
        return None

    # G1 — respuesta utilizable: fecha en ISO y URL. Sin las dos no hay dato.
    fecha = rules.parse_api_date(str(payload.get("fecha_publicacion") or ""))
    url = str(payload.get("url") or "").strip()[:MAX_URL_CHARS]
    if fecha is None or not url.lower().startswith(("http://", "https://")):
        log.info(
            "publication.respuesta_incompleta",
            fecha=payload.get("fecha_publicacion"),
            url=url[:120],
        )
        return None

    # G2 — anclaje en la búsqueda. La URL tiene que caer en un dominio que la
    # búsqueda dice haber consultado. Es el equivalente de la guarda G1 de
    # `deadline.llm`: nada que el modelo no haya visto de verdad. Sin citas, lo
    # que hay es un recuerdo, y un recuerdo de una fecha es justo lo que no se
    # puede usar.
    if not answer.grounded or not answer.cites(url):
        log.info(
            "publication.url_no_citada",
            url=url[:120],
            citados=[c.domain for c in answer.citations],
        )
        return None

    # G3 — fuente oficial. Una nota de prensa o un agregador de ayudas pueden
    # mencionar la publicación; no la respaldan.
    if not is_official(url):
        log.info("publication.host_no_oficial", url=url[:120], host=domain_of(url))
        return None

    # G4 — la URL manda sobre lo que diga el modelo. Los boletines publican por
    # fecha y la llevan en la ruta del enlace, así que cuando la hay no hace
    # falta creerse nada: si la fecha declarada no cuadra con la de su propia
    # URL, o el enlace no es de ese día o la fecha se la ha inventado, y
    # cualquiera de las dos cosas invalida el par.
    en_la_url = date_in_url(url)
    if en_la_url is not None and en_la_url != fecha:
        log.info(
            "publication.fecha_no_cuadra_con_la_url",
            declarada=fecha.isoformat(),
            en_la_url=en_la_url.isoformat(),
            url=url[:120],
        )
        return None

    # G5 — coherencia con el registro. El art. 20.8 de la Ley 38/2003 obliga a
    # registrar la convocatoria en la BDNS ANTES de publicar su extracto, así
    # que el alta va siempre por delante. Es la guarda que mata las ediciones de
    # años anteriores, que es el ruido medido de esta búsqueda.
    if alta_bdns is not None and fecha < alta_bdns:
        log.info(
            "publication.anterior_al_alta",
            fecha=fecha.isoformat(),
            alta=alta_bdns.isoformat(),
        )
        return None

    # G6 — ventana de plausibilidad. Nada del futuro (aún no se ha publicado) ni
    # de hace más de medio año (ningún plazo relativo contado desde ahí sigue
    # abierto: lo encontrado es otra edición).
    if not (today - timedelta(days=MAX_AGE_DAYS) <= fecha <= today):
        log.info("publication.fecha_implausible", fecha=fecha.isoformat())
        return None

    return PublishedOn(
        fecha=fecha,
        url=url,
        diario=_clean_diario(str(payload.get("diario") or "")),
        evidencia=str(payload.get("evidencia") or "").strip()[:MAX_EVIDENCE_CHARS],
        consultas=answer.queries,
    )


async def lookup_publication_date(
    search: WebSearch,
    *,
    titulo: str,
    today: date,
    organismo: str | None = None,
    codigo_bdns: str | None = None,
    ficha_url: str | None = None,
    diario: str | None = None,
    alta_bdns: date | None = None,
) -> PublishedOn | None:
    """Una búsqueda. Nunca levanta: como mucho devuelve `None`.

    La fecha de publicación es un dato de conveniencia igual que el plazo. Si el
    backend no responde, se agota la cuota o no hay clave, la convocatoria sigue
    su camino al correo con la base estimada de siempre — que es exactamente el
    comportamiento de hoy. El correo no puede depender de esto.
    """
    ventana = _months_between(alta_bdns or today, today)
    try:
        answer = await search.search(
            system=SYSTEM_PROMPT,
            user=build_user_prompt(
                titulo=titulo,
                organismo=organismo,
                codigo_bdns=codigo_bdns,
                ficha_url=ficha_url,
                diario=diario,
                alta_bdns=alta_bdns,
                today=today,
            ),
            max_tokens=SEARCH_MAX_TOKENS,
            seed_query=seed_query(
                titulo=titulo, organismo=organismo, diario=diario, ventana=ventana
            ),
        )
    except (RateLimitError, ProviderError) as exc:
        log.warning("publication.backend_error", error=str(exc))
        return None
    except Exception as exc:  # pragma: no cover — red imprevisible
        log.warning("publication.error", error=str(exc))
        return None

    found = parse_answer(answer, today=today, alta_bdns=alta_bdns)
    log.info(
        "publication.done",
        modelo=getattr(search, "model", None),
        codigo=codigo_bdns,
        encontrada=found is not None,
        fecha=found.fecha.isoformat() if found else None,
        url=found.url if found else None,
        # Las consultas que ejecutó el modelo: sin esto no hay manera de saber
        # si reformuló o se quedó en la primera, que es lo único que justifica
        # usar búsqueda-como-herramienta.
        consultas=list(answer.queries),
    )
    return found


def build_publication_search(settings: Settings) -> WebSearch | None:
    """El buscador configurado, o `None` — que significa «como hasta ahora».

    Apagado por defecto detrás de `GRANT_PUBLICATION_SEARCH_ENABLED`, igual que la
    traza del embudo: esto sale a internet y gasta cuota, así que se enciende a
    conciencia. Sin las claves que necesita tampoco arranca, y lo dice en el log
    en vez de fallar más adelante.
    """
    if not settings.publication_search_enabled:
        return None
    if not settings.tavily_api_key:
        log.warning("publication.sin_api_key")
        return None

    from grant_radar.enrichment.tavily_search import TavilyAgenticSearch
    from grant_radar.gate.cascade_builder import build_gate_cascade

    # El razonamiento va por la cascada del gate, no por una pata suelta: es la
    # que ya tiene medidas las cuotas gratuitas y el fallback ordenado
    # (Gemini → Groq → Gemma → local) para cuando la primera dice 429.
    cascade = build_gate_cascade(settings)
    if cascade is None:
        log.warning("publication.sin_cascada")
        return None
    return TavilyAgenticSearch(api_key=settings.tavily_api_key, cascade=cascade)


__all__ = [
    "MAX_AGE_DAYS",
    "OFFICIAL_HOSTS",
    "SEARCH_MAX_TOKENS",
    "SYSTEM_PROMPT",
    "PublishedOn",
    "build_publication_search",
    "build_user_prompt",
    "diario_hint",
    "is_official",
    "lookup_publication_date",
    "parse_answer",
]
