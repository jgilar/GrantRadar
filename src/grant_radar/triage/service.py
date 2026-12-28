"""Aplicación de decisiones de triaje.

Invariante: **todo** cambio de `opportunities.triaging_status` pasa por
`apply_triage`. Es lo que garantiza que `triage_decisions` sea un historial
completo; un tercer camino que escriba el estado a pelo dejaría huecos silenciosos
en las estadísticas, y un hueco en el historial no se nota hasta que ya no tiene
arreglo.

Con una salvedad honesta: el cambio de estado y la fila de auditoría van en dos
transacciones, así que el historial es completo *salvo que falle la segunda*. Ese
caso no puede quedar mudo — se registra en ERROR (ver `apply_triage`).
"""

from __future__ import annotations

from pathlib import Path

from grant_radar.observability.logging import get_logger
from grant_radar.storage.repos import (
    GateVerdictRepo,
    OpportunityRepo,
    TriageDecisionRepo,
)
from grant_radar.triage.reasons import REASON_SLUGS

log = get_logger(__name__)

MAX_NOTE_CHARS = 500


def normalize_reason(status: str, reason: str | None) -> str | None:
    """Devuelve el motivo que hay que guardar, o None si no procede.

    Descarta en silencio (con aviso al log) los slugs desconocidos y los motivos que
    vienen con un estado que no es 'ignored'. La alternativa —rechazar la petición—
    le rompería la página a la única usuaria del sistema por un fallo de telemetría,
    no de la acción que ella pidió.
    """
    if not reason:
        return None
    if status != "ignored":
        log.warning("triage.reason.ignored_status", status=status, reason=reason)
        return None
    if reason not in REASON_SLUGS:
        log.warning("triage.reason.unknown", reason=reason)
        return None
    return reason


def normalize_note(note: str | None) -> str | None:
    """Recorta el comentario libre. None si queda vacío."""
    if not note:
        return None
    trimmed = note.strip()[:MAX_NOTE_CHARS]
    return trimmed or None


async def apply_triage(
    db_path: Path,
    *,
    opportunity_id: int,
    status: str,
    reason: str | None = None,
    note: str | None = None,
) -> None:
    """Cambia el triaje de una convocatoria y deja constancia de la decisión.

    Guarda el motivo vigente en `opportunities` y añade una fila a
    `triage_decisions` con el veredicto del gate congelado tal y como estaba en
    este momento.
    """
    clean_reason = normalize_reason(status, reason)
    clean_note = normalize_note(note)

    verdict = await GateVerdictRepo(db_path).get(opportunity_id)

    await OpportunityRepo(db_path).update_triage_status(
        opportunity_id, status, reason=clean_reason, note=clean_note
    )
    # El estado va primero y el historial después, en transacciones distintas.
    # El orden es el correcto —la decisión de ella no se puede perder por un
    # fallo de telemetría—, pero significa que si esto revienta, el estado ya
    # cambió y `triage_decisions` se queda con un hueco. Antes ese fallo subía
    # hasta la ruta y le devolvía un 500 por un cambio que SÍ se había
    # guardado; ahora se traga y se grita en el log, que es la única forma de
    # que el hueco no pase inadvertido: el invariante del docstring de este
    # módulo deja de sostenerse en silencio.
    try:
        await TriageDecisionRepo(db_path).record(
            opportunity_id=opportunity_id,
            status=status,
            reason=clean_reason,
            note=clean_note,
            verdict=verdict,
        )
    except Exception as exc:
        log.error(
            "triage.decision.no_registrada",
            opportunity_id=opportunity_id,
            status=status,
            error=str(exc),
        )
    log.info(
        "triage.decided",
        opportunity_id=opportunity_id,
        status=status,
        reason=clean_reason,
        encaje=verdict.encaje_perfil if verdict else None,
    )
