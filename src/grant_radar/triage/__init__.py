"""Triaje humano: motivos de descarte, registro de decisiones y estadísticas.

El panel ya guardaba *qué* decidía la usuaria; este paquete guarda *por qué*, que
es lo que permite afinar el perfil de la ONG y el prompt del gate con datos en vez
de a ojo.
"""

from grant_radar.triage.reasons import (
    DISCARD_REASONS,
    REASON_LABELS,
    REASON_SLUGS,
    DiscardReason,
    reason_by_slug,
)

__all__ = [
    "DISCARD_REASONS",
    "REASON_LABELS",
    "REASON_SLUGS",
    "DiscardReason",
    "reason_by_slug",
]
