"""Lo que sigue abierto y ningún modelo ha llegado a mirar.

Una noche con el gate caído deja convocatorias guardadas sin veredicto, y el
rastreador no las vuelve a traer porque salta lo ya visto. El 27/12/2026 había 38
así. Esta selección es la vía de vuelta: la usan el run de la noche, el reintento
de la mañana y `reevaluate --solo-pendientes`.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from grant_radar.crawler.base import Opportunity
from grant_radar.gate.schema import GateVerdict
from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo


async def load_pending(
    db_path: Path, *, today: date, limit: int | None = None
) -> tuple[list[Opportunity], dict[int, GateVerdict]]:
    """Las pendientes y, por id, el veredicto que tuvieran.

    Es la consulta de la sección «abiertas» del correo menos lo que ya miró un
    modelo y lo que dio de alta una persona. El único veredicto previo posible es
    el `determinista`, que hasta el 27/12/2026 se guardaba con el gate caído.

    Falta pasarles el pre-filtro y repoblar su registro, que no se guarda en la
    base: eso lo hace quien llama.
    """
    # Se miran todas las abiertas y el tope va al final. La consulta pone las más
    # antiguas las últimas, así que cortarla ahí las dejaba pendientes sin remedio.
    opportunities = await OpportunityRepo(db_path).list_open_undecided(
        today=today, limit=-1
    )
    verdicts = await GateVerdictRepo(db_path).get_many(
        [o.id for o in opportunities if o.id is not None]
    )
    previous = {i: v for i, v in verdicts.items() if v.origen == "determinista"}
    pending = [
        o for o in opportunities
        if o.entry_origin != "humano" and (o.id not in verdicts or o.id in previous)
    ][:limit]
    return pending, {o.id: previous[o.id] for o in pending if o.id in previous}


__all__ = ["load_pending"]
