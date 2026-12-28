"""Orquestación de las fuentes de plazo y regla de qué gana.

Está partido en dos por una razón práctica: `resolve_offline` no toca red ni
cuota y puede correr sobre TODOS los candidatos antes del gate, mientras que
`resolve_online` descarga las bases y llama al modelo, así que solo se pasa por
lo que va a acabar en el correo.

El orden importa además por un detalle de implementación:
`extract_convocatoria_pdf` exige `opp.id`, es decir, exige estar persistida. Por
eso la parte cara va después del bucle de persistencia y no antes del gate —
hacerlo antes perdería la deduplicación por hash y volvería a descargar los
mismos PDF cada día.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import httpx
import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import llm, publication, rules
from grant_radar.deadline.archive import DOCMArchive
from grant_radar.deadline.model import (
    UNKNOWN,
    ResolvedDeadline,
    better,
)
from grant_radar.deadline.publication import PublishedOn
from grant_radar.enrichment.base import WebSearch
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.gate.schema import GateVerdict

if TYPE_CHECKING:  # pragma: no cover
    from grant_radar.config.settings import Settings

log = structlog.get_logger(__name__)

# Tope de llamadas al modelo por pasada. Con ~21 requests diarias de gate sobre
# los 500 RPD de la pata primaria, 12 más caben de sobra; lo que no puede pasar
# es que un día con 80 convocatorias nuevas se coma la cuota del gate.
MAX_LLM_ITEMS_PER_RUN: Final[int] = 12

# Confianza mínima para que un plazo viaje al gate como contexto. Deja fuera a
# `derivado` y `llm` a propósito: son los que más falso positivo tienen, y su
# único efecto posible allí sería que el modelo cierre una convocatoria viva.
MIN_CONFIDENCE_FOR_GATE: Final[float] = 0.8

# Por debajo de esto el PDF no tiene capa de texto (escaneado). No se gasta
# llamada de modelo en preguntarle por un documento vacío.
MIN_TEXT_CHARS: Final[int] = 200

# Techo de la fase entera. El correo no espera a los plazos: si la red va lenta
# se manda con lo que haya, que es justo lo que se hacía antes de todo esto.
PHASE_TIMEOUT_SECONDS: Final[float] = 120.0

# Espaciado entre llamadas al modelo, el mismo que usa `gate.batch`: la pata
# primaria admite 15 RPM.
LLM_MIN_INTERVAL_SECONDS: Final[float] = 4.0

# Cortesía hacia las sedes públicas, por host. La fase 4.5 no tenía ninguna: el
# único espaciado que había era el del modelo, que es cortesía hacia Groq y no
# hacia el ayuntamiento de turno. Hoy salía bien por accidente —ese sleep caía
# entre medias—, y al arreglar B5 dejaba de haber nada frenando las peticiones.
HOST_MIN_INTERVAL_SECONDS: Final[float] = 1.0

# Tope de búsquedas de la fecha de publicación por pasada. En el barrido
# auditado del 12/08/2026 eran 15 convocatorias de 167 las que tenían base
# estimada y acababan en el correo, así que 15 cubre la población medida sin
# dejar que un día raro se lleve la cuota por delante.
MAX_PUBLICATION_LOOKUPS_PER_RUN: Final[int] = 15

# Espaciado entre búsquedas. Mismo criterio que el del modelo: la pata gratuita
# de Gemini admite 15 RPM, y esto no se paraleliza.
PUBLICATION_MIN_INTERVAL_SECONDS: Final[float] = 4.0

# Cuándo se considera agotado un documento cacheado. La caché no caducaba nunca:
# bastaba UNA fila para esa opportunity y se devolvía tal cual para siempre, sin
# mirar antigüedad ni si había servido de algo. En producción eso dejó
# congeladas siete convocatorias con las BASES REGULADORAS —publicadas años
# antes, y que por diseño remiten a la convocatoria para el plazo—, de modo que
# los arreglos de `urljoin` y de los magic bytes no las desatascaban: nunca se
# volvía a bajar nada.
CACHE_MAX_AGE_DAYS: Final[int] = 15

# Rango a partir del cual se deja de buscar: una fecha leída en el texto ya no
# la mejora ningún cálculo, así que no merece la pena bajarse el PDF.
#
# Se queda en 3 (`texto`) al añadir `registro_texto` en el 4, y no se mueve al 4:
# subirlo dejaría de cortar con una fecha explícita del PDF y volvería a bajar
# documentos y a buscar publicaciones teniendo ya la respuesta. Lo que sí deja
# de valer es leerlo como «de aquí para arriba no hay nada que mejorar»: un
# `registro_texto` CALCULADO desde un ancla estimada tiene rango 4 y sigue
# mejorando si se encuentra la publicación real. Ese matiz lo lleva
# `ResolvedDeadline.calculada`, no el rango — ver `needs_publication_lookup`.
_GOOD_ENOUGH_RANK: Final[int] = 3


@dataclass
class DeadlineStats:
    """Recuento por origen. Va al log del run y a `RunResult`."""

    total: int = 0
    humano: int = 0
    registro: int = 0
    # Un campo por origen: `count` hace `setattr(self, resolved.origen, ...)`,
    # así que añadir un origen sin añadirlo aquí revienta el run entero.
    registro_texto: int = 0
    texto: int = 0
    derivado: int = 0
    llm: int = 0
    desconocido: int = 0
    documentos_descargados: int = 0
    llm_requests: int = 0
    # Búsquedas de la fecha de publicación: cuántas se lanzaron y cuántas
    # devolvieron una publicación con respaldo. La diferencia entre las dos es
    # la medida honesta de si la vía sirve, y por eso van separadas.
    publicaciones_buscadas: int = 0
    publicaciones_encontradas: int = 0
    # Consultas al archivo del DOCM. Van aparte de `publicaciones_buscadas`
    # porque son de otra naturaleza: no salen a internet ni gastan cuota. Que
    # esta suba y la otra baje es exactamente el efecto que se buscaba.
    publicaciones_en_archivo: int = 0

    def count(self, resolved: ResolvedDeadline) -> None:
        self.total += 1
        setattr(self, resolved.origen, getattr(self, resolved.origen) + 1)

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "humano": self.humano,
            "registro": self.registro,
            "registro_texto": self.registro_texto,
            "texto": self.texto,
            "derivado": self.derivado,
            "llm": self.llm,
            "desconocido": self.desconocido,
            "documentos": self.documentos_descargados,
            "llm_requests": self.llm_requests,
            "publicaciones_en_archivo": self.publicaciones_en_archivo,
            "publicaciones_buscadas": self.publicaciones_buscadas,
            "publicaciones_encontradas": self.publicaciones_encontradas,
        }

    @property
    def resueltos(self) -> int:
        return self.total - self.desconocido


# --- Fuentes individuales -------------------------------------------------

def current_deadline(opp: Opportunity) -> ResolvedDeadline:
    """Lo que la opportunity ya trae, como `ResolvedDeadline`.

    `calculada` no se reconstruye y `base_estimada` sí, aunque las dos vengan de
    `rules`. No es una incoherencia: `calculada` solo sirve DENTRO de una
    resolución —decide si vale la pena buscar la publicación— y ahí siempre hay
    un `resolved` recién hecho que la trae. `base_estimada` sirve DESPUÉS, cuando
    se decide si la convocatoria sigue abierta, y ese momento lee de la base sin
    volver a resolver nada. Por eso una se persiste y la otra no.
    """
    if opp.deadline is None:
        return UNKNOWN
    return ResolvedDeadline(
        fecha=opp.deadline,
        origen=opp.deadline_origin,
        confianza=opp.deadline_confidence if opp.deadline_confidence is not None else 1.0,
        evidencia=opp.deadline_evidence or "",
        fuente_url=opp.deadline_source_url,
        base_estimada=opp.deadline_base_estimada,
    )


def registry_deadline(opp: Opportunity) -> ResolvedDeadline:
    """`fechaFinSolicitud` del registro BDNS. La fuente más fiable que hay."""
    fecha = rules.parse_api_date((opp.registry or {}).get("fecha_fin"))
    if fecha is None:
        return UNKNOWN
    return ResolvedDeadline(
        fecha=fecha,
        origen="registro",
        confianza=1.0,
        evidencia="fechaFinSolicitud del registro BDNS",
        fuente_url=opp.url,
    )


# Confianza de una fecha que el registro escribe entera en `textFin`
# («17/09/2026»). No es `fechaFinSolicitud` —por eso no entra como `registro`—
# pero la escribe el mismo organismo convocante en el mismo formulario, así que
# vale bastante más que una fecha pescada de un PDF.
_REGISTRY_TEXT_CONFIDENCE: Final[float] = 0.95


_DIA_SIGUIENTE_RE = re.compile(
    r"^(?:desde\s+|a\s+partir\s+)?(?:del?\s+|al?\s+)?(?:el\s+)?d[íi]as?\s+siguiente",
    re.IGNORECASE,
)


def _registry_term(opp: Opportunity) -> str:
    """El plazo tal y como lo redacta el registro, junto si venía en dos trozos."""
    registry = opp.registry or {}
    text = str(registry.get("text_fin") or "").strip()
    if not rules.is_bare_amount(text):
        return text
    # Hay quien reparte la frase entre las dos casillas del formulario: «10 días
    # hábiles» en el fin y «Desde el día siguiente a la publicación en el BOP» en
    # el inicio (943981, real). La primera sola no dice desde cuándo.
    inicio = str(registry.get("text_inicio") or "").strip()
    # «Al día siguiente de su publicación» (950629) dice lo mismo sin «desde».
    inicio = _DIA_SIGUIENTE_RE.sub("desde el día siguiente", inicio)
    return f"{text} {inicio[:1].lower()}{inicio[1:]}".strip()


def registry_text_deadline(
    opp: Opportunity, *, today: date, base: BaseDate
) -> ResolvedDeadline:
    """El plazo que el registro BDNS redacta en `textFin`.

    Es la fuente que arregla el caso que dejó la primera pasada a 0 de 8. La
    900123 no tiene `fechaFinSolicitud`, pero sí
    `textFin = "15 días hábiles desde el día siguiente a su publicación en el
    DOCM"`, que el catálogo de `rules` convierte en fecha sin descargar nada ni
    gastar una llamada de modelo.

    Dos formas llegan por aquí y las dos se aprovechan:

    - Una fecha entera («17/09/2026», «hasta el día 28 de agosto de 2026»).
    - Un plazo relativo, que se cuenta desde `base`.

    Las dos salen con origen `registro_texto`, por encima de `texto`. El origen
    dice QUIÉN lo escribió, y las dos las escribió el convocante en la casilla
    «plazo» del formulario BDNS: lo que cambia entre ellas es si la fecha venía
    hecha o la hemos calculado nosotros, y eso lo lleva `calculada`.

    Antes la forma relativa salía `derivado` y la entera `texto`, y las dos
    perdían contra la prosa de un PDF. Los dos casos de la auditoría son
    exactamente eso: la 917195 («QUINCE DÍAS NATURALES a partir de la
    publicación…», 2026-07-20) perdió contra un periodo de EJECUCIÓN leído del
    PDF (2027-06-30, `texto`, 0.85) por rango; la 913259 («10 días hábiles desde
    día siguiente a publicación», 2026-07-03) perdió contra un plazo de
    RESOLUCIÓN (2026-12-21) que empataba a rango y a confianza y ganaba el
    desempate de vigencia por estar viva.
    """
    text = _registry_term(opp)
    if not text:
        return UNKNOWN

    # `textFin` suele ser la fecha a pelo, sin ninguna de las fórmulas que busca
    # el catálogo («hasta el», «finaliza el»). Se prueba primero como fecha
    # suelta, que es lo que el catálogo no puede hacer sobre un texto corrido.
    entera = rules.parse_spanish_date(text, today=today)
    if entera is not None:
        return ResolvedDeadline(
            fecha=entera,
            origen="registro_texto",
            confianza=_REGISTRY_TEXT_CONFIDENCE,
            evidencia=f"plazo del registro BDNS: «{text}»",
            fuente_url=opp.url,
        )

    resolved = rules.extract_deadline_from_text(
        text,
        today=today,
        base_date=base.fecha,
        base_is_estimated=base.estimada,
        base_label=base.etiqueta,
        base_display=base.para_mostrar,
        # El campo es corto: la ventana por defecto sobra, pero acotarla evita
        # depender de un default pensado para PDFs de 30.000 caracteres.
        window=max(len(text), 1),
        fuente_url=opp.url,
    )
    if not resolved.is_known:
        return UNKNOWN
    return ResolvedDeadline(
        fecha=resolved.fecha,
        origen="registro_texto",
        confianza=resolved.confianza,
        evidencia=f"plazo del registro BDNS: «{text}» — {resolved.evidencia}",
        fuente_url=opp.url,
        # `rules` ya distingue la fecha escrita de la contada desde el ancla; el
        # origen las unifica y esto es lo que conserva la diferencia. Lo mismo
        # con el ancla: un `textFin` relativo contado desde el alta en BDNS es
        # un SUELO aunque el plazo lo escriba el convocante, y el origen
        # `registro_texto` —que habla de quién lo escribió— no puede decirlo.
        calculada=resolved.calculada,
        base_estimada=resolved.base_estimada,
    )


def verdict_deadline(verdict: GateVerdict | None) -> ResolvedDeadline:
    """El `deadline_iso` del gate, como último recurso.

    Antes esto solo se pintaba en el correo y no llegaba a
    `opportunities.deadline`, así que el panel enseñaba «sin plazo» para algo
    que el aviso mostraba con fecha. Ahora entra por la misma puerta que el
    resto y con el rango más bajo de la escala.
    """
    if verdict is None or not verdict.deadline_iso:
        return UNKNOWN
    try:
        fecha = date.fromisoformat(verdict.deadline_iso[:10])
    except ValueError:
        return UNKNOWN
    return ResolvedDeadline(
        fecha=fecha,
        origen="llm",
        confianza=0.5,
        evidencia="deducida por el evaluador del gate",
    )


@dataclass(frozen=True)
class BaseDate:
    """Desde cuándo cuenta un plazo relativo, y hasta qué punto nos lo creemos.

    `fecha` es el ANCLA en el sentido del art. 30 de la Ley 39/2015: el día 0,
    el de la publicación. NO el día siguiente. La aritmética de `rules`
    (`add_business_days`, `add_natural_days`) ya cuenta el día siguiente al
    ancla como día 1, así que sumarlo aquí lo contaba dos veces y todo plazo
    relativo salía un día tarde. Las cinco ramas de `base_date_for` mantienen
    esta única convención; si alguna se aparta, el bug vuelve.

    `mostrada` es la fecha que se enseña en el correo cuando NO coincide con el
    ancla. Solo ocurre con `fechaInicioSolicitud`, que es el día 1 de la ventana
    y cuyo ancla es el día anterior — un día que no significa nada para quien
    lee el aviso y que no aparece en ninguna fuente.

    `fecha` es `None` cuando NO HAY ANCLA: ninguna fuente dice desde cuándo
    cuenta el plazo. No es un caso de error, es el caso honesto — y `rules` lo
    trata como tal, devolviendo `desconocido` para cualquier plazo relativo y
    dejando intactas las fechas explícitas, que no necesitan ancla.
    """

    fecha: date | None
    estimada: bool
    etiqueta: str
    mostrada: date | None = None

    @property
    def para_mostrar(self) -> date | None:
        """La fecha que se pinta en la evidencia: el ancla salvo excepción."""
        return self.mostrada if self.mostrada is not None else self.fecha


class _Pacer:
    """Espaciado mínimo entre eventos, aplicado solo cuando el evento ocurre.

    El espaciado del modelo estaba en el bucle de items: bastaba UNA llamada en
    el item 2 para que los diecisiete siguientes durmieran cuatro segundos cada
    uno sin volver a llamar a nadie. Con 19 items eso son hasta 72 de los 120
    segundos del presupuesto de fase gastados en sleeps puros, y con el timeout
    tirando los resultados (B4) el acantilado quedaba muy cerca.
    """

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._last: dict[str, float] = {}

    async def wait(self, key: str = "") -> None:
        if self._interval <= 0:
            return
        loop = asyncio.get_running_loop()
        previous = self._last.get(key)
        if previous is not None:
            pending = self._interval - (loop.time() - previous)
            if pending > 0:
                await asyncio.sleep(pending)
        self._last[key] = loop.time()

    async def wait_for_url(self, url: str) -> None:
        """Espaciado por host: dos sedes distintas no se esperan la una a la otra."""
        await self.wait(urlsplit(url).netloc.lower())


def _diario_publication_date(registry: Mapping[str, object]) -> date | None:
    """La fecha de publicación en el diario oficial, si el registro la da.

    Es la mejor base que existe: los plazos relativos de lo autonómico cuentan
    literalmente desde ella. Solo viene en una minoría de convocatorias.
    """
    anuncios = registry.get("anuncios")
    if not isinstance(anuncios, list):
        return None
    fechas = [
        parsed
        for anuncio in anuncios
        if isinstance(anuncio, dict)
        and (parsed := rules.parse_api_date(str(anuncio.get("fecha_publicacion") or "")))
    ]
    # La más temprana: si hubo varias publicaciones, el plazo cuenta desde la
    # primera, y equivocarse hacia atrás solo adelanta el aviso.
    return min(fechas) if fechas else None


def base_date_for(opp: Opportunity, text: str = "") -> BaseDate:
    """Desde cuándo cuenta un plazo relativo, en orden de fiabilidad.

    Las tres primeras son fechas REALES —publicadas por el registro o impresas
    en la cabecera del diario oficial—; `fecha_recepcion` es una aproximación, y
    va marcada como tal para que arrastre penalización de confianza y se diga en
    el correo. Si no hay ninguna, no hay ancla: `fecha` sale `None`.

    `fecha_recepcion` merece una explicación, porque es la que más se usa y la
    que no es exacta. Es el alta en BDNS, no la publicación en el DOCM. Pero el
    art. 20.8 de la Ley 38/2003 obliga a registrar la convocatoria en la Base de
    Datos Nacional ANTES de publicar su extracto en el diario oficial, así que
    el alta va siempre por delante: la fecha que sale de aquí es un SUELO de la
    real. Contar desde antes adelanta el aviso, que es el error recuperable —
    llegar tarde no lo es.

    NO HAY una rama que caiga a `detected_at`, y quitarla fue deliberado. Contar
    «20 días naturales desde la publicación» desde el día en que NOSOTROS vimos
    la convocatoria da una fecha que no ha fijado nadie: el plazo es real, el
    ancla es nuestra, y el resultado se presenta al lado de fechas oficiales sin
    nada que lo distinga. La auditoría de agosto de 2026 encontró cuatro así
    —tres ya enviadas—, y dos de ellas venían de cláusulas de documentos de 2012
    y 2024 que llevaban años cerradas mientras el correo las daba por vivas.

    ESTO BAJA LA COBERTURA DE PLAZOS Y ES LO CORRECTO. Si alguien ve caer el
    recuento de `derivado` y le tienta devolver la rama: el criterio del
    proyecto es que una fecha inventada es PEOR que ninguna fecha, porque la
    usuaria se fía. La vía que sí recupera estos casos es
    `deadline.publication`, que busca la publicación de verdad; si esa búsqueda
    no la encuentra, «no la sé» es la respuesta honesta.

    Todas las ramas devuelven el ANCLA (día 0), nunca el día siguiente: ver la
    convención en `BaseDate`. El «día siguiente a la publicación» del articulado
    lo pone la aritmética de `rules`, que arranca a contar en ancla+1.
    """
    registry = opp.registry or {}

    inicio = rules.parse_api_date(registry.get("fecha_inicio"))
    if inicio is not None:
        # La apertura publicada es el DÍA 1 de la ventana, no el día 0: su ancla
        # es la víspera. Es la única rama cuyo ancla no se publica en ninguna
        # parte, así que en el correo se sigue enseñando la apertura (`mostrada`).
        return BaseDate(
            inicio - timedelta(days=1),
            False,
            "la apertura publicada en el registro BDNS",
            mostrada=inicio,
        )

    publicacion = _diario_publication_date(registry)
    if publicacion is not None:
        return BaseDate(publicacion, False, "el anuncio en el diario oficial")

    if text:
        cabecera = rules.find_publication_date(text, today=opp.detected_at.date())
        if cabecera is not None:
            return BaseDate(cabecera, False, "la cabecera del diario oficial")

    recepcion = rules.parse_api_date(registry.get("fecha_recepcion"))
    if recepcion is not None:
        return BaseDate(recepcion, True, "el alta en el registro BDNS")

    # Sin ancla. Queda `estimada=True` para que la búsqueda de la publicación
    # pueda pisarla (`_prefer_publication`): es la única vía que recupera estos
    # casos, y con `estimada=False` se quedarían sin fecha para siempre.
    return BaseDate(None, True, "sin fecha de publicación conocida")


# --- Resolución -----------------------------------------------------------

def resolve_offline(
    opp: Opportunity,
    *,
    today: date,
    verdict: GateVerdict | None = None,
    ignore_current: bool = False,
    base_override: BaseDate | None = None,
) -> ResolvedDeadline:
    """Todo lo que se puede saber sin tocar la red. Gratis y sin cuota.

    El `today` viaja a `better` en todas las comparaciones: a igual rango y
    confianza, una fecha viva le gana a una pasada, y este camino es el que
    corre sobre TODOS los candidatos antes del gate.

    `ignore_current` no arranca de la fecha ya guardada. Sin él la resolución es
    circular: lo almacenado entra como candidato, `better` lo conserva mientras
    nada lo supere, y entonces el catálogo NO PUEDE contradecirse a sí mismo. Es
    lo que dejó cuatro fechas falsas clavadas en la base después de arreglar las
    guardas que las habrían impedido.

    `base_override` sustituye la base que se deduciría del registro, y lo usa la
    re-derivación con la publicación localizada por búsqueda: el texto del plazo
    es el mismo, lo que cambia es desde cuándo se cuenta. Solo se aplica sobre
    una base ESTIMADA (ver `_prefer_publication`), así que nunca puede empeorar
    una fecha que el registro publica.
    """
    partida = UNKNOWN if ignore_current else current_deadline(opp)
    best = better(partida, registry_deadline(opp), today=today)
    if best.rank >= _GOOD_ENOUGH_RANK:
        return best

    base = base_override or base_date_for(opp, opp.raw_text or "")

    # El plazo redactado del registro va ANTES que el texto libre: lo escribe el
    # organismo convocante en un campo del formulario, no hay que interpretarlo
    # a partir del articulado.
    best = better(
        best, registry_text_deadline(opp, today=today, base=base), today=today
    )
    if best.rank >= _GOOD_ENOUGH_RANK:
        return better(best, verdict_deadline(verdict), today=today)

    if opp.raw_text:
        best = better(
            best,
            rules.extract_deadline_from_text(
                opp.raw_text,
                today=today,
                base_date=base.fecha,
                base_is_estimated=base.estimada,
                base_label=base.etiqueta,
                base_display=base.para_mostrar,
                fuente_url=opp.url,
            ),
            today=today,
        )

    return better(best, verdict_deadline(verdict), today=today)


# --- Fecha de publicación en el diario oficial ----------------------------

def needs_publication_lookup(opp: Opportunity, resolved: ResolvedDeadline) -> bool:
    """¿Merece la pena gastar una búsqueda en esta convocatoria?

    Las tres condiciones a la vez, y ninguna sobra:

    1. Lo que hay no es una fecha que ya escribiera alguien. Una fecha explícita
       del documento, o publicada por el registro, no la mejora ninguna
       búsqueda. La prueba es `calculada` y no el rango: `registro_texto` llega
       con rango 4 tanto cuando la fecha venía escrita —y entonces no hay nada
       que buscar— como cuando la hemos contado desde un ancla estimada, que es
       justo el caso que la publicación real arregla.
    2. La base que se usaría es ESTIMADA, o directamente no hay ancla. Es justo
       la población medida en la auditoría (15 de las 55 fechas deducidas del
       barrido), y las once que salían ya vencidas lo estaban por ese sesgo.
    3. Hay un plazo relativo que anclar. Sin él la fecha de publicación no se
       convierte en nada y la búsqueda sería una petición tirada.
    """
    if resolved.rank >= _GOOD_ENOUGH_RANK and not resolved.calculada:
        return False
    if not base_date_for(opp, opp.raw_text or "").estimada:
        return False
    textos = (_registry_term(opp), opp.raw_text or "")
    return any(rules.find_relative_terms(texto) for texto in textos if texto)


def _prefer_publication(base: BaseDate, publicacion: PublishedOn | None) -> BaseDate:
    """Sustituye la base por la publicación localizada, si procede.

    Solo pisa una base ESTIMADA. Una publicación que ya consta en `anuncios[]` o
    impresa en la cabecera del propio boletín es mejor dato que la que devuelve
    una búsqueda, y no hay ningún caso en que convenga cambiarla.
    """
    if publicacion is None or not base.estimada:
        return base
    return BaseDate(publicacion.fecha, False, publicacion.etiqueta)


def _cite_publication(
    resolved: ResolvedDeadline, publicacion: PublishedOn
) -> ResolvedDeadline:
    """Añade a la evidencia dónde consta la publicación desde la que se contó.

    El plazo sigue siendo `derivado`: la publicación es un dato ENCONTRADO, no
    una confirmación humana, y el correo tiene que seguir enseñándolo con
    reservas. Lo que cambia es que la reserva pasa a ser verificable de un clic.

    `base_estimada` se copia y NO se fuerza a False: quien decide si el ancla ha
    dejado de ser una estimación es `_prefer_publication`, y solo la pisa cuando
    de verdad ha encontrado la publicación. Ponerlo aquí a mano daría por firme
    lo que llegue por este camino sin mirar de dónde salió la fecha.
    """
    return ResolvedDeadline(
        fecha=resolved.fecha,
        origen=resolved.origen,
        confianza=resolved.confianza,
        evidencia=f"{resolved.evidencia} — publicación en {publicacion.url}",
        fuente_url=resolved.fuente_url,
        calculada=resolved.calculada,
        base_estimada=resolved.base_estimada,
    )


def build_publication_archive(settings: Settings) -> DOCMArchive:
    """El archivo del DOCM sobre la base del proyecto.

    Sin flag y sin condiciones, al contrario que `build_publication_search`:
    esto no sale a internet, no necesita clave y no puede gastar cuota. Lo peor
    que puede pasar es que el archivo esté vacío y no encuentre nada, que es
    exactamente el comportamiento de antes de que existiera.
    """
    from grant_radar.storage.repos import DOCMSumarioRepo

    return DOCMArchive(DOCMSumarioRepo(settings.db_path))


async def _lookup_archive(
    opp: Opportunity,
    *,
    archive: DOCMArchive,
    today: date,
    stats: DeadlineStats,
) -> PublishedOn | None:
    """La publicación según el archivo del DOCM. Determinista, gratis y sin red.

    Va SIEMPRE por delante de la búsqueda (`_lookup_publication`) y no depende
    de ningún flag: no sale a internet, no gasta cuota y no puede devolver algo
    que no esté archivado. Lo que encuentre aquí es una petición menos a Tavily
    y una respuesta que no hay que contrastar contra seis guardas, porque la
    fecha no la ha redactado nadie — es el día del boletín en el que consta.

    NUNCA levanta, igual que `publication.lookup_publication_date`: esto es un
    dato de conveniencia, y una base sin la tabla del archivo —una instalación
    sin migrar, un `db_path` de prueba— no puede dejar sin plazo a una
    convocatoria que se resuelve perfectamente sin él. Ese fallo se tragaba
    entero el `resolve_online` de la convocatoria y la dejaba en `desconocido`.
    """
    registry = opp.registry or {}
    stats.publicaciones_en_archivo += 1
    try:
        found = await archive.lookup(
            titulo=opp.title,
            today=today,
            organismo=opp.organism,
            url=opp.url,
            alta_bdns=rules.parse_api_date(registry.get("fecha_recepcion")),
            codigo_bdns=str(registry.get("codigo_bdns") or "") or None,
        )
    except Exception as exc:
        log.warning("deadline.archivo.error", error=str(exc))
        return None
    if found is not None:
        stats.publicaciones_encontradas += 1
    return found


async def _lookup_publication(
    opp: Opportunity,
    *,
    search: WebSearch,
    today: date,
    stats: DeadlineStats,
    pacer: _Pacer | None = None,
) -> PublishedOn | None:
    """Una búsqueda de la publicación, con su espaciado y su contabilidad."""
    if pacer is not None:
        await pacer.wait()
    stats.publicaciones_buscadas += 1
    registry = opp.registry or {}
    found = await publication.lookup_publication_date(
        search,
        titulo=opp.title,
        today=today,
        organismo=opp.organism,
        codigo_bdns=str(registry.get("codigo_bdns") or "") or None,
        ficha_url=opp.url,
        diario=publication.diario_hint(
            str(registry.get("text_fin") or ""),
            str(registry.get("text_inicio") or ""),
            opp.raw_text,
        ),
        # El alta acota la búsqueda por abajo: la publicación es posterior (art.
        # 20.8 de la Ley 38/2003). Es lo que descarta las ediciones de años
        # anteriores, que es el ruido medido de esta búsqueda.
        alta_bdns=rules.parse_api_date(registry.get("fecha_recepcion")),
    )
    if found is not None:
        stats.publicaciones_encontradas += 1
    return found


def _cache_is_exhausted(
    opp: Opportunity, downloaded_at: datetime | None, *, now: datetime
) -> bool:
    """¿Toca reintentar con otro documento en vez de reusar el cacheado?

    La condición es la honesta: **este documento no ha servido**. Es decir, la
    convocatoria sigue sin plazo de verdad —`desconocido`, o un `llm` que es el
    rango más bajo de la escala— y el documento ya tiene sus días. Si el plazo
    salió de ahí, no se toca: la caché sigue haciendo su trabajo y no se le pide
    nada a la sede.
    """
    if opp.deadline_origin not in ("desconocido", "llm"):
        return False
    if downloaded_at is None:
        return True
    return (now - downloaded_at) > timedelta(days=CACHE_MAX_AGE_DAYS)


async def _document_text(
    opp: Opportunity,
    *,
    db_path: Path,
    convocatorias_dir: Path,
    client: httpx.AsyncClient,
    stats: DeadlineStats,
    now: datetime | None = None,
    host_pacer: _Pacer | None = None,
    force_refresh: bool = False,
) -> list[tuple[str, str | None]]:
    """Textos de la convocatoria y la URL de cada uno. Lista vacía si no hay.

    Devuelve TODOS los documentos cacheados, no solo el último, y cuando toca
    reintentar añade el recién bajado SIN quitar los de antes. Así un reintento
    solo puede sumar: si el documento nuevo resulta peor, el bueno sigue en la
    lista y el catálogo lo encuentra igual. Antes el nuevo tapaba al viejo y
    cuatro convocatorias se quedaron sin plazo teniendo cacheado el documento
    que lo decía.
    """
    from grant_radar.crawler.extractor import (
        extract_convocatoria_pdf,
        get_convocatoria_documents,
    )

    if opp.id is None:
        return []

    reference = now or datetime.now(UTC)
    cacheados = await get_convocatoria_documents(opp.id, db_path)
    # La URL sale de `convocatorias_pdfs.source_url`, no de
    # `opp.deadline_source_url`: esta última suele ser None justo en el caso
    # que interesa, que es el de la convocatoria que todavía no tiene plazo.
    utiles = [
        (doc.text, doc.source_url or opp.deadline_source_url)
        for doc in cacheados
        if len(doc.text) >= MIN_TEXT_CHARS
    ]
    cached = cacheados[0] if cacheados else None
    agotado = cached is not None and (
        force_refresh or _cache_is_exhausted(opp, cached.downloaded_at, now=reference)
    )
    if utiles and not agotado:
        return utiles

    if agotado and cached is not None:
        log.info(
            "deadline.documento.reintento",
            opp_id=opp.id,
            origen=opp.deadline_origin,
            descartada=cached.source_url,
        )

    registry = opp.registry or {}
    # ORDEN DELIBERADO, y es el arreglo del 0 de 8 de la primera pasada.
    #
    # Antes se empezaba por `bases_url`. Las bases reguladoras NO fijan el plazo:
    # por diseño remiten a la convocatoria («el plazo se determinará en las
    # convocatorias»), así que los ocho PDF que se bajaron no tenían la fecha y
    # las guardas los rechazaron con razón. El plazo está en el documento de la
    # convocatoria, que el registro publica en `documentos[]`.
    #
    # Las bases quedan al final como red: si por lo que sea la convocatoria no
    # está, a veces la de un año anterior sí traía fecha.
    documentos = registry.get("documentos")
    source_urls = [
        str(doc["url"])
        for doc in (documentos if isinstance(documentos, list) else [])
        if isinstance(doc, dict) and doc.get("url")
    ]
    source_urls += [
        str(registry.get("bases_url") or ""),
        str(registry.get("sede_electronica") or ""),
    ]
    result = await extract_convocatoria_pdf(
        opp,
        db_path=db_path,
        convocatorias_dir=convocatorias_dir,
        client=client,
        source_urls=[u for u in source_urls if u],
        # Con la caché agotada se vuelve a bajar Y se salta la URL que ya se
        # probó, para que el reintento pruebe el siguiente candidato.
        skip_if_already_downloaded=not agotado,
        skip_urls=[cached.source_url] if agotado and cached and cached.source_url else [],
        request_pacer=host_pacer.wait_for_url if host_pacer is not None else None,
    )
    if result.error:
        log.info("deadline.documento.no_disponible", opp_id=opp.id, error=result.error)
        # Que el reintento no encuentre nada NO invalida lo que ya había: se
        # devuelven los cacheados igual. Antes se devolvía vacío y la
        # convocatoria perdía el documento bueno por un reintento fallido.
        return utiles

    stats.documentos_descargados += 1
    # El nuevo va DELANTE —es el candidato más prometedor— pero los de antes
    # siguen en la lista: un reintento solo puede sumar.
    # La URL pública, NUNCA `result.pdf_path`: esa es una ruta del contenedor
    # (`/data/convocatorias/<sha256>.pdf`) y acababa pintada como enlace
    # «documento de origen» en el correo, muerto.
    nuevos = (
        [(result.extracted_text, result.source_url)]
        if len(result.extracted_text) >= MIN_TEXT_CHARS
        else []
    )
    return nuevos + utiles


async def resolve_online(
    opp: Opportunity,
    *,
    today: date,
    client: httpx.AsyncClient,
    db_path: Path,
    convocatorias_dir: Path,
    cascade: CascadeEnricher | None = None,
    verdict: GateVerdict | None = None,
    allow_llm: bool = True,
    stats: DeadlineStats | None = None,
    llm_pacer: _Pacer | None = None,
    host_pacer: _Pacer | None = None,
    publication_search: WebSearch | None = None,
    allow_publication_search: bool = True,
    publication_pacer: _Pacer | None = None,
    publication_archive: DOCMArchive | None = None,
    force_refresh: bool = False,
    ignore_current: bool = False,
    documents: bool = True,
) -> ResolvedDeadline:
    """Escalera completa. Se corta en cuanto tiene algo de rango `texto`."""
    stats = stats or DeadlineStats()

    best = resolve_offline(
        opp, today=today, verdict=None, ignore_current=ignore_current
    )
    # Si hay algo que afinar con la fecha de publicación. Se decide ANTES del
    # corte por rango porque el corte depende de ello: un `registro_texto`
    # calculado desde el alta en BDNS ya tiene rango 4 y cortaría aquí, y es
    # justo el caso que esto arregla — el plazo lo escribió el convocante, pero
    # el ancla la hemos estimado nosotros.
    hace_falta = needs_publication_lookup(opp, best)
    archive = publication_archive if hace_falta else None
    # `None` en cuanto no toca buscar, sea por presupuesto o por configuración.
    search = (
        publication_search
        if publication_search is not None and allow_publication_search and hace_falta
        else None
    )
    if best.rank >= _GOOD_ENOUGH_RANK and search is None and archive is None:
        return better(best, verdict_deadline(verdict), today=today)

    # La publicación en el diario oficial se resuelve ANTES de bajar documentos:
    # no depende de ellos —el documento no puede contener su propia fecha de
    # publicación, se firma antes de publicarse— y en cambio mejora la base de
    # todo lo que viene después, incluido el respaldo del modelo.
    #
    # Y el ARCHIVO va antes que la búsqueda, que es el orden que cierra el
    # hallazgo 8: lo que consta en el sumario que guardamos nosotros es
    # determinista, gratis y no puede salir mal; la búsqueda es probabilística,
    # gasta cuota de Tavily y de la cascada, y necesita seis guardas para que su
    # respuesta sea admisible. Preguntar primero a la barata solo tiene sentido
    # en un orden.
    publicacion: PublishedOn | None = None
    if archive is not None:
        publicacion = await _lookup_archive(
            opp, archive=archive, today=today, stats=stats
        )
    if publicacion is None and search is not None:
        publicacion = await _lookup_publication(
            opp,
            search=search,
            today=today,
            stats=stats,
            pacer=publication_pacer,
        )
    if publicacion is not None:
        # Mismo texto de plazo, otra fecha desde la que contarlo. Solo entra si
        # la fecha se ha CALCULADO contando desde la base: si venía escrita, la
        # publicación no ha participado en el cálculo y citarla sería atribuirle
        # algo que no hizo. La prueba era `origen == "derivado"`, que dejó de
        # valer al pasar el plazo redactado del registro a `registro_texto` —
        # también se cuenta desde el ancla, y también lo afina la publicación.
        rederivado = resolve_offline(
            opp,
            today=today,
            verdict=None,
            ignore_current=True,
            base_override=_prefer_publication(
                base_date_for(opp, opp.raw_text or ""), publicacion
            ),
        )
        if rederivado.calculada and rederivado.is_known:
            best = better(best, _cite_publication(rederivado, publicacion), today=today)
        if best.rank >= _GOOD_ENOUGH_RANK:
            return better(best, verdict_deadline(verdict), today=today)

    if not documents:
        # La revisión de cada noche se queda aquí: registro y archivo del DOCM.
        return better(best, verdict_deadline(verdict), today=today)

    documentos = await _document_text(
        opp,
        db_path=db_path,
        convocatorias_dir=convocatorias_dir,
        client=client,
        stats=stats,
        host_pacer=host_pacer,
        force_refresh=force_refresh,
    )
    # Se prueban TODOS los documentos cacheados, no solo el último. Cuál de ellos
    # trae el plazo no se puede saber sin mirarlo, y mirarlos todos cuesta
    # décimas de segundo; quedarse con uno costó cuatro convocatorias.
    for text, source_url in documentos:
        base = _prefer_publication(base_date_for(opp, text), publicacion)
        best = better(
            best,
            rules.extract_deadline_from_text(
                text,
                today=today,
                base_date=base.fecha,
                base_is_estimated=base.estimada,
                base_label=base.etiqueta,
                base_display=base.para_mostrar,
                fuente_url=source_url,
            ),
            today=today,
        )
        if best.rank >= _GOOD_ENOUGH_RANK:
            return better(best, verdict_deadline(verdict), today=today)

    if documentos:
        # Al modelo se le manda el más largo: una sola llamada por convocatoria
        # (la cuota es el recurso escaso) y el texto más completo es el que más
        # probabilidades tiene de contener el párrafo del plazo.
        text, source_url = max(documentos, key=lambda d: len(d[0]))
        base = _prefer_publication(base_date_for(opp, text), publicacion)

        # El respaldo del modelo devuelve SIEMPRE origen `llm`, el rango más bajo
        # de la escala: si ya hay cualquier plazo conocido, `better` lo va a
        # descartar hiciera lo que hiciera. Preguntar sería quemar una petición
        # de la cascada para tirar la respuesta.
        if allow_llm and cascade is not None and not best.is_known:
            if llm_pacer is not None:
                await llm_pacer.wait()
            stats.llm_requests += 1
            from_llm = await llm.ask_deadline(
                cascade,
                titulo=opp.title,
                texto=text,
                # La base viaja AUNQUE SEA ESTIMADA. Mandar None con una base
                # estimada desactivaba la vía entera para los plazos relativos:
                # la guarda G2 de `deadline.llm` re-deriva la cita con `rules`, y
                # sin fecha base eso devuelve UNKNOWN incondicionalmente. Es
                # decir, todo plazo relativo que el modelo localizara BIEN se
                # tiraba — y el plazo relativo es la familia por la que existe
                # este módulo. Explica exactamente las 8 llamadas → 0 resultados
                # de la última pasada.
                #
                # No hace falta desactivar nada para protegerse: la penalización
                # por base estimada (0.6), el techo `MAX_LLM_CONFIDENCE` y el
                # rango `llm` ya dejan la fecha abajo del todo, etiquetada como
                # «sin confirmar» y con su cita al lado.
                #
                # Distinto es que NO HAYA ancla: ahí `base.fecha` ya es None y
                # viaja como tal a propósito. G2 tirará los plazos relativos,
                # que es lo correcto —no hay desde cuándo contarlos—, y seguirá
                # aceptando las fechas explícitas que el modelo localice, que no
                # necesitan ancla ninguna.
                fecha_base=base.fecha,
                base_estimada=base.estimada,
                base_label=base.etiqueta,
                base_display=base.para_mostrar,
                today=today,
            )
            if from_llm.is_known:
                from_llm = ResolvedDeadline(
                    fecha=from_llm.fecha,
                    origen=from_llm.origen,
                    confianza=from_llm.confianza,
                    evidencia=from_llm.evidencia,
                    fuente_url=source_url,
                    calculada=from_llm.calculada,
                    base_estimada=from_llm.base_estimada,
                )
            best = better(best, from_llm, today=today)

    return better(best, verdict_deadline(verdict), today=today)


def _solo_cambia_el_suelo(
    current: ResolvedDeadline, resolved: ResolvedDeadline
) -> bool:
    """¿La resolución trae la MISMA fecha y solo corrige si es un suelo?

    `better` no puede resolver esto y no se toca para que lo haga: compara
    procedencia, confianza y vigencia, y en un empate de las tres conserva lo
    que ya había, que es la estabilidad que se le pide. Aquí no hay dos
    candidatos que comparar — hay un dato guardado al que le falta un atributo
    que el candidato sí trae sobre la misma fecha.

    Se lee al revés de como parece: no es que gane el suelo, es que gana la
    resolución RECIENTE cuando lo único que las separa es esta marca. Y el caso
    que lo justifica va en esa dirección: el backfill de la migración 0012 marca
    leyendo la evidencia, así que una fila cuya evidencia no lleve el marcador
    —escrita antes de que existiera, o recortada— entra sin marca dando por
    cerrada una convocatoria viva, y la primera re-resolución trae idénticos
    fecha, origen y confianza. Sin esto no habría nada que la corrigiera.
    """
    return (
        resolved.is_known
        and current.is_known
        and resolved.fecha == current.fecha
        and resolved.origen == current.origen
        and resolved.confianza == current.confianza
        and resolved.base_estimada != current.base_estimada
    )


def apply(
    opp: Opportunity,
    resolved: ResolvedDeadline,
    *,
    today: date | None = None,
    replace_deduced: bool = False,
) -> bool:
    """Escribe el plazo en la opportunity si gana. Devuelve si cambió algo.

    Es la última comparación de la cadena, así que también le llega `today`: sin
    él, un plazo vencido que ya estuviera guardado se quedaría por delante del
    recién resuelto a igual rango y confianza.

    `replace_deduced` es la otra mitad de `ignore_current`, y va aquí porque sin
    ella la circularidad que aquélla quita dentro de la resolución vuelve a
    entrar al persistir: `better` compara contra lo GUARDADO, así que una fecha
    falsa de rango alto se defiende sola de la re-derivada que la corrige y no
    se escribe nada. Pasó con las opps 56 y 57, las dos con un periodo de
    justificación colado como `texto` (rango 3) tapando la cláusula buena
    (`derivado`, rango 2): el catálogo ya las rechazaba y la base seguía con el
    15/12.

    Con ella, lo re-derivado SUSTITUYE a lo guardado sin pasar por `better` —
    pero solo si lo guardado lo dedujo el sistema. `humano` y `registro` no los
    toca ningún automatismo: es la misma línea que traza el `IN` de
    `repos.clear_deadline` en el camino de retirada, aplicada al de sustitución.
    """
    current = current_deadline(opp)
    if replace_deduced and current.is_deduced and resolved.is_known:
        winner = resolved
    else:
        winner = better(current, resolved, today=today)
        if _solo_cambia_el_suelo(current, resolved):
            winner = resolved
    if winner is current or not winner.is_known:
        return False
    if (
        winner.fecha == opp.deadline
        and winner.origen == opp.deadline_origin
        and winner.confianza == opp.deadline_confidence
        # Entra en la comparación porque decide la VIGENCIA: una re-resolución
        # que encuentra la publicación real deja la misma fecha con el mismo
        # origen y la misma confianza y sin embargo cambia lo único que importa
        # aquí —que ya no es un suelo—, y sin esto se descartaría como «nada que
        # escribir» y la convocatoria seguiría arrastrando la marca.
        and winner.base_estimada == opp.deadline_base_estimada
    ):
        return False

    opp.deadline = winner.fecha
    opp.deadline_origin = winner.origen
    opp.deadline_confidence = winner.confianza
    opp.deadline_evidence = winner.evidencia or None
    opp.deadline_source_url = winner.fuente_url
    opp.deadline_base_estimada = winner.base_estimada
    return True


async def resolve_deadlines(
    opportunities: Sequence[Opportunity],
    *,
    settings: Settings,
    verdicts: Mapping[str, GateVerdict] | None = None,
    today: date | None = None,
    client: httpx.AsyncClient | None = None,
    cascade: CascadeEnricher | None = None,
    max_llm_items: int = MAX_LLM_ITEMS_PER_RUN,
    publication_search: WebSearch | None = None,
    max_publication_lookups: int = MAX_PUBLICATION_LOOKUPS_PER_RUN,
    publication_archive: DOCMArchive | None = None,
    sink: dict[str, ResolvedDeadline] | None = None,
    stats: DeadlineStats | None = None,
    force_refresh: bool = False,
    ignore_current: bool = False,
    documents: bool = True,
) -> tuple[dict[str, ResolvedDeadline], DeadlineStats]:
    """Resuelve el plazo de un lote. Claveado por fingerprint.

    Secuencial y con espaciado entre llamadas al modelo: son diez o quince
    items, no hay nada que ganar paralelizando y sí una pata que quemar.

    NUNCA descarta una opportunity. Las que se quedan sin fecha salen con
    `UNKNOWN` y siguen su camino al correo, a su bloque «sin confirmar» — que
    es el criterio del proyecto: la falta de un dato no es una exclusión.

    `publication_search` se construye solo desde `settings` si no se pasa, y sale
    `None` mientras `GRANT_PUBLICATION_SEARCH_ENABLED` esté apagado — que es el
    valor por defecto. Con `None`, esta función se comporta exactamente igual que
    antes de que existiera la búsqueda de publicaciones.

    `publication_archive` NO tiene flag y se construye siempre. No sale a
    internet ni gasta cuota: es una consulta a nuestra propia base, y apagarla
    solo serviría para volver a contar plazos desde el alta en el registro
    teniendo el sumario archivado. Si el archivo está vacío —porque nadie ha
    corrido `docm-backfill`— no encuentra nada y todo sigue como antes.

    `sink` y `stats` se pueden pasar desde fuera para que lo ya resuelto SOBREVIVA
    a una cancelación. La fase corre bajo un `asyncio.timeout` de 120 segundos, y
    devolver el diccionario solo al final significaba que al saltar el timeout se
    perdía el plazo de TODO el lote, incluidas las convocatorias que ya estaban
    resueltas. Llenándolos según se resuelve, el que llama se queda con lo que
    hubiera hasta el corte.
    """
    reference = today or date.today()
    verdicts = verdicts or {}
    stats = stats if stats is not None else DeadlineStats()
    resolved = sink if sink is not None else {}
    if not opportunities:
        return resolved, stats

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    llm_budget = max_llm_items
    llm_pacer = _Pacer(LLM_MIN_INTERVAL_SECONDS)
    host_pacer = _Pacer(HOST_MIN_INTERVAL_SECONDS)
    search = publication_search or publication.build_publication_search(settings)
    publication_budget = max_publication_lookups
    publication_pacer = _Pacer(PUBLICATION_MIN_INTERVAL_SECONDS)
    archive = publication_archive or build_publication_archive(settings)

    try:
        for opp in opportunities:
            allow_llm = llm_budget > 0
            before = stats.llm_requests
            before_lookups = stats.publicaciones_buscadas

            try:
                outcome = await resolve_online(
                    opp,
                    today=reference,
                    client=http,
                    db_path=settings.db_path,
                    convocatorias_dir=settings.convocatorias_dir,
                    cascade=cascade,
                    verdict=verdicts.get(opp.fingerprint),
                    allow_llm=allow_llm,
                    stats=stats,
                    llm_pacer=llm_pacer,
                    host_pacer=host_pacer,
                    publication_search=search,
                    allow_publication_search=publication_budget > 0,
                    publication_pacer=publication_pacer,
                    publication_archive=archive,
                    force_refresh=force_refresh,
                    ignore_current=ignore_current,
                    documents=documents,
                )
            except Exception as exc:
                # Un fallo resolviendo el plazo de UNA convocatoria no puede
                # dejar sin fecha a las demás ni tumbar el aviso.
                log.warning(
                    "deadline.resolve.error",
                    fingerprint=opp.fingerprint,
                    error=str(exc),
                )
                outcome = current_deadline(opp)

            llm_budget -= stats.llm_requests - before
            publication_budget -= stats.publicaciones_buscadas - before_lookups
            resolved[opp.fingerprint] = outcome
            stats.count(outcome)
    finally:
        if owns_client:
            await http.aclose()

    log.info("deadline.resolve.done", **stats.as_dict())
    return resolved, stats


__all__ = [
    "CACHE_MAX_AGE_DAYS",
    "HOST_MIN_INTERVAL_SECONDS",
    "LLM_MIN_INTERVAL_SECONDS",
    "MAX_LLM_ITEMS_PER_RUN",
    "MAX_PUBLICATION_LOOKUPS_PER_RUN",
    "MIN_CONFIDENCE_FOR_GATE",
    "MIN_TEXT_CHARS",
    "PHASE_TIMEOUT_SECONDS",
    "PUBLICATION_MIN_INTERVAL_SECONDS",
    "BaseDate",
    "DeadlineStats",
    "apply",
    "base_date_for",
    "build_publication_archive",
    "current_deadline",
    "needs_publication_lookup",
    "registry_deadline",
    "registry_text_deadline",
    "resolve_deadlines",
    "resolve_offline",
    "resolve_online",
    "verdict_deadline",
]
