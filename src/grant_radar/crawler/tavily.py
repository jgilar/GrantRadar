"""Crawler de búsqueda web vía Tavily AI.

Genera queries genéricas desde sources.yaml. Importante: las queries NUNCA
se construyen desde el corpus (RGPD). Hard cap diario via GRANT_SEARCH_MAX_PER_DAY.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.dedupe import fingerprint

# Mapping dominio → nombre legible para el campo `organism`. Cubre los
# patrocinadores recurrentes que la usuaria reconocerá en el listado.
# Si una URL no matchea, caemos al hostname literal (ej. "docm.jccm.es").
_DOMAIN_ORGANISM: dict[str, str] = {
    "fundacionlacaixa.org": "Fundación 'la Caixa'",
    "lacaixa.es": "Fundación 'la Caixa'",
    "obrasocial.lacaixa.es": "Fundación 'la Caixa'",
    "fundacionibercaja.es": "Fundación Ibercaja",
    "ibercaja.es": "Fundación Ibercaja",
    "fundacioniberdrola.org": "Fundación Iberdrola España",
    "fundacionbbva.es": "Fundación BBVA",
    "fundacionbankinter.org": "Fundación Bankinter",
    "fundacionmapfre.org": "Fundación MAPFRE",
    "fundaciontelefonica.com": "Fundación Telefónica",
    "fundacionbancosantander.com": "Fundación Banco Santander",
    "fundacionrepsol.com": "Fundación Repsol",
    "boe.es": "BOE — Boletín Oficial del Estado",
    "infosubvenciones.es": "BDNS — Base de Datos Nacional de Subvenciones",
    "docm.jccm.es": "DOCM — Diario Oficial de Castilla-La Mancha",
    "castillalamancha.es": "Junta de Comunidades de Castilla-La Mancha",
    "jccm.es": "Junta de Comunidades de Castilla-La Mancha",
    "mscbs.gob.es": "Ministerio de Sanidad",
    "sanidad.gob.es": "Ministerio de Sanidad",
    "mdsocialesa2030.gob.es": "Ministerio de Derechos Sociales",
    "inclusion.gob.es": "Ministerio de Inclusión, Seguridad Social y Migraciones",
    "igualdad.gob.es": "Ministerio de Igualdad",
    "interior.gob.es": "Ministerio del Interior",
    "aecid.es": "AECID",
    # Financiadores privados recurrentes del histórico (docs/taxonomia-corpus.md)
    "fundacionmutua.es": "Fundación Mutua Madrileña",
    "fundacionmontemadrid.es": "Fundación Montemadrid",
    "fundaciononce.es": "Fundación ONCE",
    "eroski.es": "EROSKI",
    "leroymerlin.es": "Leroy Merlin España",
    "fundacionprobitas.org": "Fundación Probitas",
    "fundacionsoliss.es": "Fundación Soliss",
    "inese.es": "INESE",
    # Diputaciones y ayuntamientos con convocatoria recurrente
    "dipualba.es": "Diputación Provincial de Albacete",
    "dipucr.es": "Diputación Provincial de Ciudad Real",
    "dipucuenca.es": "Diputación Provincial de Cuenca",
    "dguadalajara.es": "Diputación Provincial de Guadalajara",
    "diputoledo.es": "Diputación Provincial de Toledo",
    "albacete.es": "Ayuntamiento de Albacete",
    "guadalajara.es": "Ayuntamiento de Guadalajara",
    "toledo.es": "Ayuntamiento de Toledo",
    "ciudadreal.es": "Ayuntamiento de Ciudad Real",
    "cuenca.es": "Ayuntamiento de Cuenca",
    "valdepenas.es": "Ayuntamiento de Valdepeñas",
    "azuqueca.es": "Ayuntamiento de Azuqueca de Henares",
}


def _organism_from_url(url: str) -> str | None:
    """Extrae un organismo legible del dominio. Devuelve None si no reconoce."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return None
    if not host:
        return None
    # Prueba match exacto y luego subdominios
    for domain, name in _DOMAIN_ORGANISM.items():
        if host == domain or host.endswith("." + domain):
            return name
    # Fallback: hostname sin www. y sin TLD obvio
    host = host.removeprefix("www.")
    return host or None


def _clean_title(title: str) -> str:
    """Limpia el título devuelto por Tavily.

    Tavily a veces devuelve títulos truncados con `...` o `…`, prefijos
    inútiles `[PDF]`/`[DOC]`, y trailing como ` | NombreSitio`.
    """
    title = title.strip()
    # Quitar prefijos tipo [PDF] o [DOC]
    title = re.sub(r"^\[(?:PDF|DOC|DOCX|HTML)\]\s*", "", title, flags=re.IGNORECASE)
    # Quitar trailing " | algo" o " - algo" si la cola es corta
    # (suele ser nombre del sitio), pero conservar separadores en mitad del título
    title = re.sub(r"\s*[|·]\s*[^|·]{1,40}$", "", title)
    # Reemplazar elipsis trailing por nada
    title = re.sub(r"\s*[…]+\s*$", "", title)
    title = re.sub(r"\s*\.\.\.\s*$", "", title)
    return title.strip()

