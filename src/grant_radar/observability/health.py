"""Endpoint de healthcheck minimalista (M1).

En M5 se enriquece con pingue a qdrant/llama-server etc., pero por ahora basta
con verificar que la app responde y la DB es accesible.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aiosqlite
from fastapi import FastAPI

from grant_radar.observability.metrics import metrics


def build_health_app(db_path: Path) -> FastAPI:
    app = FastAPI(title="GrantRadar health", version="0.1.0")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        db_ok = False
        try:
            async with aiosqlite.connect(db_path) as conn:
                await conn.execute("SELECT 1")
                db_ok = True
        except Exception:
            db_ok = False

        snap = metrics().snapshot()
        return {
            "status": "ok" if db_ok else "degraded",
            "db": db_ok,
            "uptime_started_at": snap.started_at.isoformat(),
            "last_run_at": snap.last_run_at.isoformat() if snap.last_run_at else None,
        }

    @app.get("/metrics")
    async def get_metrics() -> dict[str, Any]:
        snap = metrics().snapshot()
        return {
            "opportunities_discovered": snap.opportunities_discovered,
            "opportunities_filtered": snap.opportunities_filtered,
            "opportunities_stored": snap.opportunities_stored,
            "notifications_sent": snap.notifications_sent,
            "crawler_errors": snap.crawler_errors,
            "last_run_at": snap.last_run_at.isoformat() if snap.last_run_at else None,
            "started_at": snap.started_at.isoformat(),
        }

    return app
