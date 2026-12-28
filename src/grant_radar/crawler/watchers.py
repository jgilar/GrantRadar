"""Watchers de financiadores privados: hash/diff de su página de convocatorias.

Los ~10 convocantes privados del histórico (taxonomía §5) no publican en ningún
boletín ni en BDNS: solo en su web. Buscarlos a diario por Tavily gastaba cuota
para redescubrir siempre lo mismo, y el resultado dependía del ranking del
buscador.

Aquí se hace lo contrario: se descarga su página de convocatorias, se extrae el
texto principal, se hashea y **solo cuando el hash cambia** se emite una
`Opportunity` que irá al gate. El coste en estado estacionario es una petición
HTTP por financiador y cero llamadas LLM.

Un error HTTP se registra en `watcher_state.error` y se loggea; nunca tumba el
run ni se confunde con "no ha cambiado".

**La URL del YAML es una semilla, no una garantía.** Las convocatorias cambian
de dirección entre ediciones, así que encima del diff determinista hay una capa
que lo verifica: cuando un watcher falla varias veces seguidas o lleva
demasiado tiempo sin cambiar (`STALE_DAYS`, más que cualquier ciclo anual
razonable), se re-localiza por búsqueda dirigida al dominio del financiador y
los candidatos pasan por el gate como cualquier otra oportunidad. La URL que
resulte se guarda en `watcher_state.resolved_url` y manda sobre la del YAML.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.dedupe import fingerprint as make_fingerprint
from grant_radar.enrichment.content_fetcher import extract_main_text
from grant_radar.storage.repos import WatcherStateRepo

log = structlog.get_logger(__name__)

# Búsqueda web inyectada: recibe una query y devuelve resultados crudos
# ({"url","title","content"}). Se inyecta para no acoplar los watchers a Tavily.
SearchFn = Callable[[str], Awaitable[list[dict[str, Any]]]]

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 20.0
# Nada por debajo de esto es una página de convocatorias útil (error, redirect
# a JS, muro de cookies): se trata como fallo, no como cambio.
MIN_CONTENT_CHARS = 200

# Cuándo dejar de fiarse de la URL fija y volver a buscarla:
FAILURES_BEFORE_REDISCOVERY = 2      # dos runs seguidos fallando
STALE_DAYS = 200                     # o más de medio año sin un solo cambio
REDISCOVERY_COOLDOWN_DAYS = 7        # sin repetir la búsqueda a diario

# Fragmentos volátiles que cambiarían el hash cada día sin que cambie nada real.
_VOLATILE_PATTERNS = (
    re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"),          # fechas
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"),               # horas
    re.compile(r"\b[0-9a-f]{16,}\b", re.IGNORECASE),           # nonces / hashes
    re.compile(r"\?v=\d+|&v=\d+|[?&]_=\d+"),                   # cache busters
)


@dataclass
class WatcherEntry:
    key: str
    nombre: str
    url: str
    rss: str | None = None
    enabled: bool = True


def load_watcher_entries(config: dict[str, Any]) -> list[WatcherEntry]:
    entries: list[WatcherEntry] = []
    for raw in config.get("watchers") or []:
        if not raw.get("key") or not raw.get("url"):
            log.warning("watchers.entry_incomplete", entry=raw)
            continue
        entries.append(
            WatcherEntry(
                key=str(raw["key"]),
                nombre=str(raw.get("nombre") or raw["key"]),
                url=str(raw["url"]),
                rss=str(raw["rss"]) if raw.get("rss") else None,
                enabled=bool(raw.get("enabled", True)),
            )
        )
    return entries


def normalize_for_hash(text: str) -> str:
    """Quita lo que cambia solo por el paso del tiempo.

    Sin esto, una fecha de "última actualización" en el pie bastaría para que
    cada watcher disparara una falsa alarma diaria.
    """
    out = text
    for pattern in _VOLATILE_PATTERNS:
        out = pattern.sub(" ", out)
    return re.sub(r"\s+", " ", out).strip().lower()


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_for_hash(text).encode("utf-8")).hexdigest()


def domain_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


def needs_rediscovery(state: dict[str, Any] | None, *, now: datetime) -> str | None:
    """¿Hay que dejar de fiarse de la URL fija? Devuelve el motivo o None.

    Dos señales, ambas vistas en producción:
    - falla repetidamente (la URL de la edición anterior devuelve 404);
    - responde 200 pero lleva una eternidad sin cambiar, lo que en una página
      de convocatorias significa que ha quedado congelada y la actividad se ha
      mudado a otra dirección.
    """
    if state is None:
        return None

    last_try = _parse_iso(state.get("last_rediscovery_at"))
    if last_try is not None and (now - last_try) < timedelta(days=REDISCOVERY_COOLDOWN_DAYS):
        return None

    if (state.get("consecutive_failures") or 0) >= FAILURES_BEFORE_REDISCOVERY:
        return f"{state['consecutive_failures']} fallos seguidos"

    reference = _parse_iso(state.get("last_changed_at")) or _parse_iso(
        state.get("last_checked_at")
    )
    if reference is not None and (now - reference) > timedelta(days=STALE_DAYS):
        return f"sin cambios desde {reference.date().isoformat()}"

    return None


def _parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def rediscovery_query(entry: WatcherEntry, *, year: int) -> str:
    """Búsqueda dirigida al dominio del financiador, no al buscador abierto."""
    return f"site:{domain_of(entry.url)} {entry.nombre} convocatoria ayudas {year}"


class WatcherCrawler:
    """Implementa el Protocol `Crawler`. Emite solo lo que ha cambiado."""

    name = "watchers"

    def __init__(
        self,
        entries: list[WatcherEntry],
        state_repo: WatcherStateRepo,
        *,
        client: httpx.AsyncClient | None = None,
        search: SearchFn | None = None,
    ) -> None:
        self.entries = [e for e in entries if e.enabled]
        self.state = state_repo
        self._client = client
        # Capa no determinista que verifica las URLs fijas. Sin ella el watcher
        # sigue funcionando, pero queda a merced de que la URL no cambie nunca.
        self._search = search
        # Keys que fallaron en el último `discover` (fetch o contenido inútil).
        self.failures: list[str] = []
        self.rediscovered: list[str] = []

    async def discover(self) -> list[Opportunity]:
        if not self.entries:
            return []

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": "GrantRadar/1.0 (+watcher)"},
        )

        opportunities: list[Opportunity] = []
        self.failures = []
        self.rediscovered = []
        try:
            for entry in self.entries:
                opp = await self._check(client, entry)
                if opp is not None:
                    opportunities.append(opp)
                opportunities.extend(await self._maybe_rediscover(entry))
        finally:
            if owns_client:
                await client.aclose()

        log.info(
            "watchers.discover.done",
            vigilados=len(self.entries),
            cambiados=len(opportunities),
            fallidos=len(self.failures),
            fallos=self.failures,
            redescubiertos=self.rediscovered,
        )
        return opportunities

    async def _maybe_rediscover(self, entry: WatcherEntry) -> list[Opportunity]:
        """Si la URL fija dejó de ser de fiar, vuelve a buscarla.

        Los candidatos NO se aceptan a ciegas: se emiten como oportunidades y
        el gate decide si alguno es de verdad una convocatoria. Lo único que se
        fija automáticamente es la URL efectiva del watcher.
        """
        if self._search is None:
            return []

        state = await self.state.get(entry.key)
        motivo = needs_rediscovery(state, now=datetime.now(UTC))
        if motivo is None:
            return []

        await self.state.mark_rediscovery_attempt(entry.key)
        query = rediscovery_query(entry, year=datetime.now(UTC).year)
        log.warning(
            "watchers.rediscovery.start", key=entry.key, motivo=motivo, query=query
        )

        try:
            results = await self._search(query)
        except Exception as exc:
            log.warning("watchers.rediscovery.error", key=entry.key, error=str(exc))
            return []

        if not results:
            log.warning("watchers.rediscovery.empty", key=entry.key)
            return []

        detected_at = datetime.now(UTC)
        opportunities: list[Opportunity] = []
        for result in results[:5]:
            url = (result.get("url") or "").strip()
            title = (result.get("title") or "").strip()
            if not url or not title:
                continue
            if domain_of(url) != domain_of(entry.url):
                continue
            snippet = (result.get("content") or "").strip()
            opportunities.append(
                Opportunity(
                    fingerprint=make_fingerprint(url, title),
                    source=f"watcher:{entry.key}",
                    url=url,
                    title=title,
                    organism=entry.nombre,
                    raw_text=f"{title}\n\n{snippet}",
                    detected_at=detected_at,
                    registry={"watcher_key": entry.key, "rediscovered": True},
                )
            )

        if opportunities:
            # La primera del dominio pasa a ser la URL vigilada. Si el gate la
            # descarta, el próximo ciclo de staleness la volverá a mover.
            await self.state.set_resolved_url(entry.key, opportunities[0].url)
            self.rediscovered.append(entry.key)
            log.info(
                "watchers.rediscovery.done",
                key=entry.key,
                nueva_url=opportunities[0].url,
                candidatos=len(opportunities),
            )
        return opportunities

    async def _check(
        self, client: httpx.AsyncClient, entry: WatcherEntry
    ) -> Opportunity | None:
        state = await self.state.get(entry.key)
        # La URL efectiva manda sobre la semilla del YAML.
        url = (state or {}).get("resolved_url") or entry.url
        try:
            response = await client.get(url)
            status = response.status_code
            response.raise_for_status()
            body = response.content[:MAX_BYTES]
        except httpx.HTTPError as exc:
            log.warning("watchers.fetch.error", key=entry.key, error=str(exc))
            self.failures.append(entry.key)
            await self.state.record(
                entry.key,
                url=url,
                content_hash=None,
                changed=False,
                http_status=getattr(getattr(exc, "response", None), "status_code", None),
                error=str(exc)[:300],
            )
            return None

        text = extract_main_text(body)
        if len(text) < MIN_CONTENT_CHARS:
            log.warning("watchers.content.too_short", key=entry.key, chars=len(text))
            self.failures.append(entry.key)
            await self.state.record(
                entry.key,
                url=url,
                content_hash=None,
                changed=False,
                http_status=status,
                error=f"contenido insuficiente ({len(text)} chars)",
            )
            return None

        new_hash = content_hash(text)
        previous = (state or {}).get("content_hash")
        changed = previous is not None and previous != new_hash

        await self.state.record(
            entry.key,
            url=url,
            content_hash=new_hash,
            changed=changed or previous is None,
            http_status=status,
            error=None,
        )

        if previous is None:
            # Primera vez: solo se toma la foto. Emitir aquí generaría una
            # avalancha de 10 falsos positivos el día del despliegue.
            log.info("watchers.baseline", key=entry.key)
            return None

        if not changed:
            log.debug("watchers.unchanged", key=entry.key)
            return None

        log.info("watchers.changed", key=entry.key, url=url)
        title = f"{entry.nombre} — cambios en su página de convocatorias"
        return Opportunity(
            fingerprint=make_fingerprint(url, f"{title} {new_hash[:12]}"),
            source=f"watcher:{entry.key}",
            url=url,
            title=title,
            organism=entry.nombre,
            raw_text=f"{title}\n\n{text}",
            detected_at=datetime.now(UTC),
            registry={"watcher_key": entry.key},
        )


def build_watcher_crawler(
    config: dict[str, Any],
    state_repo: WatcherStateRepo,
    *,
    search: SearchFn | None = None,
) -> WatcherCrawler | None:
    entries = load_watcher_entries(config)
    if not entries:
        return None
    return WatcherCrawler(entries, state_repo, search=search)


def build_tavily_search_fn(api_key: str) -> SearchFn | None:
    """Adapta Tavily a `SearchFn` para la re-localización de watchers.

    Es una búsqueda acotada (`site:` del propio financiador, solo cuando un
    watcher se ha roto y como mucho una vez por semana), no el barrido
    semanal de descubrimiento.
    """
    if not api_key:
        return None

    from grant_radar.crawler.tavily import TavilyCrawler

    crawler = TavilyCrawler(api_key=api_key, queries=[], max_results_per_query=5)

    async def _search(query: str) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=30.0) as client:
            return await crawler._search(client, query)

    return _search
