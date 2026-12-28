"""Evaluador único (gate) de oportunidades.

Sustituye al filtro de keywords como decisor de qué se notifica. Tres piezas:

- `schema`: el contrato `GateVerdict` — el MISMO que consumirá el intake del
  drafter (M8).
- `prefilter`: descartes deterministas y baratos (dominios, frescura, CCAA
  ajenas, keywords) para que al LLM lleguen ≤100 items/día.
- `batch`: el gate LLM propiamente dicho, SIEMPRE en lotes.
"""

from __future__ import annotations

from grant_radar.gate.schema import (
    GateVerdict,
    TipoPagina,
    is_hint,
    is_notifiable,
    is_relevant,
)

__all__ = ["GateVerdict", "TipoPagina", "is_hint", "is_notifiable", "is_relevant"]
