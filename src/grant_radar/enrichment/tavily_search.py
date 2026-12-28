"""Búsqueda COMO HERRAMIENTA: el modelo propone la consulta, nosotros la
ejecutamos y él decide si reformula o contesta.

Esto es lo que `crawler/tavily.py` no hace y por lo que no servía para localizar
la publicación de una convocatoria en el diario oficial: allí las consultas están
escritas en `sources.yaml`, se lanzan tal cual y se parsea lo que vuelva. Está
medido que eso no resuelve el caso — sobre la BDNS 900123, la consulta obvia
(«BDNS 900123 Fundación Asistencial DOCM») devuelve notas de prensa, una
noticia del INAP y perfiles de LinkedIn, mientras que la reformulación con el
tema y el mes («DOCM julio 2026 … bienes de inversión daño cerebral adquirido»)
saca el PDF del DOCM del 28/07/2026 en el primer resultado, con 0,91 de score.
El valor no está en buscar: está en reformular.

Por qué este montaje y no el grounding de Google Search de Gemini, que era el
candidato natural: **no está en la capa gratuita**. Medido el 13/08/2026 con la
clave del proyecto, la misma llamada al mismo modelo devuelve 200 sin `tools` y
429 con `tools: [{google_search: {}}]`, en `gemini-flash-lite-latest` y en
`gemini-flash-latest`. Aquí las dos patas sí son gratis y ya están configuradas:
la cascada del gate pone el razonamiento y Tavily el buscador.

Y sale mejor de lo que habría salido con grounding en un punto que importa: las
citas no las declara el modelo, las tenemos nosotros. La URL que devuelva tiene
que estar entre las que le hemos enseñado, y eso lo comprueba código, no
confianza.
"""

from __future__ import annotations

from typing import Any, Final

import httpx
import structlog

from grant_radar.enrichment.base import (
    CascadeExhaustedError,
    Citation,
    ProviderError,
    SearchAnswer,
    date_in_url,
    domain_of,
)
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.gate.prompt import extract_json_object

log = structlog.get_logger(__name__)

TAVILY_ENDPOINT = "https://api.tavily.com/search"

# Rondas de búsqueda por convocatoria. Con 3 caben la consulta obvia, una
# reformulación y un último intento; más rondas gastan cuota sin que el modelo
# aporte nada nuevo, porque a la tercera ya ha visto los resultados buenos si
# existen.
MAX_ROUNDS: Final[int] = 3
MAX_RESULTS_PER_QUERY: Final[int] = 5
SNIPPET_CHARS: Final[int] = 320
ROUND_MAX_TOKENS: Final[int] = 700

# Instrucciones del protocolo de herramienta. Se añaden al prompt de quien llama:
# el backend sabe CÓMO se busca, y quien llama sabe QUÉ quiere. Así el módulo de
# publicaciones no tiene que conocer este montaje.
TOOL_PROTOCOL: Final[str] = """

CÓMO BUSCAR
No tienes acceso directo a internet: buscas a través de mí. Para lanzar una \
búsqueda responde SOLO con este objeto y nada más:
{{"accion": "buscar", "query": "<lo que quieres buscar>"}}

Te devolveré los resultados (título, URL y extracto) y podrás buscar otra vez o \
contestar ya. Te quedan {max_rounds} búsquedas; después habrá que contestar con \
lo que haya.

CÓMO ESCRIBIR LA CONSULTA
El buscador es SEMÁNTICO, no de operadores: `site:`, `filetype:` y las comillas \
no acotan nada, solo empeoran los resultados. Escribe en lenguaje natural.

Tres cosas están MEDIDAS sobre este buscador y no son opinables:

1. ESCRIBE CON TILDES, en español correcto. La misma consulta sin tildes \
   («Fundacion», «adquisicion») deja de encontrar el boletín y devuelve notas de \
   prensa. Es la diferencia entre acertar y no acertar.
2. Incluye las siglas del boletín (DOCM, BOE…) Y el mes y el año en letra \
   («julio de 2026»). Sin las siglas salen portales de ayudas; con las siglas a \
   secas y sin contexto salen cosas que no tienen nada que ver.
3. Incluye el vocabulario DISTINTIVO del objeto de la convocatoria, el que solo \
   aparecería en ese documento («daño cerebral adquirido», «bienes de \
   inversión»). El número de expediente o de registro casi nunca aparece en el \
   boletín: no lo uses como término principal.

Reformular ES el trabajo. Si los resultados son notas de prensa, noticias o \
portales de ayudas, cambia el ÁNGULO, no solo las palabras: pasa del nombre del \
organismo al objeto de la convocatoria, cambia de mes, usa el vocabulario del \
articulado. Repetir la misma consulta es tirar una búsqueda.

CÓMO LEER LOS RESULTADOS
Los boletines publican por fecha y la llevan en la propia dirección del \
documento; cuando un resultado traiga «fecha en la URL», esa ES la fecha en que \
se publicó ESE documento, y no hace falta que la busques en ningún otro sitio. \
Tu trabajo con ella es decidir si ese documento es esta convocatoria o es otra \
cosa. No te fíes del título: los PDF de los boletines se titulan «III.- OTRAS \
DISPOSICIONES Y ACTOS» y parecidos, y el que importa puede no venir el primero.

Cuando contestes, la `url` tiene que ser UNA DE LAS QUE TE HE DEVUELTO, copiada \
tal cual. No inventes URLs ni las reconstruyas de memoria: se comprueban."""