log = structlog.get_logger(__name__)

TAVILY_ENDPOINT = "https://api.tavily.com/search"


def select_queries_for_run(
    queries: list[str], cap: int | None, day_index: int
) -> list[str]:
    """Selecciona las queries de un run respetando el cap diario.

    Si hay más queries que cap, rota la ventana según `day_index` (día del
    año): así todas las queries se ejecutan a lo largo de la semana en vez de
    quedar las últimas silenciosamente fuera. Las primeras de la lista entran
    en más ventanas — ordenar sources.yaml por prioridad.
    """
    if cap is None or cap <= 0 or len(queries) <= cap:
        return queries if cap is None or cap <= 0 else queries[:cap]
    offset = day_index % len(queries)
    rotated = queries[offset:] + queries[:offset]
    return rotated[:cap]


class TavilyCrawler:
    """Crawler que llama a Tavily Search API."""

    name = "tavily"

    def __init__(
        self,
        *,
        api_key: str,
        queries: list[str],
        topic: str = "general",
        search_depth: str = "basic",
        max_results_per_query: int = 10,
        max_queries_per_run: int | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("Tavily api_key vacío. Define GRANT_TAVILY_API_KEY.")
        self.api_key = api_key
        self.queries = queries
        self.topic = topic
        self.search_depth = search_depth
        self.max_results_per_query = max_results_per_query
        self.max_queries_per_run = max_queries_per_run
        self._client = client

    async def _search(self, client: httpx.AsyncClient, query: str) -> list[dict[str, Any]]:
        payload = {
            "api_key": self.api_key,
            "query": query,
            "topic": self.topic,
            "search_depth": self.search_depth,
            "max_results": self.max_results_per_query,
            "include_answer": False,
            "include_raw_content": False,
        }
        try:
            response = await client.post(TAVILY_ENDPOINT, json=payload, timeout=30.0)
            response.raise_for_status()
            data = response.json()
            return data.get("results", []) or []
        except httpx.HTTPError as exc:
            log.warning("tavily.search.error", query=query, error=str(exc))
            return []

    async def discover(self) -> list[Opportunity]:
        today = datetime.now(UTC)
        queries = select_queries_for_run(
            self.queries, self.max_queries_per_run, today.timetuple().tm_yday
        )

        log.info(
            "tavily.discover.start",
            n_queries=len(queries),
            n_configured=len(self.queries),
        )

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=30.0)
        opportunities: list[Opportunity] = []
        seen_urls: set[str] = set()
        detected_at = datetime.now(UTC)

        try:
            for query in queries:
                results = await self._search(client, query)
                for r in results:
                    url = (r.get("url") or "").strip()
                    title = (r.get("title") or "").strip()
                    if not url or not title:
                        continue
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)

                    snippet = (r.get("content") or r.get("snippet") or "").strip()
                    cleaned_title = _clean_title(title)
                    organism = _organism_from_url(url)
                    raw_text = f"{cleaned_title}\n\n{snippet}"

                    opp = Opportunity(
                        fingerprint=fingerprint(url, cleaned_title),
                        source=f"tavily:{query[:40]}",
                        url=url,
                        title=cleaned_title,
                        organism=organism,
                        raw_text=raw_text,
                        detected_at=detected_at,
                    )
                    opportunities.append(opp)
        finally:
            if owns_client:
                await client.aclose()

        log.info("tavily.discover.done", count=len(opportunities))
        return opportunities


def build_tavily_crawler(
    sources_yaml: dict[str, Any],
    api_key: str,
    *,
    max_queries_per_run: int | None = None,
    settings: Any = None,
) -> Any:
    """Factory del crawler de búsqueda.

    Ya no envuelve ninguna cascada LLM: el enriquecimiento per-item (limpiar
    títulos débiles, deducir organismo y plazo) lo absorbió el gate en lotes,
    que hace lo mismo con una fracción de las requests y además decide si el
    resultado merece notificarse.
    """
    cfg = sources_yaml.get("tavily") or {}
    if not cfg.get("enabled", True):
        return None
    if not api_key:
        log.warning("tavily.skip.no_api_key")
        return None
    # Cap diario: explícito > settings (GRANT_SEARCH_MAX_PER_DAY) > sin límite.
    if max_queries_per_run is None and settings is not None:
        max_queries_per_run = getattr(settings, "search_max_per_day", None)
    return TavilyCrawler(
        api_key=api_key,
        queries=cfg.get("queries", []),
        topic=cfg.get("topic", "general"),
        search_depth=cfg.get("search_depth", "basic"),
        max_results_per_query=cfg.get("max_results_per_query", 10),
        max_queries_per_run=max_queries_per_run,
    )
