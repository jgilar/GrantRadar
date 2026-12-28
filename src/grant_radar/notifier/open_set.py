"""Qué convocatorias abiertas entran en el correo, leídas de la base.

El correo se construía solo con lo descubierto en la pasada. Eso lo convertía en
un diario de novedades: servía para enterarse de algo una vez y nunca para saber
qué había encima de la mesa. Tres agujeros, los tres del mismo diseño:

1. Lo descubierto el lunes y todavía abierto el viernes dejaba de mencionarse
   sin que nadie lo retirara.
2. Lo dado de alta a mano no salía jamás — nunca es «nuevo» en una pasada. La
   convocatoria de ACCEDEMOS (Fundación MAPFRE) se registró a mano justamente
   porque el crawler no la encontraba, y se perdió igual por el otro extremo.
3. Corregir una fecha al alza no revivía nada: la convocatoria ya había dejado
   de mencionarse y no había ningún camino que la reintrodujera.

Este módulo es el camino que faltaba: pregunta a la base qué sigue abierto y sin
decidir, en vez de mirar lo que trajo el crawler hoy. No renderiza nada — deja
los dicts aplanados listos para `notifier.ordering` y `notifier.templates`, que
siguen siendo el único camino de render.

El agujero 2 se tapó al principio con «lo que no tiene veredicto entra», y esa
regla era correcta en intención y demasiado ancha en extensión: metía en el
mismo saco al alta a mano —aprobada por una persona— y a lo que el crawler
acaba de traer y el gate aún no ha mirado, que está pendiente. Pendiente no es
aprobado. Quien las separa hoy es `Opportunity.entry_origin`.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import structlog

from grant_radar.gate.prefilter import rejection_reason
from grant_radar.gate.schema import MIN_ENCAJE_DEFAULT, is_relevant
from grant_radar.notifier.smtp import opportunity_to_dict
from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo

log = structlog.get_logger(__name__)

# Aquí NO hay tope de items, y es deliberado. Un «máximo 20 y el resto que se
# vea en el panel» reintroduce el fallo por otra puerta: lo que no cabe deja de
# mencionarse, que es literalmente el problema. La legibilidad se resuelve con
# el escalado de `ordering.group_open` —tarjeta para lo que aprieta, renglón
# para lo holgado—, no escondiendo. El único límite es el `limit` de la
# consulta, que es una guarda de tamaño de query, no un criterio editorial.


async def collect_open_undecided(
    db_path: Path,
    *,
    today: date,
    profile: dict[str, Any],
    exclude_fingerprints: set[str] | None = None,
    dashboard_base_url: str | None = None,
    api_token: str = "",
    min_encaje: float = MIN_ENCAJE_DEFAULT,
) -> list[dict[str, Any]]:
    """Los dicts de la sección «abiertas y sin decidir», listos para plantilla.

    `exclude_fingerprints` son las que ya viajan en el correo como novedad: sin
    esto una convocatoria recién descubierta saldría dos veces en el mismo
    email, arriba como nueva y abajo como abierta.

    `profile` es el perfil ONG vigente, el mismo que recibe el pre-filtro. Se
    pide y no se carga aquí porque quien decide qué perfil rige es quien monta
    la pasada —el orquestador ya lo tiene cargado— y porque leer el YAML dentro
    convertiría una consulta a la base en una lectura de configuración: quien
    llama dejaría de poder contestar con qué criterio se le respondió.

    El corte de relevancia lo pone `gate.schema.is_relevant`, que es
    `is_notifiable` **sin** la comprobación de plazo. Se hace aquí y no en SQL
    para no tener la regla escrita dos veces, y se aplica sin el plazo a
    propósito: el `plazo_vigente` del veredicto es una foto del día en que se
    evaluó, y esta sección necesita la vigencia de hoy, que sale de
    `opportunities.deadline`.

    **No tener veredicto significa dos cosas distintas**, y la sección las
    separa por `entry_origin`:

    - `humano` — lo metió una persona. Entra, y entra SIEMPRE: las altas a mano
      no pasan por el gate (no salen de ningún crawler, así que no entran en el
      flujo de descubrimiento), de modo que exigirles veredicto las dejaría
      fuera para siempre. Ese es el agujero exacto por el que se perdió
      ACCEDEMOS: se registró a mano precisamente porque el crawler no la
      encontraba, y se perdió igual por el otro extremo. Si alguna acabara
      teniendo veredicto —el crawler encuentra la misma URL y cae en el mismo
      fingerprint—, tampoco decide él: la metió una persona, y quien la saca es
      esa persona desde el panel.
    - `crawler` — la trajo el descubrimiento y todavía no se ha evaluado. NO
      entra. Sin veredicto no hay nada que diga que es una convocatoria, y de
      hecho lo que más abunda ahí son portadas de portales, vídeos de YouTube y
      notas de prensa: material que el pre-filtro descarta antes del gate y que
      nunca va a tener veredicto. Su camino normal es entrar el día que el gate
      la apruebe, y ese camino sigue abierto.

    La diferencia entre las dos NO es «tiene fecha puesta a mano»: el
    discriminante es del ALTA, no del plazo. Una convocatoria metida a mano sin
    fecha se quedaría fuera con el criterio del plazo, y una fecha corregida a
    mano en el panel sobre material del crawler entraría sin que nadie la haya
    dado de alta. Por eso `entry_origin` es columna propia (migración 0011) y no
    una lectura de `deadline_origin` ni de `source`.

    Que un crawler sin evaluar no entre NO puede ser mudo: si el gate se cae o
    se queda corto, lo que se retiene aquí es material vivo que nadie está
    mirando. Pero «sin veredicto» tampoco significa una sola cosa, y avisar de
    todo junto es lo que hacía el aviso ilegible:

    - **La tiró el pre-filtro.** Portadas de portales, vídeos, agregadores,
      dominios de otra CCAA, material de años pasados. No esperan nada: se
      descartaron a propósito y no van a tener veredicto nunca. El orquestador
      las guarda igual —persiste TODO lo descubierto, pase o no el pre-filtro—,
      así que en la base se ven idénticas a las que sí esperan. Quien las separa
      es `gate.prefilter.rejection_reason`, que reevalúa las cuatro reglas con
      el criterio de HOY —`profile` incluido—: el día que el perfil se ensanche
      y una de estas empiece a encajar, deja de contarse aquí y pasa a la
      categoría de abajo, que es la que avisa. Van al `log.info` de la pasada,
      contadas por motivo.
    - **Pasó el pre-filtro y sigue sin veredicto.** Esta sí espera: el gate la
      vio y no contestó —se cayó, se quedó sin cuota, no supo parsear— o ni
      siquiera llegó a verla. Es la única que se lleva `log.warning`.

    La separación no es cosmética. Un aviso que salta 93 veces cada día no se
    lee, y el día que la cifra 94 sea una convocatoria de verdad retenida por un
    gate caído, se pierde dentro de las 93 de siempre — que es exactamente el
    descarte silencioso que este aviso venía a impedir. El criterio es que el
    warning pueda subir de 0 a 1 y que eso signifique algo: sobre la copia de
    producción del 19/08/2026 vale 0, y las 93 se van enteras al agregado.
    """
    repo = OpportunityRepo(db_path)
    opportunities = await repo.list_open_undecided(today=today)
    if not opportunities:
        return []

    excluded = exclude_fingerprints or set()
    candidates = [o for o in opportunities if o.fingerprint not in excluded]
    if not candidates:
        return []

    verdict_repo = GateVerdictRepo(db_path)
    verdicts = await verdict_repo.get_many(
        [o.id for o in candidates if o.id is not None]
    )

    items: list[dict[str, Any]] = []
    descartadas = 0
    en_cola_de_gate = 0
    rechazadas: Counter[str] = Counter()
    for opp in candidates:
        verdict = verdicts.get(opp.id) if opp.id is not None else None
        if opp.entry_origin != "humano":
            if verdict is None:
                motivo = rejection_reason(opp, profile, today=today)
                if motivo is None:
                    en_cola_de_gate += 1
                else:
                    rechazadas[motivo] += 1
                continue
            if not is_relevant(verdict, min_encaje=min_encaje):
                descartadas += 1
                continue
        items.append(
            opportunity_to_dict(
                opp,
                verdict,
                dashboard_base_url=dashboard_base_url,
                api_token=api_token,
                today=today,
            )
        )

    # El agregado del pre-filtro viaja en el evento de la pasada y no en uno
    # propio: es una cifra de contexto, se mira cuando ya estás leyendo el run, y
    # un evento aparte solo añadiría otra línea diaria que tampoco se lee.
    log.info(
        "notifier.open_set.collected",
        abiertas=len(items),
        descartadas_por_encaje=descartadas,
        rechazadas_por_prefiltro=sum(rechazadas.values()),
        por_motivo=dict(rechazadas.most_common()),
        en_cola_de_gate=en_cola_de_gate,
        excluidas_por_nuevas=len(opportunities) - len(candidates),
    )
    if en_cola_de_gate:
        log.warning(
            "notifier.open_set.en_cola_de_gate",
            n=en_cola_de_gate,
            detalle=(
                "abiertas y sin decidir que pasaron el pre-filtro y siguen sin "
                "veredicto del gate: nadie las está mirando"
            ),
        )
    return items


__all__ = ["collect_open_undecided"]
