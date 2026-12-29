"""Agrupación y orden de las convocatorias en el correo.

Nace de un fallo concreto del aviso del 2026-08-10: 28 convocatorias, 24 sin
fecha límite, todas con el mismo aspecto y en el orden en que las devolvieron
los crawlers. Una que vencía al día siguiente iba enterrada en la posición 17.

Un aviso así miente por omisión dos veces: no distingue lo urgente de lo
holgado, y no distingue «no hay plazo» de «el plazo lo hemos deducido nosotros».
Aquí se arreglan las dos cosas, y a propósito **sin filtrar nada**: agrupar y
ordenar no puede hacer desaparecer una convocatoria del correo.

Módulo puro: recibe los dicts ya aplanados por `smtp._opportunity_to_dict` y no
sabe nada de SMTP ni de plantillas.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from grant_radar.deadline.model import (
    Urgency,
    days_left,
    suelo_vigente,
    urgency_of,
)

# Etiqueta corta que encabeza cada tarjeta. Lleva el número de días porque es lo
# único que se lee de un vistazo en el móvil.
URGENCY_EMOJI: Final[dict[Urgency, str]] = {
    "hoy": "🔴",
    "urgente": "🔴",
    "proximo": "🟠",
    "holgado": "🟢",
    "desconocido": "⚪",
    "vencido": "⚫",
}


def _format_es(value: date, *, with_year: bool = True) -> str:
    return value.strftime("%d/%m/%Y" if with_year else "%d/%m")


def urgency_label(
    deadline: date | None, *, today: date, es_suelo: bool = False
) -> str:
    """Texto del badge de urgencia.

    Con `es_suelo` cambia la frase entera, no un matiz. La fecha de un suelo se
    contó desde el alta en el registro y el plazo cuenta desde la publicación,
    que va después: lo único cierto es que la convocatoria NO cierra antes de
    esa fecha. «Cierra el 11/08» es falso en esos casos y «quedan 3 días»
    también — el que quedan es el mínimo. Se dice «a partir del», que es
    exactamente lo que sabemos, y «sin confirmar», que es lo que hay que hacer
    con ello.

    No lleva cuenta de días a propósito: un «quedan al menos 3 días» invita a
    dejarlo para el final, y el número que haría falta para decidir —cuántos
    quedan de verdad— no lo tenemos.
    """
    urgency = urgency_of(deadline, today=today)
    emoji = URGENCY_EMOJI[urgency]
    if deadline is None:
        return f"{emoji} Plazo sin confirmar"
    remaining = days_left(deadline, today=today)
    assert remaining is not None

    if es_suelo:
        # El emoji sigue siendo el del tramo: un suelo que cae dentro de la
        # semana sigue apretando más que uno de dentro de dos meses, y el
        # escalado visual de la sección se apoya en eso. El vencido pasa a ⚪
        # (desconocido) porque ⚫ dice «esto ya está», que es justo lo que no
        # sabemos.
        if urgency == "vencido":
            emoji = URGENCY_EMOJI["desconocido"]
        return f"{emoji} Cierra a partir del {_format_es(deadline)} — sin confirmar"

    if urgency == "vencido":
        return f"{emoji} Plazo vencido el {_format_es(deadline)}"
    if urgency == "hoy":
        return f"{emoji} CIERRA HOY"
    if urgency == "urgente":
        dias = "1 día" if remaining == 1 else f"{remaining} días"
        return f"{emoji} Quedan {dias} — cierra el {_format_es(deadline, with_year=False)}"
    if urgency == "proximo":
        return f"{emoji} Quedan {remaining} días — cierra el {_format_es(deadline)}"
    return f"{emoji} Hasta el {_format_es(deadline)}"


# Cabecera del bloque sin fecha. Explica el porqué en vez de dejar un hueco:
# quien lo recibe tiene que saber que «sin plazo» no significa «sin prisa».
SIN_PLAZO_NOTE: Final[str] = (
    "No consta fecha de cierre. Muchas convocatorias autonómicas cuentan el "
    "plazo desde su publicación en el diario oficial, así que conviene abrir "
    "las bases antes de descartarlas."
)

VENCIDAS_NOTE: Final[str] = (
    "El plazo que hemos deducido ya habría pasado. La deducción puede estar "
    "mal, así que se listan igualmente por si conviene comprobarlas."
)


@dataclass(frozen=True)
class EmailGroups:
    """Las tres secciones del correo, ya ordenadas."""

    con_plazo: list[dict[str, Any]]
    sin_plazo: list[dict[str, Any]]
    vencidas: list[dict[str, Any]]

    @property
    def inminentes(self) -> list[dict[str, Any]]:
        """Las que cierran en 7 días o menos, como en `OpenGroups`."""
        return [o for o in self.con_plazo if o.get("urgency") in ("hoy", "urgente")]

    @property
    def total(self) -> int:
        return len(self.con_plazo) + len(self.sin_plazo) + len(self.vencidas)


def _deadline_of(item: dict[str, Any]) -> date | None:
    raw = item.get("deadline")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _es_suelo(item: dict[str, Any]) -> bool:
    """¿La fecha de este item es un límite inferior en vez de un cierre?

    Lo pone `smtp._opportunity_to_dict` desde la columna, y por eso se lee con
    `.get()`: los dicts que fabrica un test a mano no lo traen, y un item sin la
    clave es exactamente lo que era antes de que esto existiera — una fecha
    normal.
    """
    return bool(item.get("deadline_es_suelo"))


def _orden_de(item: dict[str, Any], *, today: date) -> tuple[date, int]:
    """Por qué fecha se ordena este item, y qué desempata a igualdad.

    La clave responde «¿cuándo es lo ANTES que esto puede cerrar?», que es la
    pregunta que ordena una lista de la que hay que decidir qué mirar hoy.

    Para un suelo esa fecha es la suya, con un tope por abajo en `today`: un
    suelo que ya pasó no puede cerrar antes de hoy —o ya cerró, y entonces no
    hay orden que valga— así que dejarlo con su fecha original lo mandaría al
    principio de todo por delante de lo que cierra hoy de verdad, ordenado por
    lo lejos que queda el pasado.

    El segundo elemento desempata a favor de lo FIRME. A igual fecha, una que
    cierra seguro merece el sitio de arriba antes que una que quizá ni siga
    abierta: la primera se pierde si no se mira hoy, y de la segunda no se sabe.
    """
    fecha = _deadline_of(item)
    if fecha is None:
        return date.max, 1
    if _es_suelo(item):
        return max(fecha, today), 1
    return fecha, 0


def group_opportunities(
    items: list[dict[str, Any]], *, today: date
) -> EmailGroups:
    """Reparte en los tres bloques y ordena cada uno.

    Con plazo va por urgencia ascendente, que es el único orden que sirve para
    decidir a qué ponerse hoy. Sin plazo va por encaje, porque sin fecha lo
    único con lo que priorizar es cuánto encaja con la ONG.
    """
    con_plazo: list[dict[str, Any]] = []
    sin_plazo: list[dict[str, Any]] = []
    vencidas: list[dict[str, Any]] = []

    for item in items:
        deadline = _deadline_of(item)
        if deadline is None:
            sin_plazo.append(item)
        elif deadline < today and not _es_suelo(item):
            # El suelo NO cae aquí aunque su fecha haya pasado. «Plazo
            # aparentemente vencido» es un bloque de descarte —va al final del
            # correo, con la nota de que la deducción puede estar mal— y una
            # fecha que solo dice «no antes de» no ha vencido nada. Se queda en
            # `con_plazo`, donde su etiqueta dice «cierra a partir del».
            vencidas.append(item)
        else:
            con_plazo.append(item)

    con_plazo.sort(
        key=lambda o: (*_orden_de(o, today=today), -float(o.get("encaje_valor") or 0.0))
    )
    sin_plazo.sort(
        key=lambda o: (-float(o.get("encaje_valor") or 0.0), str(o.get("title") or ""))
    )
    vencidas.sort(key=lambda o: _deadline_of(o) or date.min, reverse=True)

    return EmailGroups(con_plazo=con_plazo, sin_plazo=sin_plazo, vencidas=vencidas)


# --- Sección recurrente: lo abierto y sin decidir --------------------------

# Encabezados del bloque sin fecha. La cabecera dice literalmente que no lo
# sabemos, en vez de esconderlo tras un eufemismo tipo «plazo por confirmar»:
# son las que más ojo humano necesitan precisamente porque el sistema no supo
# fecharlas, y quien lee el correo tiene que poder distinguir «no corre prisa»
# de «no tenemos ni idea».
ABIERTAS_SIN_FECHA_TITLE: Final[str] = "No sabemos cuándo cierra"
ABIERTAS_SIN_FECHA_NOTE: Final[str] = (
    "No hemos conseguido fecha de cierre para estas. No están ordenadas por "
    "urgencia porque no sabemos cuál es: van por encaje con el perfil. Abrir "
    "las bases es la única forma de saber si queda plazo."
)

ABIERTAS_NOTE: Final[str] = (
    "Siguen abiertas y sin decidir. Dejan de aparecer en cuanto las marques "
    "como «en proceso» o «descartada» en el panel."
)

# Encabezados del bloque de suelos rebasados. La cabecera dice lo que es —que
# no lo sabemos— en vez de «vencidas», que sería mentira, y en vez de meterlas
# entre las abiertas normales, que sería la otra mentira.
ABIERTAS_SUELO_TITLE: Final[str] = "Puede que sigan abiertas"
ABIERTAS_SUELO_NOTE: Final[str] = (
    "La fecha que teníamos para estas no es su cierre: se contó desde el alta "
    "en el registro BDNS, que va días ANTES de la publicación oficial desde la "
    "que corre el plazo de verdad. Es un suelo, no una fecha — cierran a partir "
    "de ese día, así que puede que sigan abiertas. En lo medido la publicación "
    "llega unos seis días después del alta. Merece la pena abrir las bases "
    "antes de darlas por perdidas."
)


@dataclass(frozen=True)
class OpenGroups:
    """La sección de abiertas, repartida por cuánto aprieta el cierre.

    Son cuatro listas y no una porque el correo tiene que **escalar**: una que
    vence en tres días y otra que vence en dos meses no pueden ocupar el mismo
    renglón. La plantilla pinta cada tramo con un peso distinto —tarjeta
    completa, línea con fecha, renglón mínimo— y así una sección de treinta
    convocatorias se lee de un vistazo en vez de ser treinta renglones iguales.

    El reparto es por tramo de urgencia, no por posición: lo que decide el peso
    visual es cuánto queda, no cuántas haya delante.
    """

    inminentes: list[dict[str, Any]]   # ≤7 días: tarjeta completa
    proximas: list[dict[str, Any]]     # 8-21 días: línea con fecha y encaje
    holgadas: list[dict[str, Any]]     # >21 días: renglón mínimo
    sin_fecha: list[dict[str, Any]]    # bloque propio
    # Suelos ya rebasados: la fecha pasó, pero era un límite inferior, así que
    # la convocatoria puede seguir abierta. Bloque propio y no repartidas entre
    # los tramos porque no tienen tramo — «quedan N días» es justo lo que no se
    # sabe— y desde luego no fuera, que es de donde vienen.
    suelo_rebasado: list[dict[str, Any]]

    @property
    def con_fecha(self) -> int:
        return len(self.inminentes) + len(self.proximas) + len(self.holgadas)

    @property
    def total(self) -> int:
        return self.con_fecha + len(self.sin_fecha) + len(self.suelo_rebasado)


def group_open(items: list[dict[str, Any]], *, today: date) -> OpenGroups:
    """Reparte la sección de abiertas en los cuatro tramos.

    Recibe solo lo que sigue abierto: quien filtra por vigencia y por decisión
    es `repos.list_open_undecided`, contra la base y no contra el veredicto del
    gate. Si aun así llega algo vencido no se pinta —esta sección responde a
    «qué sigue abierto», y una vencida no lo está—; no desaparece del sistema,
    simplemente no es de lo que habla este bloque.

    **Un SUELO rebasado no es una vencida.** Ese `continue` de arriba era el
    último sitio donde se perdían: la consulta puede traerlas —y desde la
    migración 0012 las trae— y aquí se caían igual, porque `urgency_of` mira la
    fecha y la fecha ya pasó. Pero esa fecha se contó desde el alta en el
    registro, que va antes de la publicación desde la que corre el plazo: lo
    único que dice es que la convocatoria no cierra ANTES. Van a su bloque.

    Dentro de cada tramo manda la fecha, y el encaje solo desempata. En el
    bloque sin fecha manda el encaje, que es lo único con lo que se puede
    priorizar cuando no hay plazo — mismo criterio que en `group_opportunities`.
    """
    inminentes: list[dict[str, Any]] = []
    proximas: list[dict[str, Any]] = []
    holgadas: list[dict[str, Any]] = []
    sin_fecha: list[dict[str, Any]] = []
    suelo_rebasado: list[dict[str, Any]] = []

    for item in items:
        deadline = _deadline_of(item)
        urgency = urgency_of(deadline, today=today)
        if urgency == "desconocido":
            sin_fecha.append(item)
        elif urgency == "vencido":
            # Solo el suelo se salva, y solo mientras siga dentro del margen.
            # Pasado eso se comporta como siempre: se cae de la sección. La
            # comprobación se repite aquí aunque la consulta ya filtre porque
            # esta función también la llaman `cli.reevaluate` y los tests con
            # listas hechas a mano, y un bloque que dice «puede que siga
            # abierta» sobre algo de hace medio año no dice nada.
            if _es_suelo(item) and suelo_vigente(deadline, today=today):
                suelo_rebasado.append(item)
        elif urgency in ("hoy", "urgente"):
            inminentes.append(item)
        elif urgency == "proximo":
            proximas.append(item)
        else:
            holgadas.append(item)

    def por_fecha(bucket: list[dict[str, Any]]) -> None:
        bucket.sort(
            key=lambda o: (
                *_orden_de(o, today=today),
                -float(o.get("encaje_valor") or 0.0),
            )
        )

    por_fecha(inminentes)
    por_fecha(proximas)
    por_fecha(holgadas)
    # Los suelos rebasados van del más reciente al más antiguo: cuanto menos
    # tiempo lleva pasada la fecha, más probable es que siga abierta.
    suelo_rebasado.sort(
        key=lambda o: (
            _deadline_of(o) or date.min,
            -float(o.get("encaje_valor") or 0.0),
        ),
        reverse=True,
    )
    sin_fecha.sort(
        key=lambda o: (-float(o.get("encaje_valor") or 0.0), str(o.get("title") or ""))
    )

    return OpenGroups(
        inminentes=inminentes,
        proximas=proximas,
        holgadas=holgadas,
        sin_fecha=sin_fecha,
        suelo_rebasado=suelo_rebasado,
    )


SUBJECT_NEW: Final[str] = "[GrantRadar] {n} nueva(s) convocatoria(s) detectada(s)"
SUBJECT_NEW_URGENT: Final[str] = (
    "[GrantRadar] ⏰ {u} cierra(n) {cuando} — {n} convocatoria(s) nueva(s)"
)
SUBJECT_NEW_MIXED: Final[str] = (
    "[GrantRadar] {n} nueva(s): {c} con plazo, {s} sin confirmar"
)
# Cuando hay vencidas hay que nombrarlas: `total` las incluye, así que sin este
# tercer sumando salía «19 nueva(s): 2 con plazo, 16 sin confirmar» y las
# cuentas no cuadraban a la vista.
SUBJECT_NEW_MIXED_VENCIDAS: Final[str] = (
    "[GrantRadar] {n} nueva(s): {c} con plazo, {s} sin confirmar, {v} vencida(s)"
)


def _primer_cierre(inminentes: list[dict[str, Any]]) -> tuple[int, str]:
    """Cuántas cierran el primer día, y cuándo es, para el asunto.

    El recuento es solo de ese día y las demás de la semana van aparte. Hasta el
    29/12/2026 se contaban juntas, y dos que cerraban al día siguiente con otras
    cuatro a lo largo de la semana salían como «6 cierran en 1 día».
    """
    dias = min(int(o["days_left"]) for o in inminentes)
    primeras = sum(1 for o in inminentes if o["days_left"] == dias)
    cuando = "hoy" if dias == 0 else "en 1 día" if dias == 1 else f"en {dias} días"
    if resto := len(inminentes) - primeras:
        cuando += f" y {resto} más esta semana"
    return primeras, cuando


def subject_for(groups: EmailGroups) -> str:
    """Asunto que dice lo que hay que saber sin abrir el correo.

    Con el caso real del 2026-08-10 habría salido «⏰ 1 cierra en 1 día — 28
    convocatorias nuevas» en vez de un recuento plano.
    """
    total = groups.total
    if groups.inminentes:
        primeras, cuando = _primer_cierre(groups.inminentes)
        return SUBJECT_NEW_URGENT.format(u=primeras, cuando=cuando, n=total)
    if groups.con_plazo and groups.sin_plazo:
        if groups.vencidas:
            return SUBJECT_NEW_MIXED_VENCIDAS.format(
                n=total,
                c=len(groups.con_plazo),
                s=len(groups.sin_plazo),
                v=len(groups.vencidas),
            )
        return SUBJECT_NEW_MIXED.format(
            n=total, c=len(groups.con_plazo), s=len(groups.sin_plazo)
        )
    return SUBJECT_NEW.format(n=total)


# Asuntos del correo que sale sin novedades. Antes ese correo no existía —sin
# convocatorias nuevas no se enviaba nada—, y por eso una abierta podía pasarse
# semanas sin que nadie la mencionara. Ahora sale igual, y el asunto tiene que
# decir que no hay nada nuevo para que no se lea como un aviso repetido.
SUBJECT_OPEN_ONLY: Final[str] = (
    "[GrantRadar] Sin novedades — {n} abierta(s) sin decidir"
)
SUBJECT_OPEN_ONLY_URGENT: Final[str] = (
    "[GrantRadar] ⏰ {u} abierta(s) cierra(n) {cuando} — sin novedades hoy"
)


# El segundo correo de la mañana lleva el asunto de siempre más esto. Sin ello,
# dos correos el mismo día con «3 nueva(s)» parecen un envío repetido.
SUBJECT_RETRY_SUFFIX: Final[str] = " · repaso de la mañana"


def subject_for_open_only(groups: OpenGroups) -> str:
    """Asunto del correo de solo recordatorio.

    Si algo cierra dentro de una semana lo dice el asunto, aunque no haya nada
    nuevo: el caso que hay que cubrir es justamente el de la convocatoria que
    lleva días descubierta y vence pasado mañana.
    """
    if groups.inminentes:
        primeras, cuando = _primer_cierre(groups.inminentes)
        return SUBJECT_OPEN_ONLY_URGENT.format(u=primeras, cuando=cuando)
    return SUBJECT_OPEN_ONLY.format(n=groups.total)


__all__ = [
    "ABIERTAS_NOTE",
    "ABIERTAS_SIN_FECHA_NOTE",
    "ABIERTAS_SIN_FECHA_TITLE",
    "SIN_PLAZO_NOTE",
    "SUBJECT_NEW",
    "SUBJECT_NEW_MIXED",
    "SUBJECT_NEW_MIXED_VENCIDAS",
    "SUBJECT_NEW_URGENT",
    "SUBJECT_OPEN_ONLY",
    "SUBJECT_OPEN_ONLY_URGENT",
    "SUBJECT_RETRY_SUFFIX",
    "URGENCY_EMOJI",
    "VENCIDAS_NOTE",
    "EmailGroups",
    "OpenGroups",
    "group_open",
    "group_opportunities",
    "subject_for",
    "subject_for_open_only",
    "urgency_label",
]