class TavilyAgenticSearch:
    """Bucle modelo ↔ buscador que devuelve la respuesta con sus citas."""

    name = "tavily_agentic"

    def __init__(
        self,
        *,
        api_key: str,
        cascade: CascadeEnricher,
        max_rounds: int = MAX_ROUNDS,
        max_results: int = MAX_RESULTS_PER_QUERY,
        search_depth: str = "basic",
        client: httpx.AsyncClient | None = None,
        timeout: float = 40.0,
    ) -> None:
        if not api_key:
            raise ValueError("TavilyAgenticSearch requiere api_key de Tavily")
        self.api_key = api_key
        self.cascade = cascade
        self.max_rounds = max_rounds
        self.max_results = max_results
        # `basic` (1 crédito) frente a `advanced` (2): sobre el caso de control
        # devuelven exactamente los mismos cinco resultados en el mismo orden, y
        # la cuota gratuita de Tavily se mide en créditos al mes.
        self.search_depth = search_depth
        self._client = client
        self.timeout = timeout
        self.model = f"tavily+{cascade.providers[0].name}"

    async def _tavily(
        self, client: httpx.AsyncClient, query: str
    ) -> list[dict[str, Any]]:
        try:
            response = await client.post(
                TAVILY_ENDPOINT,
                json={
                    "api_key": self.api_key,
                    "query": query,
                    "max_results": self.max_results,
                    "search_depth": self.search_depth,
                    "include_answer": False,
                    "include_raw_content": False,
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            results = response.json().get("results") or []
        except (httpx.HTTPError, ValueError) as exc:
            # Que falle una búsqueda no tumba la ronda: el modelo puede probar
            # otra consulta, y si no encuentra nada el resultado es «no la sé».
            log.warning("tavily_search.error", query=query[:120], error=str(exc))
            return []
        return [r for r in results if isinstance(r, dict) and r.get("url")]

    @staticmethod
    def _render(query: str, results: list[dict[str, Any]]) -> str:
        """Los resultados como los ve el modelo, con la fecha de la URL aparte.

        Lo de la fecha no es un adorno: los PDF de los boletines llegan con
        títulos como «III.- OTRAS DISPOSICIONES Y ACTOS», y medido sobre el caso
        de control el modelo veía el resultado bueno del DOCM y contestaba «no
        he podido localizar la URL exacta» — 0 de 5. La fecha está en la ruta
        del enlace; sacarla nosotros y ponérsela delante es leer el enlace, no
        interpretarlo, y le deja el trabajo que sí es suyo: decidir cuál de los
        resultados es esta convocatoria.
        """
        if not results:
            return f"RESULTADOS DE «{query}»: ninguno."
        lines = [f"RESULTADOS DE «{query}»:"]
        for i, r in enumerate(results, start=1):
            titulo = str(r.get("title") or "").strip()[:160]
            url = str(r.get("url") or "").strip()
            extracto = " ".join(str(r.get("content") or "").split())[:SNIPPET_CHARS]
            bloque = [f"{i}. {titulo}", f"   {url}"]
            fecha = date_in_url(url)
            if fecha is not None:
                bloque.append(f"   fecha en la URL: {fecha.strftime('%d/%m/%Y')}")
            bloque.append(f"   {extracto}")
            lines.append("\n".join(bloque))
        return "\n".join(lines)

    async def search(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int = ROUND_MAX_TOKENS,
        seed_query: str | None = None,
    ) -> SearchAnswer:
        """Hasta `max_rounds` búsquedas. Devuelve lo último que conteste.

        La primera puede venir dada (`seed_query`) porque quien llama sabe de su
        dominio lo que el modelo tiene que adivinar. Está medido que importa: la
        consulta que el modelo escribe por su cuenta encuentra el boletín 1 vez
        de 6, y la construida con el título, el organismo y el mes lo pone en el
        primer resultado de forma reproducible. Reformular sigue siendo trabajo
        suyo — a partir de la segunda.

        Levanta `ProviderError` solo si el modelo no llega a contestar nada
        utilizable; el resto de fallos —una búsqueda caída, cero resultados—
        salen como una respuesta que las guardas de quien llama rechazarán.
        """
        # Las que le quedan A ÉL: la última ronda es solo para contestar, y la
        # semilla ya se ha gastado. Decirle un número que no es le hace contar
        # con una búsqueda que no va a tener.
        disponibles = max(0, self.max_rounds - 1 - (1 if seed_query else 0))
        instrucciones = system + TOOL_PROTOCOL.format(max_rounds=disponibles)
        consultas: list[str] = []
        citas: dict[str, Citation] = {}
        transcript: list[str] = []

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout)
        try:
            if seed_query:
                consultas.append(seed_query)
                results = await self._tavily(client, seed_query)
                _acumular(citas, results)
                transcript.append(self._render(seed_query, results))

            for ronda in range(len(consultas), self.max_rounds):
                ultima = ronda == self.max_rounds - 1
                bloques = [user, *transcript]
                if ultima:
                    bloques.append(
                        "Ya no te quedan búsquedas: contesta ahora con lo que "
                        "tengas, y si no lo has encontrado dilo."
                    )
                try:
                    raw, _ = await self.cascade.complete(
                        system=instrucciones,
                        user="\n\n".join(bloques),
                        max_tokens=max_tokens,
                    )
                except CascadeExhaustedError as exc:
                    raise ProviderError(f"cascada agotada: {exc}") from exc

                query = _requested_query(raw)
                if query is None or ultima:
                    return SearchAnswer(
                        text=raw,
                        citations=tuple(citas.values()),
                        queries=tuple(consultas),
                    )

                if query in consultas:
                    # Repetir consulta es la forma barata de agotar la cuota sin
                    # aprender nada. Se le dice y se le deja reformular.
                    transcript.append(
                        f"Esa consulta («{query}») ya la has hecho. Prueba otra "
                        "distinta o contesta con lo que tienes."
                    )
                    continue

                consultas.append(query)
                results = await self._tavily(client, query)
                _acumular(citas, results)
                transcript.append(self._render(query, results))
        finally:
            if owns_client:
                await client.aclose()

        raise ProviderError("el modelo no llegó a contestar")  # pragma: no cover


def _acumular(citas: dict[str, Citation], results: list[dict[str, Any]]) -> None:
    """Guarda una cita por dominio: lo que el buscador devolvió DE VERDAD.

    Es lo que convierte el anclaje de la respuesta en una comprobación y no en
    un acto de fe — el modelo no puede citar un dominio que no haya visto.
    """
    for r in results:
        url = str(r["url"])
        dominio = domain_of(url)
        citas.setdefault(dominio, Citation(domain=dominio, uri=url))


def _requested_query(raw: str) -> str | None:
    """La consulta que pide el modelo, o None si lo que manda es la respuesta."""
    try:
        payload = extract_json_object(raw)
    except ValueError:
        return None
    if isinstance(payload, list):
        payload = next((p for p in payload if isinstance(p, dict)), None)
    if not isinstance(payload, dict):
        return None
    if str(payload.get("accion") or "").strip().lower() != "buscar":
        return None
    query = str(payload.get("query") or "").strip()
    return query or None


__all__ = [
    "MAX_ROUNDS",
    "TAVILY_ENDPOINT",
    "TOOL_PROTOCOL",
    "TavilyAgenticSearch",
]
