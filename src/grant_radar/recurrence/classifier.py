"""Clasificador de recurrencia: decide si una opportunity es recurrente o nueva.

Algoritmo (en orden, primer match gana):
1. Match contra tracker ACTIVO (enabled) con score >= 0.5   → recurrente.
2. Match contra WATCHER (enabled: false — línea histórica dormida)
   con score >= 0.5                          → "convocatoria antigua reactivada"
                                               (NO recurrente: visibilidad plena,
                                               la línea revive tras años parada).
3. Match contra histórico SQLite (mismo organismo + título similar)
   con similitud >= HIGH_CONFIDENCE_THRESHOLD                 → recurrente.
4. Match contra histórico con similitud entre TITLE_SIMILARITY_THRESHOLD
   y HIGH_CONFIDENCE_THRESHOLD                               → análoga (no recurrente,
                                                                pero la dashboard
                                                                puede sugerirla).
5. Sin match                                                → nueva.

Devuelve un `Classification` con campos legibles para que la dashboard pueda
mostrar la razón a la usuaria.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import structlog

from grant_radar.crawler.base import Opportunity
from grant_radar.recurrence.matcher import (
    HIGH_CONFIDENCE_THRESHOLD,
    HistoricalMatch,
    find_similar_in_history,
)
from grant_radar.tracker.heuristics import TrackerEntry, TrackerMatch
from grant_radar.tracker.recurring import best_match

log = structlog.get_logger(__name__)

TRACKER_MIN_SCORE = 0.5

ClassificationKind = Literal["recurrent", "reactivated", "analogous", "new"]


@dataclass
class Classification:
    kind: ClassificationKind
    confidence: float
    reason: str
    tracker_match: TrackerMatch | None = None
    historical_match: HistoricalMatch | None = None


async def classify(
    opp: Opportunity,
    *,
    tracker_entries: list[TrackerEntry],
    db_path: Path,
    run_started_at: datetime | None = None,
) -> Classification:
    """Clasifica una opportunity como recurrente / reactivada / análoga / nueva.

    `run_started_at` acota el histórico a lo detectado ANTES de este run: sin
    ese corte, las opportunities del propio run se matchean entre sí.
    """
    # 1. Trackers activos (líneas que se presentan año tras año).
    tm = best_match(opp, [e for e in tracker_entries if e.enabled])
    if tm is not None and tm.score >= TRACKER_MIN_SCORE:
        return Classification(
            kind="recurrent",
            confidence=tm.score,
            reason=(
                f"Matchea tracker '{tm.entry.tracker_key}' "
                f"(organism: {', '.join(tm.matched_organism_keywords)}; "
                f"keywords: {', '.join(tm.matched_title_keywords)})"
            ),
            tracker_match=tm,
        )

    # 2. Watchers (enabled: false): línea histórica dormida que reaparece.
    #    No se marca recurrente — merece atención humana con visibilidad plena.
    wm = best_match(opp, [e for e in tracker_entries if not e.enabled])
    if wm is not None and wm.score >= TRACKER_MIN_SCORE:
        return Classification(
            kind="reactivated",
            confidence=wm.score,
            reason=(
                f"Convocatoria antigua reactivada: '{wm.entry.name}' "
                f"(watcher '{wm.entry.tracker_key}'; {wm.entry.notes or 'sin notas'})"
            ),
            tracker_match=wm,
        )

    # 3-4. Histórico SQLite (excluyendo lo detectado en este mismo run)
    hm = await find_similar_in_history(opp, db_path, detected_before=run_started_at)
    if hm is not None:
        if hm.similarity >= HIGH_CONFIDENCE_THRESHOLD:
            return Classification(
                kind="recurrent",
                confidence=hm.similarity,
                reason=(
                    f"Similar a opportunity #{hm.candidate_id} "
                    f"({hm.candidate_year or '?'}): similitud {hm.similarity:.2f}"
                ),
                historical_match=hm,
            )
        return Classification(
            kind="analogous",
            confidence=hm.similarity,
            reason=(
                f"Análoga a opportunity #{hm.candidate_id} "
                f"({hm.candidate_year or '?'}): similitud {hm.similarity:.2f}"
            ),
            historical_match=hm,
        )

    # 5. Nueva
    return Classification(
        kind="new",
        confidence=0.0,
        reason="Sin match contra tracker.yaml ni histórico SQLite",
    )
