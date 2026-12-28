"""Pre-filtro barato: lo que se puede descartar sin gastar una sola llamada LLM.

Objetivo: que al gate lleguen ≤100 items/día. Cada regla es determinista y
verificable en un test, y cada descarte queda contado en el log del run — un
pre-filtro que recorta en silencio es indistinguible de uno que no filtra.

Orden (de más barato a más caro):

1. Blocklist de dominios — redes sociales y agregadores nunca son convocatorias.
2. Frescura — un año en el título o la URL anterior a `año_actual - 1` es archivo.
3. CCAA ajenas — dominios oficiales de otras comunidades: no aplican al perfil.
4. Keywords del perfil ONG — se reutiliza `ong_filter.filter_opportunity`.

Los items de BDNS **saltan las reglas 1-3**: vienen de un registro oficial ya
filtrado por región en el servidor, y su URL es siempre infosubvenciones.es.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlparse

import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.ong_filter import FilterDecision, filter_opportunity
from grant_radar.observability.trace import trace, trace_key

log = structlog.get_logger(__name__)

# 1. Dominios que nunca publican una convocatoria solicitable.
#
# Dos familias distintas y por motivos distintos:
#
# - Redes sociales y repositorios: lo que enlazan no es la convocatoria.
# - Agregadores y prensa especializada: **hablan** de convocatorias ajenas.
#   Son peores que el ruido evidente porque el gate los puntúa altísimo —
#   iberley.es entró con encaje 1.0 y `infoayudas.com` con 0.6 siendo un
#   buscador—, y porque duplican la convocatoria real: `corresponsables.com`
#   se notificó a la vez que la web oficial de la misma fundación. Al no
#   apuntar a las bases, no hay dónde solicitar.
BLOCKED_DOMAINS: frozenset[str] = frozenset({
    "youtube.com", "youtu.be", "m.youtube.com",
    "facebook.com", "m.facebook.com", "fb.com",
    "instagram.com", "x.com", "twitter.com", "t.co",
    "linkedin.com", "tiktok.com", "pinterest.com", "pinterest.es",
    "scribd.com", "slideshare.net", "issuu.com",
    "wikipedia.org", "amazon.es", "amazon.com",
    # Agregadores y prensa (medidos en la pasada del 2026-08-10).
    # NO se lista fempclm.es aunque también apareció: la Federación de
    # Municipios y Provincias de CLM sí convoca en nombre propio, y bloquearla
    # por parecerse a un agregador costaría convocatorias reales.
    "iberley.es", "infoayudas.com", "corresponsables.com",
    "ayudaspublicas.minsait.com",
})

# 3. Dominios oficiales de otras CCAA (la convocatoria será de su territorio).
#    No se listan los de CLM ni los estatales: esos sí aplican.
OTHER_REGION_DOMAINS: frozenset[str] = frozenset({
    "gva.es", "juntadeandalucia.es", "xunta.gal", "xunta.es", "euskadi.eus",
    "madrid.org", "comunidad.madrid", "carm.es", "larioja.org", "aragon.es",
    "jcyl.es", "juntaex.es", "caib.es", "gobiernodecanarias.org",
    "cantabria.es", "asturias.es", "navarra.es", "gencat.cat",
    "murcia.es", "melilla.es", "ceuta.es",
})

# Dominios que siempre pasan las reglas 1-3 (registro oficial o boletín propio).
ALWAYS_ALLOWED_DOMAINS: frozenset[str] = frozenset({
    "infosubvenciones.es", "pap.hacienda.gob.es", "boe.es",
    "jccm.es", "docm.jccm.es", "castillalamancha.es",
})

_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")

# Fuentes que provienen de un registro estructurado y saltan las reglas 1-3.
REGISTRY_SOURCES: frozenset[str] = frozenset({"bdns"})

# Motivo de cada regla, en etiqueta corta y estable.
#
# Son constantes y no texto suelto porque hay dos lectores: el descarte del día
# —que las guarda en `stats.reasons`— y `rejection_reason`, que reconstruye la
# decisión sobre una fila ya persistida. Que los dos digan la misma palabra es
# lo que permite agregar por motivo sin que el recuento se parta en variantes.
#
# La razón LARGA de la regla 4 (la que redacta `ong_filter.filter_opportunity`,
# «No matchea ningún tema del perfil ONG…») sigue viajando donde iba: a
# `stats.reasons` y a `profile_match_reason`. Esa es texto para leer una fila;
# esta es la etiqueta para contar muchas.
MOTIVO_DOMINIO = "dominio bloqueado"
MOTIVO_VIEJO = "material de años anteriores"
MOTIVO_OTRA_CCAA = "dominio oficial de otra CCAA"
MOTIVO_SIN_TEMAS = "sin palabras clave del perfil"


@dataclass
class PrefilterStats:
    """Conteo por regla. Se emite al log para que ningún recorte sea mudo."""

    total: int = 0
    kept: int = 0
    dropped_domain: int = 0
    dropped_stale: int = 0
    dropped_other_region: int = 0
    dropped_keywords: int = 0
    reasons: dict[str, str] = field(default_factory=dict)

    def contar(self, campo: str) -> None:
        """Suma uno al contador de una regla, nombrada por `url_rejection`."""
        setattr(self, campo, getattr(self, campo) + 1)

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "kept": self.kept,
            "dropped_domain": self.dropped_domain,
            "dropped_stale": self.dropped_stale,
            "dropped_other_region": self.dropped_other_region,
            "dropped_keywords": self.dropped_keywords,
        }


def _host(url: str) -> str:
    try:
        netloc = urlparse(url if "://" in url else f"https://{url}").netloc.lower()
    except ValueError:
        return ""
    return netloc.split("@")[-1].split(":")[0].removeprefix("www.")


def _domain_in(host: str, domains: frozenset[str]) -> bool:
    """True si el host es uno de los dominios o un subdominio suyo."""
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in domains)


def is_blocked_domain(url: str) -> bool:
    return _domain_in(_host(url), BLOCKED_DOMAINS)


def is_other_region_domain(url: str) -> bool:
    host = _host(url)
    if _domain_in(host, ALWAYS_ALLOWED_DOMAINS):
        return False
    return _domain_in(host, OTHER_REGION_DOMAINS)


def is_stale(title: str, url: str, *, today: date | None = None) -> bool:
    """Descarta lo claramente archivado.

    Regla: si en título o URL hay años y **todos** son anteriores a
    `año_actual - 1`, es material viejo. Si no hay año, no se descarta (la
    ausencia de fecha no es evidencia de antigüedad).

    `today` admite `date` y `datetime` —solo se le mira el año— para que el
    lector de filas persistidas, que trabaja en fechas, no tenga que fabricar
    una hora que no significa nada.
    """
    now = today or datetime.now(UTC)
    cutoff = now.year - 1
    years = [int(y) for y in _YEAR_RE.findall(f"{title} {url}")]
    # Los años de una URL pueden ser ids; solo consideramos rango plausible.
    years = [y for y in years if 1990 <= y <= now.year + 2]
    if not years:
        return False
    return max(years) < cutoff


def url_rejection(
    opp: Opportunity, *, today: date | None = None
) -> tuple[str, str] | None:
    """Primera de las reglas 1-3 que tira esta opportunity: `(campo, motivo)`.

    `campo` nombra a la vez el contador de `PrefilterStats` y la etiqueta de la
    traza, que ya eran la misma palabra antes de existir esta función.

    El orden de las tres reglas vive AQUÍ y solo aquí. Lo recorren dos sitios
    —`prefilter`, que descarta en caliente, y `rejection_reason`, que relee una
    fila guardada— y en el momento en que cada uno llevara su propia copia,
    bastaría añadir un dominio a una lista para que el descarte y su explicación
    dejaran de contar lo mismo sin que nada fallara.
    """
    if opp.source in REGISTRY_SOURCES:
        return None
    if is_blocked_domain(opp.url):
        return ("dropped_domain", MOTIVO_DOMINIO)
    if is_stale(opp.title, opp.url, today=today):
        return ("dropped_stale", MOTIVO_VIEJO)
    if is_other_region_domain(opp.url):
        return ("dropped_other_region", MOTIVO_OTRA_CCAA)
    return None


def profile_rejects(opp: Opportunity, decision: FilterDecision) -> bool:
    """Regla 4: ¿la descarta el perfil ONG? La leen los dos, como las 1-3.

    Recibe la `FilterDecision` ya calculada en lugar de calcularla, porque los
    dos que preguntan la necesitan a distinto grano: el pre-filtro en caliente
    se queda además con `decision.reason` —la razón larga, la que se lee en una
    fila— para `stats.reasons` y para persistirla en `profile_match_reason`,
    mientras que `rejection_reason` solo necesita saber si tira o no.

    Lo que no puede vivir en dos sitios es el «las fuentes de registro la
    saltan». En BDNS las keywords son SEÑAL, no veto: la región y el tipo de
    beneficiario ya vienen verificados por el API y el volumen es de ~20/día,
    así que un match de temas frágil no debe tirar una convocatoria real de la
    Junta antes de que el gate la vea. Olvidar esa línea en el lado de
    `rejection_reason` haría que un BDNS con perfil 0 —que el pre-filtro deja
    pasar— se leyera como descartado, y silenciaría justo la retención que el
    aviso existe para enseñar.
    """
    return not decision.matches and opp.source not in REGISTRY_SOURCES


def rejection_reason(
    opp: Opportunity, profile: dict[str, Any], *, today: date | None = None
) -> str | None:
    """Por qué el pre-filtro tiraría hoy esta fila; `None` si la dejaría pasar.

    Existe para responder una pregunta que se hace DESPUÉS, sobre material ya
    persistido: una convocatoria abierta y sin veredicto del gate, ¿está
    esperando a que alguien la mire, o la descartó el pre-filtro a propósito y
    no espera nada? Las dos se ven igual en la base —`triaging_status =
    'pending'` y ninguna fila en `gate_verdicts`— porque el orquestador guarda
    TODO lo descubierto, pase o no el pre-filtro, y confundirlas es lo que
    convertía el aviso de `notifier.open_set` en una alarma de noventa y tres
    que no se lee.

    Las CUATRO reglas se vuelven a evaluar con el criterio de HOY, y las cuatro
    por el mismo motivo: son funciones puras de `url`, `title`, `source`,
    `raw_text` y `amount_eur` —los cinco persistidos— más el perfil vigente, así
    que no se deduce nada, se llama al mismo predicado con la misma entrada. Las
    1-3 pasan por `url_rejection`; la 4 recalcula `filter_opportunity` y la lee
    con `profile_rejects`, el mismo predicado que aplica el pre-filtro.

    Evaluar con el criterio de hoy es la propiedad que se quiere, no un efecto
    colateral: si mañana se bloquea un dominio nuevo, sus filas dejan de esperar
    nada en ese mismo momento, y si se desbloquea vuelven a esperar. El perfil
    ONG se comporta igual —se ensancha— y por eso tampoco puede leerse
    congelado.

    La 4 se leía antes de `matches_ong_profile`, el `decision.matches` que
    guardó el pre-filtro el día del alta, y eso no respondía la pregunta del
    encabezado: decía por qué se tiró AQUEL día, no por qué se tiraría hoy. El
    argumento para dejarla congelada era que recalcularla pediría el `raw_text`
    de entonces y que `upsert` lo pisa en cada redetección — pero es justo al
    revés: `upsert` refresca `raw_text` y NO toca `matches_ong_profile`, así que
    la decisión guardada no corresponde ni al perfil de hoy ni al texto de hoy.
    Recalcularla sobre el texto que hay guardado la ata a las dos cosas que sí
    son de hoy: el perfil vigente y el último texto que se vio de esa fila.

    Medido sobre la copia de producción del 19/08/2026, sobre las 100 filas con
    perfil 0 y sin veredicto: 51 pasarían el perfil de hoy —el perfil se ha
    ensanchado desde que se guardaron esas decisiones— y NINGUNA de las 51 llega
    a ninguna parte, porque las tiran antes las reglas 1-3: 26 por dominio de
    otra CCAA, 20 por dominio bloqueado y 5 por material viejo. Hoy, por tanto,
    esto no cambia una sola cifra; lo que quita es el día en que una de
    Castilla-La Mancha se congele bajo un perfil viejo y el crawler la salte
    como `ya_conocido` sin volver nunca. El 0 está fijado en
    `tests/unit/test_gate_prefilter.py` para que se entere alguien si sube.

    Contrastado sobre esa misma copia: explica las 93 retenidas sin veredicto
    (41 por temas, 25 por otra CCAA, 21 por dominio bloqueado, 6 por material
    viejo) y no marca NI UNA de las 209 filas que tienen veredicto —esas pasaron
    el pre-filtro por definición, así que cada una que marcara sería una
    retención real silenciada—. Sin discrepancia en ninguno de los dos sentidos.
    """
    rechazo = url_rejection(opp, today=today)
    if rechazo is not None:
        return rechazo[1]
    if profile_rejects(opp, filter_opportunity(opp, profile)):
        return MOTIVO_SIN_TEMAS
    return None


def prefilter(
    opportunities: list[Opportunity],
    profile: dict[str, Any],
    *,
    today: datetime | None = None,
) -> tuple[list[Opportunity], PrefilterStats]:
    """Aplica las cuatro reglas. Devuelve (supervivientes, estadísticas).

    Efecto lateral deliberado: rellena `matches_ong_profile` y
    `profile_match_reason` de cada opportunity, que siguen persistiéndose como
    señal aunque ya no sean quienes deciden la notificación.
    """
    stats = PrefilterStats(total=len(opportunities))
    survivors: list[Opportunity] = []
    tracer = trace()

    for opp in opportunities:
        key = trace_key(opp.url)
        tracer.record(
            key, "prefilter", titulo=opp.title, fuente=opp.source, url=opp.url
        )

        rechazo = url_rejection(opp, today=today)
        if rechazo is not None:
            campo, motivo = rechazo
            stats.contar(campo)
            stats.reasons[opp.fingerprint] = motivo
            tracer.record(key, "prefilter", resultado=campo)
            continue

        decision = filter_opportunity(opp, profile)
        opp.matches_ong_profile = decision.matches
        opp.profile_match_reason = decision.reason
        # La regla 4 vive en `profile_rejects` —incluido el salto de las fuentes
        # de registro— porque `rejection_reason` la lee después sobre la fila ya
        # guardada y las dos lecturas tienen que decir lo mismo.
        if profile_rejects(opp, decision):
            stats.dropped_keywords += 1
            stats.reasons[opp.fingerprint] = decision.reason
            tracer.record(
                key, "prefilter", resultado="dropped_keywords", motivo=decision.reason
            )
            continue

        survivors.append(opp)
        tracer.record(
            key,
            "prefilter",
            resultado="kept",
            matches_ong_profile=decision.matches,
            motivo=decision.reason,
        )

    stats.kept = len(survivors)
    log.info("gate.prefilter.done", **stats.as_dict())
    return survivors, stats
