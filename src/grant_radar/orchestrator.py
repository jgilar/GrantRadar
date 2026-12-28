"""Orquestación del descubrimiento: discover → pre-filtro → gate → store → notify.

El cambio de la fase 2 está en el centro del flujo: quien decide qué llega al
correo ya no es un filtro de keywords, sino el veredicto estructurado del gate
(`gate.schema.is_notifiable`). El filtro de perfil sigue corriendo, pero como
pre-filtro barato y como señal que se persiste.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any, Final

import structlog

from grant_radar.config.settings import (
    Settings,
    load_ong_profile,
    load_sources,
    load_watchers,
    parse_search_days,
    tracker_yaml_path,
)
from grant_radar.crawler.base import Crawler, Opportunity
from grant_radar.crawler.bdns import build_bdns_crawler, refresh_registries
from grant_radar.crawler.boe import build_boe_crawler
from grant_radar.crawler.docm import build_docm_crawler
from grant_radar.crawler.tavily import build_tavily_crawler
from grant_radar.crawler.watchers import (
    build_tavily_search_fn,
    build_watcher_crawler,
)
from grant_radar.deadline.model import ResolvedDeadline
from grant_radar.deadline.refresh import refresh_approximate
from grant_radar.deadline.resolver import (
    PHASE_TIMEOUT_SECONDS,
    DeadlineStats,
    resolve_deadlines,
    resolve_offline,
)
from grant_radar.deadline.resolver import apply as apply_deadline
from grant_radar.gate.batch import (
    escalate_ambiguous,
    evaluate,
    item_from_opportunity,
)
from grant_radar.gate.cascade_builder import build_gate_cascade
from grant_radar.gate.pending import load_pending
from grant_radar.gate.prefilter import prefilter
from grant_radar.gate.schema import (
    GateVerdict,
    failed_criteria,
    is_notifiable,
    select_hints,
)
from grant_radar.notifier.ntfy import build_ntfy_notifier_from_settings
from grant_radar.notifier.open_set import collect_open_undecided
from grant_radar.notifier.smtp import build_smtp_notifier_from_settings
from grant_radar.observability.metrics import metrics
from grant_radar.observability.trace import trace, trace_key
from grant_radar.recurrence.classifier import classify
from grant_radar.storage.repos import (
    DOCMSumarioRepo,
    GateVerdictRepo,
    NotificationRepo,
    OpportunityRepo,
    WatcherStateRepo,
)
from grant_radar.tracker.recurring import TrackerStateRepo, load_tracker_entries

log = structlog.get_logger(__name__)

# Hora de Madrid a la que se vuelve a intentar lo que la noche dejó sin evaluar.
# Está aquí, y no en el scheduler, porque el aviso del correo también la dice.
PENDING_RETRY_AT: Final = time(7, 0)


def _gate_warning(unevaluated: int) -> str:
    return (
        f"Los modelos dejaron de responder y {unevaluated} convocatoria(s) quedan "
        f"sin evaluar. Se vuelven a intentar a las {PENDING_RETRY_AT:%H:%M}: si "
        "alguna encaja, llegará otro correo. Lo marcado «sin evaluación LLM» está "
        "comprobado solo contra el registro BDNS (región, tipo de beneficiario y "
        "plazo)."
    )


def _retry_note(evaluated: int, left: int) -> str:
    note = (
        "Esta madrugada quedaron convocatorias sin evaluar. Ya se han revisado "
        f"{evaluated}, y estas son las que encajan."
    )
    if left:
        note += f" Faltan {left}, que se vuelven a intentar esta noche."
    return note


@dataclass
class RunResult:
    discovered: int
    matching_profile: int
    new_in_db: int
    notification_sent: bool
    notification_error: str | None = None
    gated: int = 0
    notifiable: int = 0
    hints: int = 0
    gate_requests: int = 0
    gate_unavailable: bool = False
    unevaluated: list[str] = field(default_factory=list)
    deadlines_resolved: int = 0
    deadlines_unknown: int = 0
    # Cuántas abiertas y sin decidir llevó el correo. Es lo que distingue un
    # correo vacío de uno que solo recuerda: sin este contador, un día sin
    # novedades y un día sin correo se leen igual en la traza.
    open_undecided: int = 0


@dataclass
class RetryResult:
    """Resultado de `retry_pending`."""

    pending: int = 0
    notifiable: int = 0
    unevaluated: int = 0
    gate_requests: int = 0
    gate_unavailable: bool = False
    notification_sent: bool = False
    notification_error: str | None = None


async def _run_crawler_safe(crawler: Crawler) -> list[Opportunity]:
    try:
        return await crawler.discover()
    except Exception as exc:
        log.error("crawler.error", crawler=crawler.name, error=str(exc))
        metrics().incr("crawler_errors")
        return []


def _should_run_search(settings: Settings, today: datetime) -> bool:
    """¿Toca search web hoy? Lo dice `GRANT_SEARCH_DAYS`, diario por defecto.

    La cadencia se cambia SIN tocar código — `"*"` todos los días, `"0"` solo
    los lunes, `"0,3"` lunes y jueves. El formato completo, con el porqué de
    cada opción, está en el campo `search_days` de `config/settings.py`.

    Pasó de semanal a diaria el 13/08/2026. El motivo no es la cuota de Tavily
    —a diario son ~274 créditos/mes de los 1.000 del plan, un 27 %— sino que
    para `caixa-social`, `fundacion-mutua-madrilena` y `leroy-merlin-social`,
    bloqueados por WAF, el search NO es un refuerzo: es su único canal, y
    semanal les dejaba seis días ciegos. Ver docs/hallazgo-9-cobertura.md.

    Un valor ilegible NO tumba el run y NO apaga el search: se avisa y se corre.
    Es deliberado, y es la única decisión de esta función que no es obvia. Esto
    lo ejecuta un job desatendido a las 02:30; entre las dos formas de
    equivocarse, un search de más cuesta nueve créditos de una cuota que sobra,
    y un search de menos es un día ciego del que nadie se entera. La segunda es
    justo el fallo que este cambio viene a arreglar.
    """
    try:
        dias = parse_search_days(settings.search_days)
    except ValueError as exc:
        log.warning("orchestrator.search_days.invalido", error=str(exc), fallback="diario")
        return True
    return dias is None or today.weekday() in dias


async def _select_crawlers(
    settings: Settings,
    sources: dict,
    *,
    only_source: str | None = None,
    include_search: bool,
) -> list[Crawler]:
    crawlers: list[Crawler] = []

    if only_source in (None, "boe"):
        boe = build_boe_crawler(sources)
        if boe is not None:
            crawlers.append(boe)

    if only_source in (None, "bdns"):
        # Los fingerprints ya vistos evitan pedir el detalle de lo conocido.
        known = await OpportunityRepo(settings.db_path).fingerprints_seen()
        bdns = build_bdns_crawler(sources, known_fingerprints=known)
        if bdns is not None:
            crawlers.append(bdns)

    if only_source in (None, "docm"):
        # El sumario se archiva según llega: es la ventana hacia adelante, y la
        # fecha de publicación que guarda es la que `deadline` busca hoy con LLM.
        docm = build_docm_crawler(
            sources, archive=DOCMSumarioRepo(settings.db_path)
        )
        if docm is not None:
            crawlers.append(docm)

    if only_source in (None, "watchers"):
        # La búsqueda es la capa que verifica las URLs fijas: sin ella un
        # watcher cuya convocatoria cambió de dirección se quedaría mudo.
        watcher = build_watcher_crawler(
            load_watchers(),
            WatcherStateRepo(settings.db_path),
            search=build_tavily_search_fn(settings.tavily_api_key),
        )
        if watcher is not None:
            crawlers.append(watcher)

    run_search = include_search or only_source == "tavily"
    if (
        only_source in (None, "tavily")
        and settings.search_backend == "tavily"
        and run_search
    ):
        tavily = build_tavily_crawler(
            sources, settings.tavily_api_key, settings=settings
        )
        if tavily is not None:
            crawlers.append(tavily)

    return crawlers


async def _run_gate(
    settings: Settings,
    candidates: list[Opportunity],
    profile: dict,
) -> tuple[dict[str, GateVerdict], list[str], int, bool]:
    """Ejecuta el gate. Devuelve (veredictos, no evaluados, requests, caído)."""
    if not candidates:
        return {}, [], 0, False

    if not settings.gate_enabled:
        log.warning("gate.disabled")
        return {}, [o.fingerprint for o in candidates], 0, True

    cascade = build_gate_cascade(settings)
    if cascade is None:
        log.error("gate.no_cascade", candidates=len(candidates))
        return {}, [o.fingerprint for o in candidates], 0, True

    items = [item_from_opportunity(o) for o in candidates]
    outcome = await evaluate(items, cascade, profile)
    if not outcome.exhausted:
        outcome = await escalate_ambiguous(outcome, items, cascade, profile)

    return (
        outcome.verdicts,
        outcome.unevaluated,
        outcome.requests,
        # Si solo se quedó a medias la segunda revisión, todo tiene veredicto y no
        # hay nada de lo que avisar. Contándolo como caída, el correo dio 5 falsas
        # alarmas en 16 noches.
        outcome.exhausted and bool(outcome.unevaluated),
    )


async def _pending_for_gate(
    settings: Settings,
    profile: dict[str, Any],
    *,
    now: datetime,
    skip: Collection[str] = (),
) -> list[Opportunity]:
    """Lo que otras noches se quedó sin evaluar, listo para preguntar por ello."""
    pending, _ = await load_pending(settings.db_path, today=now.date())
    pending, _ = prefilter(
        [o for o in pending if o.fingerprint not in skip], profile, today=now
    )
    # El registro no se guarda en la base, y sin él el modelo no sabe quién puede
    # pedir la ayuda.
    await refresh_registries(pending)
    return pending


async def _store_verdict(
    repo: GateVerdictRepo, opp_id: int | None, verdict: GateVerdict | None
) -> None:
    """Guarda el veredicto de un modelo. El `determinista` no: es una suposición
    para el correo de esa noche, y guardada pasaba por un juicio de verdad. De las
    9 que había el 27/12/2026, 8 no encajaban."""
    if opp_id is not None and verdict is not None and verdict.origen == "llm":
        await repo.upsert(opp_id, verdict)


def _deterministic_verdict(opp: Opportunity) -> GateVerdict | None:
    """Veredicto sin LLM para lo que viene del registro BDNS.

    Región, tipo de beneficiario y plazo ya los verificó el crawler contra el
    API. Es lo único que se puede notificar con el gate caído sin volver al
    nivel de ruido de la fase 1.
    """
    if opp.source != "bdns" or not opp.registry:
        return None
    return GateVerdict(
        item_id=opp.fingerprint,
        tipo_pagina="convocatoria_abierta",
        elegible_entidades_sin_animo_lucro=bool(
            opp.registry.get("elegible_determinista", False)
        ),
        territorio_aplica=True,   # el barrido ya filtra estatal + CLM en servidor
        plazo_vigente=True,       # el crawler descarta lo cerrado
        encaje_perfil=1.0 if opp.matches_ong_profile else 0.5,
        titulo_limpio=opp.title,
        deadline_iso=opp.deadline.isoformat() if opp.deadline else None,
        resumen_1_linea=opp.registry.get("finalidad") or "",
        origen="determinista",
        modelo=None,
    )


async def run_once(
    settings: Settings,
    *,
    only_source: str | None = None,
    persist: bool = True,
    notify: bool = True,
    dry_run: bool = False,
    include_search: bool | None = None,
) -> RunResult:
    """Ejecuta un ciclo completo de descubrimiento."""
    run_started_at = datetime.now(UTC)
    sources = load_sources()
    profile = load_ong_profile()

    if include_search is None:
        include_search = _should_run_search(settings, run_started_at)

    crawlers = await _select_crawlers(
        settings, sources, only_source=only_source, include_search=include_search
    )
    if not crawlers:
        log.warning("orchestrator.no_crawlers", only_source=only_source)
        return RunResult(0, 0, 0, False)

    log.info(
        "orchestrator.run.start",
        crawlers=[c.name for c in crawlers],
        dry_run=dry_run,
        include_search=include_search,
    )

    # 1) Discover en paralelo
    discovered_lists = await asyncio.gather(*[_run_crawler_safe(c) for c in crawlers])
    discovered: list[Opportunity] = [o for sub in discovered_lists for o in sub]
    metrics().incr("opportunities_discovered", len(discovered))

    # 2) Pre-filtro barato (rellena matches_ong_profile como señal)
    candidates, prefilter_stats = prefilter(discovered, profile, today=run_started_at)
    matching = [o for o in discovered if o.matches_ong_profile]
    metrics().incr("opportunities_filtered", len(matching))

    # 2.5) Plazo por las vías gratuitas (registro + texto ya en memoria). Va
    # ANTES del gate para que `GateItem.plazo` llegue relleno sin tocar el
    # prompt. Lo caro —bajarse las bases, preguntar al modelo— espera al punto
    # 4.5: aquí las opportunities aún no están persistidas y sin `opp.id` no hay
    # caché de PDFs que valga.
    today = run_started_at.date()
    for opp in discovered:
        apply_deadline(opp, resolve_offline(opp, today=today))

    # 2.6) Lo que se quedó sin evaluar otras noches. Va detrás de lo nuevo: si
    # falta tiempo, espera lo que ya estaba esperando.
    pending: list[Opportunity] = []
    if only_source is None and persist and not dry_run:
        pending = await _pending_for_gate(
            settings,
            profile,
            now=run_started_at,
            skip={o.fingerprint for o in discovered},
        )
    to_judge = [*candidates, *pending]

    # 3) Gate: quien decide de verdad
    verdicts, unevaluated, gate_requests, gate_down = await _run_gate(
        settings, to_judge, profile
    )

    # Con el gate caído, BDNS aún se puede notificar: su veredicto no depende
    # de ningún modelo.
    if gate_down:
        for opp in to_judge:
            if opp.fingerprint in verdicts:
                continue
            fallback = _deterministic_verdict(opp)
            if fallback is not None:
                verdicts[opp.fingerprint] = fallback

    by_fingerprint = {o.fingerprint: o for o in discovered}
    notifiable_fps = {
        fp
        for fp, verdict in verdicts.items()
        if is_notifiable(verdict, min_encaje=settings.min_encaje)
    }
    hint_fps = [h.item_id for h in select_hints(list(verdicts.values()))]

    tracer = trace()
    for opp in to_judge:
        verdict = verdicts.get(opp.fingerprint)
        if verdict is None:
            tracer.record(trace_key(opp.url), "gate", resultado="sin_evaluar")
            continue
        fallos = failed_criteria(verdict, min_encaje=settings.min_encaje)
        tracer.record(
            trace_key(opp.url),
            "gate",
            resultado="notificable" if not fallos else "no_notificable",
            criterios_fallidos=fallos,
            tipo_pagina=verdict.tipo_pagina,
            elegible=verdict.elegible_entidades_sin_animo_lucro,
            territorio=verdict.territorio_aplica,
            plazo_vigente=verdict.plazo_vigente,
            encaje=verdict.encaje_perfil,
            origen=verdict.origen,
            modelo=verdict.modelo,
            deadline_iso=verdict.deadline_iso,
        )

    log.info(
        "orchestrator.gate.done",
        candidatos=len(to_judge),
        repescadas=len(pending),
        veredictos=len(verdicts),
        notificables=len(notifiable_fps),
        pistas=len(hint_fps),
        requests=gate_requests,
        gate_caido=gate_down,
        sin_evaluar=len(unevaluated),
    )

    # 4) Persistir
    new_opps: list[Opportunity] = []
    hints: list[Opportunity] = []
    repo = OpportunityRepo(settings.db_path)
    if persist and not dry_run:
        verdict_repo = GateVerdictRepo(settings.db_path)
        tracker_entries = load_tracker_entries(tracker_yaml_path())
        tracker_state = TrackerStateRepo(settings.db_path)

        for opp in discovered:
            opp_id, is_new = await repo.upsert(opp)
            opp.id = opp_id

            await _store_verdict(verdict_repo, opp_id, verdicts.get(opp.fingerprint))

            if is_new:
                metrics().incr("opportunities_stored")
                if opp.fingerprint in notifiable_fps:
                    new_opps.append(opp)
                elif opp.fingerprint in hint_fps:
                    hints.append(opp)

            # Clasificar recurrencia para TODA opportunity nueva (pase o no el
            # gate): así el tracker detecta convocatorias conocidas incluso si
            # el gate las descarta por error.
            if is_new:
                await _classify_and_store(
                    opp,
                    repo=repo,
                    tracker_state=tracker_state,
                    tracker_entries=tracker_entries,
                    settings=settings,
                    run_started_at=run_started_at,
                )

        # Lo repescado ya estaba en la base, pero hasta hoy no lo había visto
        # nadie: para el correo es tan nuevo como lo recién descubierto.
        for opp in pending:
            await _store_verdict(verdict_repo, opp.id, verdicts.get(opp.fingerprint))
            if opp.fingerprint in notifiable_fps:
                new_opps.append(opp)
            elif opp.fingerprint in hint_fps:
                hints.append(opp)
    else:
        new_opps = [
            by_fingerprint[fp] for fp in notifiable_fps if fp in by_fingerprint
        ]
        hints = [by_fingerprint[fp] for fp in hint_fps if fp in by_fingerprint]

    # 4.5) Plazo por las vías caras, solo para lo que va al correo. Aquí ya
    # están persistidas, así que la descarga de bases se deduplica por hash y
    # no se repite entre días.
    deadline_stats = DeadlineStats()
    if (new_opps or hints) and not dry_run:
        deadline_stats = await _resolve_deadlines(
            settings,
            [*new_opps, *hints],
            verdicts=verdicts,
            today=today,
            repo=repo,
            persist=persist,
        )

    # 4.6) Fechas aproximadas de días anteriores: quizá hoy ya conste la buena.
    # Antes del correo, para que salga con ella; y si falla, el correo sale igual.
    if only_source is None and persist and not dry_run:
        try:
            await refresh_approximate(
                settings,
                today=today,
                cascade=build_gate_cascade(settings) if settings.gate_enabled else None,
            )
            # Lo de hoy ya va camino del correo: que salga con la fecha revisada.
            for opp in [*new_opps, *hints]:
                stored = await repo.get_by_id(opp.id) if opp.id is not None else None
                if stored is not None:
                    opp.deadline = stored.deadline
                    opp.deadline_origin = stored.deadline_origin
                    opp.deadline_confidence = stored.deadline_confidence
                    opp.deadline_evidence = stored.deadline_evidence
                    opp.deadline_source_url = stored.deadline_source_url
                    opp.deadline_base_estimada = stored.deadline_base_estimada
        except Exception as exc:
            log.warning("orchestrator.refresh.error", error=str(exc))

    # 5) Notificar
    #
    # La sección de abiertas se lee de la BASE, no de esta pasada, y por eso se
    # resuelve aquí y no dentro de `_notify`: es lo que decide si hay correo un
    # día sin novedades. Antes la condición era `new_opps or hints`, y ese `or`
    # era el fallo — sin nada nuevo no salía nada, así que una convocatoria
    # abierta podía pasarse semanas sin que nadie la mencionara.
    #
    # Se excluye lo que ya viaja arriba como novedad: sin eso, una recién
    # descubierta saldría dos veces en el mismo correo.
    notification_sent = False
    notification_error: str | None = None
    open_items: list[dict[str, Any]] = []
    if notify and not dry_run:
        open_items = await collect_open_undecided(
            settings.db_path,
            today=today,
            # El MISMO perfil que acaba de aplicar el pre-filtro en esta pasada.
            # La sección relee con él las filas viejas, y si los dos no fueran
            # el mismo, el correo estaría contando descartes por un criterio con
            # el que nadie descartó nada.
            profile=profile,
            exclude_fingerprints={o.fingerprint for o in new_opps}
            | {h.fingerprint for h in hints},
            dashboard_base_url=getattr(settings, "dashboard_base_url", "").strip(),
            api_token=getattr(settings, "api_token", "").strip(),
        )
    if notify and (new_opps or hints or open_items) and not dry_run:
        notification_sent, notification_error = await _notify(
            settings,
            new_opps,
            hints=hints,
            verdicts=verdicts,
            open_items=open_items,
            gate_warning=_gate_warning(len(unevaluated)) if gate_down else None,
            today=today,
        )

    # Traza del plazo: se anota sobre TODAS las descubiertas, no solo sobre las
    # que pasaron por la fase 4.5. La diferencia entre unas y otras es
    # justamente lo que hay que poder leer en la auditoría — a las que no van al
    # correo solo les ha corrido `resolve_offline`, que es gratis pero no baja
    # documentos, y contar su falta de plazo como un fallo de la fase cara sería
    # medir mal.
    notificadas = {o.fingerprint for o in new_opps} | {h.fingerprint for h in hints}
    for opp in discovered:
        tracer.record(
            trace_key(opp.url),
            "deadline",
            resultado="resuelto" if opp.deadline else "sin_plazo",
            fecha=opp.deadline.isoformat() if opp.deadline else None,
            origen=opp.deadline_origin,
            confianza=opp.deadline_confidence,
            evidencia=opp.deadline_evidence,
            fuente_url=opp.deadline_source_url,
            fase_online=opp.fingerprint in notificadas,
        )
        tracer.record(
            trace_key(opp.url),
            "notify",
            resultado="enviada" if opp.fingerprint in notificadas else "no_enviada",
            bloque=(
                "convocatoria"
                if opp.fingerprint in {o.fingerprint for o in new_opps}
                else "pista"
                if opp.fingerprint in {h.fingerprint for h in hints}
                else None
            ),
            opp_id=opp.id,
        )
    tracer.dump()

    metrics().mark_run()
    log.info(
        "orchestrator.run.done",
        discovered=len(discovered),
        matching=len(matching),
        prefiltrados=prefilter_stats.kept,
        new_in_db=len(new_opps),
        abiertas_sin_decidir=len(open_items),
        notification_sent=notification_sent,
    )

    return RunResult(
        discovered=len(discovered),
        matching_profile=len(matching),
        new_in_db=len(new_opps),
        notification_sent=notification_sent,
        notification_error=notification_error,
        gated=len(verdicts),
        notifiable=len(notifiable_fps),
        hints=len(hints),
        gate_requests=gate_requests,
        gate_unavailable=gate_down,
        unevaluated=unevaluated,
        deadlines_resolved=deadline_stats.resueltos,
        deadlines_unknown=deadline_stats.desconocido,
        open_undecided=len(open_items),
    )


async def retry_pending(settings: Settings) -> RetryResult:
    """Segundo intento, por la mañana, con lo que la noche dejó sin evaluar.

    Sin pendientes no gasta una sola petición. Si algo encaja sale un segundo
    correo solo con eso, incluido lo de BDNS que por la noche salió marcado como
    «sin evaluar»: es su confirmación. Lo que vuelva a quedarse sin evaluar lo
    recoge el run de esta noche.
    """
    now = datetime.now(UTC)
    profile = load_ong_profile()
    pending = await _pending_for_gate(settings, profile, now=now)
    if not pending:
        log.info("orchestrator.retry.nothing_pending")
        return RetryResult()

    verdicts, unevaluated, requests, gate_down = await _run_gate(
        settings, pending, profile
    )
    verdict_repo = GateVerdictRepo(settings.db_path)
    for opp in pending:
        await _store_verdict(verdict_repo, opp.id, verdicts.get(opp.fingerprint))

    result = RetryResult(
        pending=len(pending),
        unevaluated=len(unevaluated),
        gate_requests=requests,
        gate_unavailable=gate_down,
    )
    fits = [
        o for o in pending
        if (verdict := verdicts.get(o.fingerprint)) is not None
        and is_notifiable(verdict, min_encaje=settings.min_encaje)
    ]
    if fits:
        result.notifiable = len(fits)
        await _resolve_deadlines(
            settings,
            fits,
            verdicts=verdicts,
            today=now.date(),
            repo=OpportunityRepo(settings.db_path),
            persist=True,
        )
        result.notification_sent, result.notification_error = await _notify(
            settings,
            fits,
            hints=[],
            verdicts=verdicts,
            open_items=[],
            gate_warning=None,
            retry_note=_retry_note(len(verdicts), len(unevaluated)),
            today=now.date(),
        )
    log.info("orchestrator.retry.done", **asdict(result))
    return result


async def _resolve_deadlines(
    settings: Settings,
    opportunities: list[Opportunity],
    *,
    verdicts: dict[str, GateVerdict],
    today: date,
    repo: OpportunityRepo,
    persist: bool,
) -> DeadlineStats:
    """Fase 4.5: resuelve el plazo de lo que va al correo y lo persiste.

    Envuelta en timeout y en try/except a propósito: el plazo es un dato de
    conveniencia y el aviso no puede depender de que respondan un servidor de
    PDFs o la cascada de modelos. Si esto falla, el correo sale como salía
    antes — con las convocatorias en su bloque «sin confirmar».

    Lo que NO puede hacer un timeout es tirar lo que ya estaba resuelto. Antes
    `resolve_deadlines` acumulaba los resultados en una variable local y solo los
    devolvía al final, así que un corte a los 120 segundos dejaba sin fecha a
    todo el lote —también a las convocatorias resueltas de las primeras—. Por eso
    el diccionario y las estadísticas se crean AQUÍ y se pasan para que se
    rellenen sobre la marcha: al saltar el corte, lo de antes del corte se queda.
    """
    resolved: dict[str, ResolvedDeadline] = {}
    stats = DeadlineStats()
    try:
        async with asyncio.timeout(PHASE_TIMEOUT_SECONDS):
            await resolve_deadlines(
                opportunities,
                settings=settings,
                verdicts=verdicts,
                today=today,
                cascade=build_gate_cascade(settings) if settings.gate_enabled else None,
                sink=resolved,
                stats=stats,
            )
    except Exception as exc:
        log.warning(
            "orchestrator.deadlines.parcial",
            error=str(exc),
            resueltos=len(resolved),
            pendientes=len(opportunities) - len(resolved),
        )

    for opp in opportunities:
        outcome = resolved.get(opp.fingerprint)
        if outcome is None:
            continue
        changed = apply_deadline(opp, outcome, today=today)
        if changed and persist and opp.id is not None:
            await repo.update_deadline(opp.id, resolved=outcome)

    log.info("orchestrator.deadlines.done", **stats.as_dict())
    return stats


async def _classify_and_store(
    opp: Opportunity,
    *,
    repo: OpportunityRepo,
    tracker_state: TrackerStateRepo,
    tracker_entries: list,
    settings: Settings,
    run_started_at: datetime,
) -> None:
    cls = await classify(
        opp,
        tracker_entries=tracker_entries,
        db_path=settings.db_path,
        run_started_at=run_started_at,
    )
    opp.classification_kind = cls.kind
    if cls.tracker_match is not None:
        opp.tracker_name = cls.tracker_match.entry.name
    prev_id = cls.historical_match.candidate_id if cls.historical_match else None

    if cls.kind in {"recurrent", "analogous"}:
        await repo.update_recurrence(
            opp.id,
            is_recurrent=(cls.kind == "recurrent"),
            previous_year_match_id=prev_id,
        )
        opp.is_recurrent = cls.kind == "recurrent"
        opp.previous_year_match_id = prev_id

    if cls.tracker_match is not None:
        await tracker_state.upsert(
            cls.tracker_match.entry.tracker_key,
            opportunity_id=opp.id,
            year=opp.deadline.year if opp.deadline else None,
            notes=cls.reason,
        )
    log.info(
        "orchestrator.classify",
        opp_id=opp.id,
        kind=cls.kind,
        confidence=round(cls.confidence, 3),
    )

    # Sugerencia de memoria base (M8): solo para lo que pasa el gate. No invoca
    # LLM — solo BM25 + lookup. Falla silente si el corpus está vacío.
    if opp.matches_ong_profile:
        try:
            from grant_radar.drafter.base_finder import find_base_document

            base_result = await find_base_document(opp, settings.db_path)
            await repo.update_suggested_base(
                opp.id,
                base_doc_id=base_result.base_doc_id,
                confidence=base_result.confidence,
            )
            opp.suggested_base_doc_id = base_result.base_doc_id
            opp.suggested_base_confidence = base_result.confidence
        except Exception as exc:
            log.warning("orchestrator.base_suggest.error", opp_id=opp.id, error=str(exc))


async def _notify(
    settings: Settings,
    new_opps: list[Opportunity],
    *,
    hints: list[Opportunity],
    verdicts: dict[str, GateVerdict],
    open_items: list[dict[str, Any]],
    gate_warning: str | None,
    today: date,
    retry_note: str | None = None,
) -> tuple[bool, str | None]:
    notif_repo = NotificationRepo(settings.db_path)
    notification_sent = False
    notification_error: str | None = None

    # Se ordena una vez aquí para que el push también lidere con la más urgente:
    # ntfy manda `opportunities[0]` como enlace, y antes ese primero era el que
    # devolviera el crawler.
    new_opps = sorted(
        new_opps, key=lambda o: (o.deadline is None, o.deadline or date.max)
    )

    if settings.smtp_user:
        notifier = build_smtp_notifier_from_settings(settings)
        email_result = await asyncio.to_thread(
            lambda: notifier.send_new_opportunities(
                new_opps,
                verdicts=verdicts,
                hints=hints,
                open_items=open_items,
                gate_warning=gate_warning,
                retry_note=retry_note,
                today=today,
            )
        )
        notification_sent = email_result.success
        notification_error = email_result.error
        if email_result.success:
            metrics().incr("notifications_sent")
        for opp in new_opps:
            await notif_repo.record(
                opportunity_id=opp.id,
                kind="new_opportunity",
                channel="email",
                payload={"title": opp.title, "url": opp.url},
                status="sent" if email_result.success else "failed",
                error_message=email_result.error,
            )

    ntfy = build_ntfy_notifier_from_settings(settings)
    if ntfy is not None and new_opps:
        push_result = await ntfy.notify_new_opportunities(new_opps)
        for opp in new_opps:
            await notif_repo.record(
                opportunity_id=opp.id,
                kind="new_opportunity",
                channel="ntfy",
                payload={"title": opp.title},
                status="sent" if push_result.success else "failed",
                error_message=push_result.error,
            )

    return notification_sent, notification_error
