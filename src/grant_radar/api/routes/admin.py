"""Endpoints administrativos: trigger manual de discovery, drafter stats, healthchecks."""

from __future__ import annotations

import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from grant_radar.api.deps import get_settings_dep, get_templates_dep
from grant_radar.api.urls import safe_internal_path
from grant_radar.config.settings import Settings
from grant_radar.discovery_status import discovery_tracker

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin")

# Refs vivas a las tareas de fondo para que el GC no las recoja antes de tiempo.
_background_tasks: set[asyncio.Task] = set()


async def _run_discovery(settings: Settings) -> None:
    """Corre `run_once` dejando el resultado en el tracker.

    El turno ya está reservado por quien llama (`try_claim`); aquí solo queda
    liberarlo pase lo que pase: si un fallo dejara `running=True` colgado, el
    botón quedaría inservible hasta reiniciar el contenedor.
    """
    from grant_radar.orchestrator import run_once

    try:
        result = await run_once(settings, only_source=None, notify=True, dry_run=False)
        discovery_tracker().finish_ok(
            discovered=result.discovered,
            new_in_db=result.new_in_db,
            notifiable=result.notifiable,
        )
        log.info(
            "admin.run_discovery.done",
            discovered=result.discovered,
            new_in_db=result.new_in_db,
            notifiable=result.notifiable,
        )
    except Exception as exc:
        discovery_tracker().finish_error(str(exc))
        log.error("admin.run_discovery.error", error=str(exc))


@router.post("/run-discovery")
async def run_discovery_now(
    redirect_to: Annotated[str, Form()] = "/",
    settings: Settings = Depends(get_settings_dep),
):
    """Lanza `run_once` en background y vuelve al listado inmediatamente.

    No devuelve 409 cuando ya hay una búsqueda en marcha: quien pulsa dos veces
    es la usuaria, y un JSON de error crudo en el navegador no le dice nada. El
    panel al que vuelve ya muestra "buscando…", que es la respuesta correcta.
    """
    target = safe_internal_path(redirect_to)

    # Reservar el turno ANTES del create_task: comprobarlo después dejaría pasar
    # dos clics seguidos y duplicaría el gasto de cuota.
    if discovery_tracker().try_claim("manual"):
        task = asyncio.create_task(_run_discovery(settings))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        log.info("admin.run_discovery.start")
    else:
        log.info("admin.run_discovery.already_running")

    return RedirectResponse(url=target, status_code=303)


@router.get("/discovery-status")
async def discovery_status():
    """JSON con el estado de la búsqueda (para curl/scripts)."""
    snap = discovery_tracker().snapshot()
    return {
        "running": snap.running,
        "trigger": snap.trigger,
        "started_at": snap.started_at.isoformat() if snap.started_at else None,
        "finished_at": snap.finished_at.isoformat() if snap.finished_at else None,
        "discovered": snap.discovered,
        "new_in_db": snap.new_in_db,
        "notifiable": snap.notifiable,
        "error": snap.error,
    }


@router.get("/discovery-panel", response_class=HTMLResponse)
async def discovery_panel(request: Request, filter: str = "pending"):
    """Fragmento HTML del botón/estado de búsqueda, para el polling htmx.

    Es el mismo parcial que incluye el listado, así que lo que se ve tras el
    swap es idéntico a lo que se vería recargando la página.
    """
    templates = get_templates_dep(request.app)
    return templates.TemplateResponse(
        request,
        "_discovery_panel.html",
        {"discovery": discovery_tracker().snapshot(), "filter": filter},
    )


@router.get("/drafter-stats", response_class=HTMLResponse)
async def drafter_stats(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
):
    """Vista admin con KPIs del drafter, distribución por SectionLabel y
    top organisms. Bloques unicode para histogramas — sin Chart.js."""
    from grant_radar.drafter.metrics import compute_drafter_metrics
    from grant_radar.storage.db import connect

    metrics = await compute_drafter_metrics(settings.db_path)

    # Últimos 30 draft_runs con join a opp para mostrar título/organismo
    async with connect(settings.db_path) as conn:
        cursor = await conn.execute(
            """
            SELECT r.id, r.opp_id, r.base_doc_id, r.base_doc_confidence,
                   r.status, r.started_at, r.finished_at,
                   r.n_sections_total, r.n_sections_proposed, r.n_sections_kept,
                   r.latency_seconds, r.error,
                   o.title AS opp_title, o.organism AS opp_organism
            FROM draft_runs r
            LEFT JOIN opportunities o ON o.id = r.opp_id
            ORDER BY r.started_at DESC
            LIMIT 30
            """
        )
        recent_runs = [dict(r) for r in await cursor.fetchall()]

    templates = get_templates_dep(request.app)
    return templates.TemplateResponse(
        request,
        "drafter_stats.html",
        {
            "metrics": metrics,
            "recent_runs": recent_runs,
        },
    )
