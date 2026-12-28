"""Rutas de la dashboard relacionadas con starter docs."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

from grant_radar.api.deps import get_settings_dep
from grant_radar.config.settings import Settings
from grant_radar.storage.repos import StarterDocRepo

router = APIRouter()

_DOCX_MEDIA = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


@router.get("/starters/{starter_id}/download")
async def starter_download(
    starter_id: int,
    settings: Settings = Depends(get_settings_dep),
):
    repo = StarterDocRepo(settings.db_path)
    row = await repo.get_by_id(starter_id)
    if row is None:
        raise HTTPException(status_code=404, detail="starter no existe")
    docx_path = Path(row["docx_path"])
    if not docx_path.exists():
        raise HTTPException(status_code=410, detail="DOCX ya no existe en disco")
    return FileResponse(
        path=docx_path,
        filename=docx_path.name,
        media_type=_DOCX_MEDIA,
    )


@router.post("/starters/{starter_id}/mark")
async def starter_mark(
    starter_id: int,
    status: Annotated[str, Form()],
    settings: Settings = Depends(get_settings_dep),
):
    if status not in ("ready", "presented", "discarded"):
        raise HTTPException(status_code=400, detail="estado inválido")
    repo = StarterDocRepo(settings.db_path)
    row = await repo.get_by_id(starter_id)
    if row is None:
        raise HTTPException(status_code=404, detail="starter no existe")
    await repo.update_status(starter_id, status)
    return RedirectResponse(
        url=f"/opportunities/{row['opportunity_id']}",
        status_code=303,
    )
