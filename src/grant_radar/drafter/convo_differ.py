"""Carga las dos convocatorias (año actual + año anterior) y delega el diff
en `diff_engine.change_summary`.

Razón: el dashboard ya usa `summarize_changes()` directamente, pero el drafter
necesita una abstracción que falle silenciosa cuando faltan los PDFs (caso
"opp con previous_year_match_id pero sin convocatoria descargada todavía") y
devuelva un `ConvocatoriaDiff` vacío para no bloquear la generación.
"""

from __future__ import annotations

from pathlib import Path

import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.extractor import get_convocatoria_text
from grant_radar.diff_engine.change_summary import (
    ConvocatoriaDiff,
    summarize_changes,
)

log = structlog.get_logger(__name__)


async def diff_convocatorias_for_opp(
    opp: Opportunity, db_path: Path
) -> ConvocatoriaDiff:
    """Devuelve el diff entre la convocatoria de la opp actual y la de su
    `previous_year_match_id`. Si falta cualquiera de las dos, devuelve un
    `ConvocatoriaDiff` vacío (`has_changes=False`).
    """
    if opp.id is None or opp.previous_year_match_id is None:
        log.debug(
            "drafter.convo_differ.no_previous",
            opp_id=opp.id,
            previous_year_match_id=opp.previous_year_match_id,
        )
        return ConvocatoriaDiff()

    new_pair = await get_convocatoria_text(opp.id, db_path)
    old_pair = await get_convocatoria_text(opp.previous_year_match_id, db_path)
    if new_pair is None or old_pair is None:
        log.info(
            "drafter.convo_differ.missing_pdf",
            opp_id=opp.id,
            new_pdf_present=new_pair is not None,
            old_pdf_present=old_pair is not None,
        )
        return ConvocatoriaDiff()

    return summarize_changes(old_pair[1], new_pair[1])
