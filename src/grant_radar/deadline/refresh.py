"""Volver a mirar los plazos aproximados de lo que ya está guardado.

Una fecha aproximada se cuenta desde el alta en BDNS porque ese día aún no se
había publicado. La fecha buena llega después, en el registro o en el DOCM, y el
rastreador no la ve: salta lo que ya conoce. El 27/12/2026 dos convocatorias de
la Junta seguían con la aproximada teniendo el registro la exacta.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date
from typing import Final

import structlog

from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.bdns import codigo_bdns_of, refresh_registries
from grant_radar.deadline.llm import read_registry_term
from grant_radar.deadline.model import MAX_LLM_CONFIDENCE, ResolvedDeadline
from grant_radar.deadline.resolver import apply, resolve_deadlines
from grant_radar.deadline.rules import find_amounts
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.storage.repos import OpportunityRepo

log = structlog.get_logger(__name__)

# El correo va detrás de esto. Son unas 150 fichas a medio segundo cada una; lo
# que no quepa se queda como estaba y se vuelve a intentar mañana.
REFRESH_TIMEOUT_SECONDS: Final[float] = 240.0


# Casillas ilegibles que se consultan a un modelo por noche.
MAX_MODEL_READS: Final[int] = 10


async def _read_with_model(
    settings: Settings,
    cascade: CascadeEnricher,
    opps: list[Opportunity],
    resolved: dict[str, ResolvedDeadline],
    *,
    today: date,
) -> None:
    """Lo que las reglas no han sabido leer en el registro lo interpreta un modelo.

    Sale con origen `llm`, el de menos rango: se enseña como «sin confirmar».
    """
    asked = 0
    for opp in opps:
        registry = opp.registry or {}
        fin = str(registry.get("text_fin") or "").strip()
        known = resolved.get(opp.fingerprint)
        if opp.deadline is not None or not fin or (known and known.is_known):
            continue
        if not find_amounts(fin):
            continue
        if asked == MAX_MODEL_READS:
            log.warning("deadline.refresh.model_limit", tope=MAX_MODEL_READS)
            return
        asked += 1
        term = await read_registry_term(
            cascade, inicio=str(registry.get("text_inicio") or "").strip(), fin=fin
        )
        if term is None:
            continue
        reread = replace(opp, registry={**registry, "text_fin": term, "text_inicio": ""})
        found, _ = await resolve_deadlines(
            [reread], settings=settings, today=today, max_llm_items=0,
            max_publication_lookups=0, ignore_current=True, documents=False,
        )
        outcome = found[opp.fingerprint]
        if outcome.origen == "registro_texto":
            resolved[opp.fingerprint] = replace(
                outcome,
                origen="llm",
                confianza=min(outcome.confianza, MAX_LLM_CONFIDENCE),
                evidencia=f"plazo del registro BDNS: «{fin[:160]}», interpretado por un modelo",
            )


def _improves(opp: Opportunity, outcome: ResolvedDeadline) -> bool:
    """¿Lo que se ha averiguado vale más que lo que ya había?

    Sobre una fecha leída de las bases solo manda el registro. Y una contada
    desde la publicación de verdad no se cambia por una aproximada.
    """
    if opp.deadline is None or opp.deadline_base_estimada:
        return True
    if outcome.origen not in ("registro", "registro_texto"):
        return False
    return not (outcome.base_estimada and opp.deadline_origin == "derivado")


async def refresh_deadlines(
    settings: Settings,
    opps: list[Opportunity],
    *,
    today: date,
    documents: bool = False,
    cascade: CascadeEnricher | None = None,
    timeout: float = REFRESH_TIMEOUT_SECONDS,
) -> int:
    """Recalcula el plazo con lo que digan hoy el registro y el archivo del DOCM.

    Devuelve cuántas cambiaron. Si no se averigua nada, se queda lo que había, y
    nunca toca una fecha del registro ni una puesta a mano. No gasta búsquedas; con
    `documents` lee además las bases, y con `cascade` pregunta a un modelo por las
    casillas del registro que las reglas no entienden.
    """
    repo = OpportunityRepo(settings.db_path)
    changed = 0
    try:
        async with asyncio.timeout(timeout):
            await refresh_registries(opps, cited=True)
    except TimeoutError:
        log.warning("deadline.refresh.timeout", pedidas=len(opps))
    # Sin registro no hay con qué recalcular, y contar desde el texto guardado
    # podría empeorar lo que ya se sabía.
    fresh = [o for o in opps if o.registry or codigo_bdns_of(o) is None]
    resolved, _ = await resolve_deadlines(
        fresh,
        settings=settings,
        today=today,
        max_llm_items=0,
        max_publication_lookups=0,
        ignore_current=True,
        documents=documents,
    )
    if cascade is not None:
        try:
            async with asyncio.timeout(timeout):
                await _read_with_model(settings, cascade, fresh, resolved, today=today)
        except TimeoutError:
            log.warning("deadline.refresh.model_timeout")
    for opp in fresh:
        outcome = resolved.get(opp.fingerprint)
        if outcome is None or opp.id is None or not _improves(opp, outcome):
            continue
        before = opp.deadline
        if apply(opp, outcome, today=today, replace_deduced=True):
            await repo.update_deadline(opp.id, resolved=outcome, replace_deduced=True)
            changed += 1
            log.info(
                "deadline.refresh.changed",
                opp_id=opp.id,
                antes=before.isoformat() if before else None,
                ahora=opp.deadline.isoformat() if opp.deadline else None,
                aproximada=opp.deadline_base_estimada,
            )
    log.info("deadline.refresh.done", revisadas=len(opps), cambiadas=changed)
    return changed


async def refresh_approximate(
    settings: Settings, *, today: date, cascade: CascadeEnricher | None = None
) -> int:
    """La revisión de cada noche: lo que sigue vivo, tiene código BDNS y su fecha
    falta, es aproximada o se leyó de un documento.

    Lo leído de un documento entra porque puede estar mal: la 950629 cerraba el
    19/01 y salía el 31, que era el plazo para entregar la memoria.
    """
    repo = OpportunityRepo(settings.db_path)
    alive = await repo.list_open_undecided(today=today, limit=-1)
    alive += await repo.list_filtered(
        triaging_status="preparing", only_matching_profile=False, limit=None
    )
    return await refresh_deadlines(
        settings,
        [
            o for o in alive
            if (o.source == "bdns" or o.matches_ong_profile)
            and codigo_bdns_of(o) is not None
            and (
                o.deadline_base_estimada
                or o.deadline_origin in ("desconocido", "texto", "derivado", "llm")
            )
        ],
        today=today,
        cascade=cascade,
    )


__all__ = ["REFRESH_TIMEOUT_SECONDS", "refresh_approximate", "refresh_deadlines"]
