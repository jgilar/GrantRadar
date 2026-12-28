"""Contrato del plazo resuelto y regla de precedencia entre orígenes.

Sin marca de origen no se puede hacer lo que pide el caso: un plazo que consta
en el registro oficial y otro que ha deducido un modelo leyendo un PDF no valen
lo mismo, y presentarlos igual en el correo es mentir por omisión. Por eso el
plazo no viaja como `date` suelto sino acompañado de de dónde salió, con cuánta
confianza y con la cita que lo justifica.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final, Literal

DeadlineOrigin = Literal[
    "humano",          # confirmado o corregido en el panel
    "registro",        # `fechaFinSolicitud` del registro BDNS
    "registro_texto",  # el plazo que el convocante redacta en `textFin`
    "texto",           # fecha explícita leída en el texto de las bases
    "derivado",        # calculada de un plazo relativo ("15 días hábiles desde…")
    "llm",             # localizada por el modelo y re-derivada por `rules`
    "desconocido",
]

# `humano` gana al registro a propósito: solo lo escribe el botón del panel, y
# quien lo pulsa acaba de abrir las bases. El registro llega a estar vacío o
# desactualizado — es justamente el problema que originó todo esto.
#
# `registro_texto` va por encima de `texto` porque responde a QUIÉN lo escribió,
# no a lo bien redactado que esté: es la casilla «plazo» del formulario BDNS,
# rellenada por el organismo convocante. `texto` es un párrafo que hemos
# localizado nosotros en un PDF de 90.000 caracteres e interpretado con regex.
# Tenerlos al mismo nivel dejaba ganar a nuestra interpretación sobre el dato
# del convocante: la auditoría de agosto de 2026 pilló así un periodo de
# ejecución (2027-06-30) sustituyendo al plazo real (2026-07-20) en la BDNS
# 917195, y un plazo de resolución (2026-12-21) sustituyendo al real
# (2026-07-03) en la 913259.
#
# Los valores son contiguos y arrancan en 0 pero NO son un contrato: lo único
# que importa es el orden relativo. Añadir un origen en medio renumera los de
# arriba, y hay dos sitios que replican esta tabla y hay que mover a la vez —
# `gate.batch._plazo_for_gate` y el `CASE` de `storage.repos`. Los `IN` de ese
# mismo módulo ya no cuentan: se generan desde `DEDUCED_ORIGINS`.
ORIGIN_PRECEDENCE: Final[dict[DeadlineOrigin, int]] = {
    "humano": 6,
    "registro": 5,
    "registro_texto": 4,
    "texto": 3,
    "derivado": 2,
    "llm": 1,
    "desconocido": 0,
}

# Lo que se pinta bajo la fecha en el correo y en el panel. Se redacta desde la
# perspectiva de quien lo lee: lo que necesita saber es si puede fiarse.
ORIGIN_LABELS: Final[dict[DeadlineOrigin, str]] = {
    "humano": "Confirmada a mano en el panel",
    "registro": "Fecha del registro BDNS",
    # Cubre las dos formas que llegan por `textFin`: la fecha escrita entera y
    # el plazo relativo que calculamos nosotros. Por eso habla del PLAZO, que es
    # lo que publica el registro en ambos casos, y no de la fecha.
    "registro_texto": "Plazo publicado en el registro BDNS — verifica en las bases",
    "texto": "Leída en el texto de las bases",
    "derivado": "Estimada a partir del plazo publicado — verifica en las bases",
    "llm": "Deducida por el evaluador automático — sin confirmar",
    "desconocido": "No consta plazo en el registro ni en las bases",
}

# Orígenes que hay que enseñar con reservas y que un automatismo puede retirar.
# Está aquí y no repetido en cada consumidor porque ya iba por tres sitios —
# `ResolvedDeadline.is_deduced`, el panel y el `IN` de `repos.clear_deadline`— y
# al añadir `registro_texto` habría hecho falta acertar en los tres.
DEDUCED_ORIGINS: Final[frozenset[DeadlineOrigin]] = frozenset(
    {"registro_texto", "texto", "derivado", "llm"}
)

# Techo de confianza del respaldo LLM. Aunque pase todas las guardas de
# `deadline.llm`, nunca compite con una fecha leída directamente del documento.
MAX_LLM_CONFIDENCE: Final[float] = 0.7


@dataclass(frozen=True)
class ResolvedDeadline:
    """Un plazo con su procedencia. Inmutable: se reemplaza, no se parchea."""

    fecha: date | None
    origen: DeadlineOrigin
    confianza: float
    evidencia: str = ""
    fuente_url: str | None = None
    # ¿La fecha la hemos CALCULADO contando desde un ancla, o la escribió
    # alguien tal cual? No es lo mismo que el origen y por eso va aparte:
    # `registro_texto` llega de las dos formas, y la diferencia decide dos
    # cosas distintas de las que el origen ya no puede responder — si la
    # búsqueda de la publicación todavía puede afinar la fecha, y si citar esa
    # publicación en la evidencia es cierto o es atribuirle algo que no hizo.
    calculada: bool = False
    # ¿El ancla desde la que se contó era una ESTIMACIÓN? Es la marca que
    # convierte la fecha en un SUELO en vez de en un cierre — ver `es_suelo`.
    # Va aparte de `calculada` porque son dos preguntas distintas: `calculada`
    # dice si hubo aritmética, y esto dice si el punto de partida de esa
    # aritmética es firme. Una fecha contada desde el anuncio del diario
    # oficial es `calculada=True, base_estimada=False` y cierra el día que dice.
    base_estimada: bool = False

    @property
    def is_known(self) -> bool:
        return self.fecha is not None and self.origen != "desconocido"

    @property
    def rank(self) -> int:
        return ORIGIN_PRECEDENCE[self.origen]

    @property
    def is_deduced(self) -> bool:
        """¿Hay que enseñarla con reservas? Todo lo que no sea registro ni
        confirmación humana lo es."""
        return self.origen in DEDUCED_ORIGINS

    @property
    def es_suelo(self) -> bool:
        """¿Esta fecha es un LÍMITE INFERIOR en vez de una respuesta?

        Lo es cuando se ha contado desde un ancla estimada, que en la práctica
        siempre es el alta en el registro BDNS. El art. 20.8 de la Ley 38/2003
        obliga a registrar la convocatoria ANTES de publicar su extracto en el
        diario oficial, y los plazos cuentan desde la PUBLICACIÓN: contar desde
        el alta da una fecha que va por delante de la real. Es decir, la
        convocatoria cierra COMO PRONTO ese día, nunca antes.

        La dirección del error es la que hace que esto importe. Un suelo no
        puede cerrar nada: presentarlo como cierre es dar por perdida una
        convocatoria que sigue abierta, y ese error no se recupera. La medición
        de la brecha y cuánto tiempo aguanta un suelo están en
        `MARGEN_SUELO_DIAS`.
        """
        return self.base_estimada and self.fecha is not None


UNKNOWN: Final[ResolvedDeadline] = ResolvedDeadline(
    fecha=None, origen="desconocido", confianza=0.0
)


def better(
    current: ResolvedDeadline | None,
    candidate: ResolvedDeadline,
    *,
    today: date | None = None,
) -> ResolvedDeadline:
    """Elige entre lo que ya se sabía y lo recién resuelto.

    El orden de los criterios es load-bearing: **primero la procedencia, luego
    la confianza, y solo al final la vigencia**. Que una fecha esté vencida es
    información, no un defecto — si el registro dice que el plazo cerró el 3 de
    julio, cerró el 3 de julio— así que la vigencia NO puede arbitrar entre dos
    fuentes distintas. Solo desempata cuando la procedencia y la confianza ya
    han empatado, es decir entre dos lecturas de la misma calidad.

    A igualdad de origen y confianza gana la fecha MÁS TEMPRANA, pero solo entre
    fechas VIVAS: una futura le gana siempre a una pasada. La asimetría —avisar
    antes de tiempo se recupera abriendo las bases, avisar tarde no— vale entre
    dos plazos posibles; aplicada a una fecha ya vencida hace lo contrario de lo
    que pretende, porque manda la convocatoria al bloque de vencidas del final
    del correo, que es donde no mira nadie.

    Ese desempate es correcto y hay que conservarlo, pero es también el que dio
    2026-12-21 (un plazo de RESOLUCIÓN leído del PDF, vivo) por encima de
    2026-07-03 (el plazo real del registro, vencido) en la BDNS 913259: los dos
    salían `derivado` con 0.75, así que la procedencia no llegaba a arbitrar y
    la vigencia decidía sola. La arregla `registro_texto`, que le devuelve a la
    procedencia la capacidad de distinguirlos; no tocar este orden.

    Sin `today` no se penaliza el pasado: es el comportamiento que necesita el
    `diff_engine`, que compara ediciones de años anteriores.
    """
    if current is None or not current.is_known:
        return candidate if candidate.is_known else (current or UNKNOWN)
    if not candidate.is_known:
        return current

    if candidate.rank != current.rank:
        return candidate if candidate.rank > current.rank else current
    if candidate.confianza != current.confianza:
        return candidate if candidate.confianza > current.confianza else current

    assert candidate.fecha is not None and current.fecha is not None
    if today is not None:
        candidate_vencida = candidate.fecha < today
        current_vencida = current.fecha < today
        if candidate_vencida != current_vencida:
            return current if candidate_vencida else candidate
    return candidate if candidate.fecha < current.fecha else current


def days_left(deadline: date | None, *, today: date) -> int | None:
    """Días naturales hasta el cierre. Negativo si ya pasó."""
    if deadline is None:
        return None
    return (deadline - today).days


# Cuánto aguanta abierta una convocatoria cuyo cierre es un SUELO, contado a
# partir de esa fecha suelo. No es una corazonada: sale de medir la brecha que
# el suelo deja abierta.
#
# LA MEDICIÓN (17/08/2026, sobre datos propios y del registro)
# ===========================================================
# El sesgo tiene una sola causa —el ancla es el alta en BDNS y el plazo cuenta
# desde la publicación en el diario— así que se puede medir directamente. Se
# cruzaron las 4.675 disposiciones archivadas del DOCM (`docm_sumario`,
# del 18/02/2026 al 17/08/2026) con el `fechaRecepcion` del registro BDNS. El cruce es
# por CÓDIGO BDNS, que el boletín cita en cada extracto («Extracto BDNS
# (Identif.): 900123»): es una clave exacta, no un parecido de textos, así que
# la medición no arrastra el error del matcher de `deadline.archive`.
#
# 296 códigos cruzados, 296 con alta conocida, CERO publicaciones anteriores al
# alta — el art. 20.8 se cumple sin excepción en lo medido. De esos, 268 tienen
# el alta DENTRO de la ventana archivada; los 28 restantes se descartan porque
# su publicación original cae fuera del archivo y lo que se mediría es el borde
# de la ventana, no la brecha.
#
#   brecha del ANCLA (alta BDNS → publicación DOCM), n=268 días naturales:
#     mín 2 · p50 6 · p75 6 · p90 7 · p95 7 · p99 16 · máx 23 · media 5,74
#     el 85,8 % está en 6 días o menos; el 95,5 %, en 7 o menos.
#
# Pero lo que hay que cubrir no es la brecha del ancla sino el desplazamiento
# del CIERRE, y no son el mismo número: con un plazo en días hábiles, mover el
# ancla seis días naturales cae en otro punto de la semana y puede mover el
# vencimiento siete u ocho. Se simuló con la aritmética real de `deadline.rules`
# sobre los seis plazos que aparecen en las convocatorias afectadas (10/15/20
# días hábiles, 15/30 naturales, 1 mes) por las 268 brechas y por cada día del
# periodo archivado como ancla — 291.048 combinaciones:
#
#   desplazamiento del CIERRE, n=291.048 días naturales:
#     p50 6 · p90 7 · p95 9 · p99 16 · MÁX 28
#
# 28 es el PEOR CASO medido, y por eso es el margen. Cubre el 100 % de lo
# observado. Se elige el máximo y no un percentil porque la asimetría del caso
# lo pide: pasarse de margen deja una convocatoria de más en la lista, marcada
# como sin confirmar, y la usuaria la descarta de un clic; quedarse corto la
# borra sin que nadie lo vea.
#
# LO QUE NO CUBRE, dicho aquí para que no se lea como más de lo que es: lo
# medido es el DOCM, y la mitad de las convocatorias afectadas se publican en un
# boletín provincial (BOP), del que no hay archivo. La restricción legal es la
# misma —registrar antes de publicar— y el cruce de las cuatro auditadas a mano
# el 17/08/2026 dio brechas del mismo orden, pero el número sale del DOCM y ahí
# se queda hasta que haya archivo del BOP.
MARGEN_SUELO_DIAS: Final[int] = 28


def suelo_vigente(
    deadline: date | None, *, today: date, margen: int = MARGEN_SUELO_DIAS
) -> bool:
    """¿Un cierre que es SUELO todavía puede tener la convocatoria abierta?

    Solo tiene sentido preguntárselo a una fecha marcada como suelo
    (`ResolvedDeadline.es_suelo`). Devuelve True mientras no haya pasado el
    margen medido, y a partir de ahí False: un suelo no puede mantener algo
    abierto para siempre, porque entonces nunca se cerraría nada y la lista de
    abiertas dejaría de significar nada.
    """
    if deadline is None:
        return False
    return today <= deadline + timedelta(days=margen)


Urgency = Literal["vencido", "hoy", "urgente", "proximo", "holgado", "desconocido"]

URGENT_DAYS: Final[int] = 7
SOON_DAYS: Final[int] = 21


def urgency_of(deadline: date | None, *, today: date) -> Urgency:
    """Franja de urgencia con la que el correo ordena y colorea.

    El corte de 7 días sale del incidente que motivó todo esto: en la pasada
    del 2026-08-10 una convocatoria que vencía al día siguiente iba enterrada
    entre otras 27 sin ninguna marca.
    """
    remaining = days_left(deadline, today=today)
    if remaining is None:
        return "desconocido"
    if remaining < 0:
        return "vencido"
    if remaining == 0:
        return "hoy"
    if remaining <= URGENT_DAYS:
        return "urgente"
    if remaining <= SOON_DAYS:
        return "proximo"
    return "holgado"


__all__ = [
    "DEDUCED_ORIGINS",
    "MARGEN_SUELO_DIAS",
    "MAX_LLM_CONFIDENCE",
    "ORIGIN_LABELS",
    "ORIGIN_PRECEDENCE",
    "SOON_DAYS",
    "UNKNOWN",
    "URGENT_DAYS",
    "DeadlineOrigin",
    "ResolvedDeadline",
    "Urgency",
    "better",
    "days_left",
    "suelo_vigente",
    "urgency_of",
]
