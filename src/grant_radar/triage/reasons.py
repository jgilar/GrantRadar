"""Vocabulario cerrado de motivos de descarte.

Cerrado y no texto libre porque el objetivo es agregar: unas pocas categorías que se
puedan contar valen más que cien frases distintas que digan lo mismo. Vive en un
único módulo porque lo consumen el endpoint, las plantillas y el CLI, y tres
copias del vocabulario se desincronizan a la primera.

La `pista` no es documentación: `triage-stats` la imprime cuando un motivo se
concentra en convocatorias que el gate puntuó alto, que es justo cuando hay que
tocar algo. Por eso cada pista nombra el fichero concreto.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DiscardReason:
    """Un motivo de descarte y qué hacer cuando se repite."""

    slug: str
    etiqueta: str
    pista: str


DISCARD_REASONS: tuple[DiscardReason, ...] = (
    DiscardReason(
        slug="tematica_incorrecta",
        etiqueta="No encaja temáticamente",
        pista=(
            "Revisa `themes` y `exclude_keywords` en config/ong_profile.yaml, y el "
            "resumen de perfil que summarize_profile() mete en el prompt del gate."
        ),
    ),
    DiscardReason(
        slug="importe_bajo",
        etiqueta="Importe demasiado bajo",
        pista=(
            "Sube `amounts.min` en config/ong_profile.yaml. Tocar el prompt no sirve: "
            "GateItem no lleva amount_eur, así que el gate nunca ve el importe."
        ),
    ),
    DiscardReason(
        slug="plazo_inviable",
        etiqueta="Plazo inviable",
        pista=(
            "El gate solo sabe si el plazo sigue abierto (`plazo_vigente`), no cuántos "
            "días quedan. Para distinguir 'vigente' de 'da tiempo' hay que pasarle los "
            "días restantes en GateItem."
        ),
    ),
    DiscardReason(
        # Aparte de «inviable»: aquel dice que no da tiempo, este que ya cerró y la
        # convocatoria no debía estar en la lista.
        slug="plazo_vencido",
        etiqueta="Plazo ya vencido",
        pista=(
            "Tenía la fecha mal o no la tenía. Mira de dónde salió en "
            "`deadline_origin` y qué reglas de deadline/rules.py o "
            "deadline/refresh.py deberían haberla encontrado."
        ),
    ),
    DiscardReason(
        slug="requisitos_no_cumplidos",
        etiqueta="No cumplimos los requisitos",
        pista=(
            "Revisa `eligible_entity_types` en config/ong_profile.yaml y el criterio "
            "`elegible_entidades_sin_animo_lucro` del prompt del gate."
        ),
    ),
    DiscardReason(
        slug="ya_conocida",
        etiqueta="Ya la conocíamos",
        pista=(
            "Esto no lo arregla el gate: es deduplicación. Mira el fingerprint del "
            "crawler y los trackers de convocatorias recurrentes."
        ),
    ),
    DiscardReason(
        # Escotilla deliberada: sin ella, un descarte que no encaje en los
        # anteriores se etiquetaría con el menos malo, y ese ruido entra justo en la
        # tabla que se usa para decidir qué tocar. Que «otro» crezca es la señal de
        # que falta una categoría, no un fallo.
        slug="otro",
        etiqueta="Otro (lo explico)",
        pista=(
            "Sin pista automática: lee los comentarios. Si este motivo se repite, es "
            "que falta una categoría en reasons.py."
        ),
    ),
)

REASON_SLUGS: frozenset[str] = frozenset(r.slug for r in DISCARD_REASONS)

#: slug -> etiqueta. Lo usan las plantillas, que no pueden recorrer la tupla para
#: resolver un slug suelto.
REASON_LABELS: dict[str, str] = {r.slug: r.etiqueta for r in DISCARD_REASONS}

_BY_SLUG: dict[str, DiscardReason] = {r.slug: r for r in DISCARD_REASONS}


def reason_by_slug(slug: str | None) -> DiscardReason | None:
    """Motivo correspondiente al slug, o None si no existe.

    Devuelve None en vez de lanzar porque los consumidores leen slugs que ya están
    en la base de datos: un vocabulario que se recorta en el futuro no debe romper
    la lectura de lo que se guardó con el de antes.
    """
    if slug is None:
        return None
    return _BY_SLUG.get(slug)
