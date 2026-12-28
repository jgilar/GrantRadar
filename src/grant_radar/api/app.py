"""FastAPI app principal de GrantRadar.

Encapsula:
- Auth middleware (token único).
- Jinja2 templates en `api/templates`.
- Healthcheck enriquecido (DB + corpus + scheduler).
- Rutas de la dashboard (opportunities, starters).
- Scheduler APScheduler arrancando/parando en el lifespan.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import structlog
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates

from grant_radar.api.auth import TokenAuthMiddleware
from grant_radar.api.routes.admin import router as admin_router
from grant_radar.api.routes.login import router as login_router
from grant_radar.api.routes.opportunities import router as opportunities_router
from grant_radar.api.routes.starters import router as starters_router
from grant_radar.config.settings import Settings, get_settings
from grant_radar.observability.metrics import metrics

log = structlog.get_logger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def build_app(settings: Settings | None = None, *, enable_scheduler: bool = False) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Scheduler opcional. En tests dejamos enable_scheduler=False.
        scheduler = None
        if enable_scheduler:
            from grant_radar.scheduler.jobs import build_scheduler

            scheduler = build_scheduler(settings)
            scheduler.start()
            log.info("api.scheduler.started")
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)
                log.info("api.scheduler.stopped")

    app = FastAPI(title="GrantRadar", version="0.5.0", lifespan=lifespan)

    app.state.settings = settings
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    # Auth siempre montada. Publicar el panel (GRANT_DASHBOARD_BASE_URL) obliga a
    # tener contraseña; en local sin publicar sigue abierto para desarrollo.
    app.add_middleware(
        TokenAuthMiddleware,
        expected_token=settings.api_token,
        published=bool(getattr(settings, "dashboard_base_url", "").strip()),
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        db_ok = False
        n_opportunities = 0
        n_corpus_docs = 0
        n_starters = 0
        try:
            async with aiosqlite.connect(settings.db_path) as conn:
                conn.row_factory = aiosqlite.Row
                cursor = await conn.execute("SELECT COUNT(*) AS c FROM opportunities")
                n_opportunities = (await cursor.fetchone())["c"]
                cursor = await conn.execute("SELECT COUNT(*) AS c FROM corpus_documents")
                n_corpus_docs = (await cursor.fetchone())["c"]
                cursor = await conn.execute("SELECT COUNT(*) AS c FROM starter_docs")
                n_starters = (await cursor.fetchone())["c"]
                db_ok = True
        except Exception:
            db_ok = False

        snap = metrics().snapshot()
        scheduler_running = bool(getattr(app.state, "scheduler", None) and app.state.scheduler.running)

        last_run_age_hours = None
        stale = False
        if snap.last_run_at:
            delta = datetime.now(UTC) - snap.last_run_at
            last_run_age_hours = round(delta.total_seconds() / 3600, 2)
            stale = delta > timedelta(hours=25)

        return {
            "status": "ok" if (db_ok and not stale) else "degraded",
            "db": db_ok,
            "stale": stale,
            "n_opportunities": n_opportunities,
            "n_corpus_documents": n_corpus_docs,
            "n_starter_docs": n_starters,
            "scheduler_running": scheduler_running,
            "uptime_started_at": snap.started_at.isoformat(),
            "last_run_at": snap.last_run_at.isoformat() if snap.last_run_at else None,
            "last_run_age_hours": last_run_age_hours,
        }

    @app.get("/metrics")
    async def get_metrics() -> dict[str, Any]:
        snap = metrics().snapshot()
        from grant_radar.drafter.metrics import compute_drafter_metrics
        drafter_block = await compute_drafter_metrics(settings.db_path)
        return {
            "opportunities_discovered": snap.opportunities_discovered,
            "opportunities_filtered": snap.opportunities_filtered,
            "opportunities_stored": snap.opportunities_stored,
            "notifications_sent": snap.notifications_sent,
            "crawler_errors": snap.crawler_errors,
            "last_run_at": snap.last_run_at.isoformat() if snap.last_run_at else None,
            "started_at": snap.started_at.isoformat(),
            "drafter": drafter_block,
        }

    app.include_router(login_router)
    app.include_router(opportunities_router)
    app.include_router(starters_router)
    app.include_router(admin_router)

    return app
