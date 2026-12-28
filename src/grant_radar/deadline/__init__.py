"""Resolución del plazo de presentación de una convocatoria.

Existe porque el registro BDNS deja `fechaFinSolicitud` vacía en buena parte de
lo autonómico: esas convocatorias cuentan el plazo desde su publicación en el
diario oficial («15 días hábiles desde el DOCM»), así que la fecha no está en
ningún campo estructurado, sino en el texto de las bases. En la pasada del
2026-08-10 eso eran 24 de 28 avisos sin plazo, imposibles de priorizar.

El paquete separa a propósito lo puro de lo que toca red:

- `model`  — el contrato (`ResolvedDeadline`) y la precedencia entre orígenes.
- `rules`  — catálogo de patrones en español y aritmética de plazos. **Es el
             único sitio del sistema que construye un `date` a partir de texto.**
- `llm`    — respaldo sobre la cascada gratuita cuando el regex no ve nada. El
             modelo señala el párrafo; la fecha la sigue calculando `rules`.
- `resolver` — orquesta las fuentes y decide cuál gana.
"""

from __future__ import annotations

from grant_radar.deadline.model import (
    DEDUCED_ORIGINS,
    ORIGIN_LABELS,
    ORIGIN_PRECEDENCE,
    UNKNOWN,
    DeadlineOrigin,
    ResolvedDeadline,
    Urgency,
    better,
    days_left,
    urgency_of,
)

__all__ = [
    "DEDUCED_ORIGINS",
    "ORIGIN_LABELS",
    "ORIGIN_PRECEDENCE",
    "UNKNOWN",
    "DeadlineOrigin",
    "ResolvedDeadline",
    "Urgency",
    "better",
    "days_left",
    "urgency_of",
]
