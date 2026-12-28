"""El orden del listado del panel, por cualquiera de sus columnas.

Se ordena aquí y no en SQL porque el encaje vive en la tabla de veredictos y el
plazo tiene sus propias reglas. El orden viaja en la URL como el nombre de la
columna, con un guion delante si va al revés de lo natural: `deadline` pone
primero lo que antes cierra y `-deadline` lo que más tarda.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import suelo_vigente
from grant_radar.gate.schema import GateVerdict

# (grupo, valor). Los grupos no se invierten nunca: es lo que deja al final lo que
# no tiene dato, se ordene en el sentido que se ordene.
SortKey = tuple[int, Any]
_MISSING: Final[SortKey] = (1, 0)


def _text(value: str | None) -> SortKey:
    """Alfabético de verdad: sin tildes, mayúsculas ni signos al principio. Hay
    títulos que empiezan por «: » o por comillas, y salían los primeros."""
    plain = unicodedata.normalize("NFKD", value or "").casefold()
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    plain = re.sub(r"^[\W_]+", "", plain)
    return (0, plain) if plain else _MISSING


def _deadline(opp: Opportunity, today: date) -> SortKey:
    """Lo abierto, luego lo que no tiene fecha y al final lo vencido. Un suelo
    cuenta como abierto lo mismo que en `list_open_undecided`."""
    if opp.deadline is None:
        return _MISSING
    if opp.deadline >= today or (
        opp.deadline_base_estimada and suelo_vigente(opp.deadline, today=today)
    ):
        return 0, opp.deadline.toordinal()
    return 2, -opp.deadline.toordinal()     # lo vencido hace menos, primero


def _kind(opp: Opportunity) -> SortKey:
    """El mismo reparto que pinta la etiqueta de la primera columna."""
    if opp.is_recurrent:
        return 0, 0
    if opp.previous_year_match_id:
        return 0, 1
    return 0, 2 if opp.matches_ong_profile else 3


_STATUS_ORDER: Final = ("pending", "preparing", "presented", "ignored")


def _status(opp: Opportunity) -> SortKey:
    if opp.triaging_status not in _STATUS_ORDER:
        return _MISSING
    return 0, _STATUS_ORDER.index(opp.triaging_status)


@dataclass(frozen=True)
class Column:
    label: str
    hint: str
    key: Callable[[Opportunity, GateVerdict | None, date], SortKey]
    # Sentido del primer clic: lo más nuevo y lo que más encaja van primero.
    descending: bool = False


COLUMNS: Final[dict[str, Column]] = {
    "kind": Column("Tipo", "recurrentes primero", lambda o, v, t: _kind(o)),
    "detected": Column(
        "Detectada", "las más recientes primero",
        lambda o, v, t: (0, o.detected_at), descending=True,
    ),
    "title": Column("Convocatoria", "alfabético", lambda o, v, t: _text(o.title)),
    "organism": Column("Organismo", "alfabético", lambda o, v, t: _text(o.organism)),
    "deadline": Column(
        "Plazo", "lo que antes cierra, primero", lambda o, v, t: _deadline(o, t)
    ),
    "fit": Column(
        "Encaje", "lo que más encaja con el perfil de la ONG, primero",
        lambda o, v, t: (0, v.encaje_perfil) if v else _MISSING, descending=True,
    ),
    "status": Column("Estado", "pendientes primero", lambda o, v, t: _status(o)),
}
DEFAULT_ORDER: Final = "detected"


def normalize_order(order: str) -> str:
    return order if order.removeprefix("-") in COLUMNS else DEFAULT_ORDER


def sort_opportunities(
    opps: list[Opportunity],
    order: str,
    *,
    verdicts: Mapping[int, GateVerdict],
    today: date,
) -> list[Opportunity]:
    """Los empates conservan el orden en que llegan."""
    column = COLUMNS[order.removeprefix("-")]
    descending = column.descending != order.startswith("-")
    groups: dict[int, list[tuple[Any, Opportunity]]] = defaultdict(list)
    for opp in opps:
        verdict = verdicts.get(opp.id) if opp.id is not None else None
        group, value = column.key(opp, verdict, today)
        groups[group].append((value, opp))
    return [
        opp
        for group in sorted(groups)
        for _, opp in sorted(groups[group], key=lambda x: x[0], reverse=descending)
    ]


def column_headers(order: str) -> dict[str, dict[str, str | None]]:
    """Lo que necesita cada cabecera: a dónde lleva el clic y qué flecha pinta."""
    current = order.removeprefix("-")
    headers: dict[str, dict[str, str | None]] = {}
    for key, column in COLUMNS.items():
        active = key == current
        descending = column.descending != order.startswith("-")
        headers[key] = {
            "label": column.label,
            "next": f"-{key}" if order == key else key,
            "arrow": ("▼" if descending else "▲") if active else "↕",
            "aria": ("descending" if descending else "ascending") if active else None,
            "title": "Invertir el orden" if active else f"Ordenar: {column.hint}",
        }
    return headers


__all__ = [
    "COLUMNS",
    "DEFAULT_ORDER",
    "column_headers",
    "normalize_order",
    "sort_opportunities",
]
