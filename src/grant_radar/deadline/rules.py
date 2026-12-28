"""Catálogo de patrones de plazo en español y aritmética administrativa.

**Este módulo es el único del sistema que construye un `date` a partir de
texto.** El respaldo LLM no devuelve fechas: devuelve un puntero a un párrafo
que se vuelve a parsear aquí. Mientras esa regla se respete, una fecha
alucinada no tiene camino hasta el correo (ver `deadline.llm`).

Dos cosas justifican el tamaño del catálogo:

1. El lenguaje administrativo dice lo mismo de seis maneras («finalizará el»,
   «hasta el», «fecha límite:», «último día»), y cada convocatoria elige una.
2. Buena parte de lo autonómico NO da fecha: da un plazo relativo («quince días
   hábiles a contar desde el día siguiente al de la publicación en el DOCM»).
   Esa es exactamente la familia que dejaba 24 de 28 avisos sin plazo.

Y una advertencia sobre las guardas negativas: son la mitad del valor de este
módulo. Un PDF de convocatoria está lleno de fechas que NO son el plazo —la de
la resolución, la del boletín, la del periodo de ejecución del proyecto— y sin
ellas el catálogo produce más ruido que señal.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Final, Literal

import holidays
from dateutil.relativedelta import relativedelta  # type: ignore[import-untyped]

from grant_radar.deadline.model import UNKNOWN, ResolvedDeadline

MESES: Final[dict[str, int]] = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}

# El BOE y el DOCM escriben las cantidades con letra tan a menudo como con
# dígitos («será de quince días hábiles»), así que sin esto se pierde la mitad.
NUMERALES: Final[dict[str, int]] = {
    "un": 1, "uno": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11,
    "doce": 12, "trece": 13, "catorce": 14, "quince": 15, "dieciseis": 16,
    "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20,
    "veinticinco": 25, "treinta": 30, "cuarenta": 40, "cincuenta": 50,
    "sesenta": 60, "setenta": 70, "ochenta": 80, "noventa": 90,
}

# Decenas y unidades para los compuestos («cuarenta y cinco»). Sin ellos el
# catálogo leía «cuarenta y cinco días hábiles» como CINCO: al no poder casar
# «cuarenta» con la unidad, el barrido seguía hasta «cinco» y se quedaba con ese.
# El error va hacia el lado recuperable —una fecha más temprana solo adelanta el
# aviso— pero sigue siendo una cantidad que el documento no dice.
_DECENAS: Final[str] = (
    "veinte|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa"
)
_UNIDADES: Final[str] = "uno|una|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve"

# Subdivisión ISO 3166-2 de Castilla-La Mancha en el catálogo `holidays`.
_CLM_SUBDIV: Final[str] = "CM"

Unidad = Literal["dias_habiles", "dias_naturales", "meses"]

# Ventana de texto que se barre.
#
# Estuvo en 20.000 caracteres con el argumento de que «el preámbulo y los
# primeros artículos son donde vive el plazo». Medido sobre los documentos
# reales que hay cacheados, es falso: la Orden ISM/810/2023 tiene 95.029
# caracteres y su «b) Plazo de presentación: …» está en el 20.792 —se perdía por
# 792—; la Orden 189/2024 del DOCM tiene 113.538 y la primera mención útil está
# en el 22.081; el RD 188/2025 tiene 140.332. El índice y el preámbulo de un BOE
# se comen los primeros 20K ellos solos. Sobre 460.000 caracteres de texto bien
# extraído, el catálogo devolvía CERO candidatos.
#
# El barrido es regex sobre texto plano: 250.000 caracteres cuestan unas
# décimas de segundo, que es un precio irrelevante frente a perder la
# convocatoria. El tope se conserva solo como cota ante un documento
# patológico. Si barrer más texto mete ruido, lo que hay que endurecer son las
# guardas negativas, no cegar la búsqueda.
DEFAULT_WINDOW: Final[int] = 250_000

# Cuánto contexto anterior se mira para decidir si una fecha es el plazo o es
# otra cosa. Suficiente para coger la frase, corto para no cruzar de párrafo.
GUARD_WINDOW: Final[int] = 70


@dataclass(frozen=True)
class DeadlineCandidate:
    """Un plazo encontrado en el texto, antes de elegir entre varios.

    En los relativos `fecha` llega a None: no se puede calcular sin saber desde
    cuándo cuenta, y esa fecha base la aporta el llamante.
    """

    fecha: date | None
    origen: Literal["texto", "derivado"]
    confianza: float
    evidencia: str
    cantidad: int | None = None
    unidad: Unidad | None = None
    # ¿Dice el texto DESDE CUÁNDO cuenta («a contar desde el día siguiente al de
    # la publicación»)? Sin ancla el plazo consta, pero la fecha de arranque la
    # ponemos nosotros.
    anclado: bool = False


# --- Normalización --------------------------------------------------------

def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def normalize(text: str) -> str:
    """Minúsculas, sin tildes y con espacios colapsados.

    Se usa tanto aquí como en la guarda de anclaje de `deadline.llm`: el modelo
    reescribe espacios y acentos al citar, y comparar en crudo lo rechazaría
    todo.
    """
    return re.sub(r"\s+", " ", _strip_accents(text).lower()).strip()


# --- Parseo de fechas sueltas ---------------------------------------------

_FECHA_LIT_RE = re.compile(
    r"^(?P<d>\d{1,2})\s+de\s+(?P<m>[a-záéíóúñ]+)(?:\s+del?\s+(?P<y>\d{4}))?$",
    re.IGNORECASE,
)
_FECHA_NUM_RE = re.compile(r"^(?P<d>\d{1,2})[/.-](?P<m>\d{1,2})[/.-](?P<y>\d{2,4})$")

# Alternación embebible en los patrones de más abajo. Sin grupos de captura:
# cada patrón la envuelve en su propio `(?P<fecha>...)`.
_FECHA = (
    r"(?:\d{1,2}\s+de\s+[a-záéíóúñ]+(?:\s+del?\s+\d{4})?"
    r"|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})"
)

# Margen para decidir que una fecha sin año es del año que viene. Una
# convocatoria publicada en enero puede referirse a un plazo de diciembre
# anterior, así que no basta con «¿ya pasó?».
_PAST_TOLERANCE_DAYS: Final[int] = 30


def parse_spanish_date(
    fragment: str, *, today: date, assume_future: bool = True
) -> date | None:
    """Convierte «30 de septiembre de 2026» o «30/09/2026» en `date`.

    El año es opcional a propósito: «hasta el 30 de septiembre» es redacción
    corriente. `assume_future` distingue los dos usos — un plazo sin año apunta
    al futuro, una fecha de publicación sin año apunta al pasado.
    """
    text = fragment.strip()

    numeric = _FECHA_NUM_RE.match(text)
    if numeric is not None:
        year = int(numeric.group("y"))
        if year < 100:
            year += 2000
        return _safe_date(year, int(numeric.group("m")), int(numeric.group("d")))

    literal = _FECHA_LIT_RE.match(text)
    if literal is None:
        return None
    month = MESES.get(_strip_accents(literal.group("m")).lower())
    if month is None:
        return None
    day = int(literal.group("d"))

    raw_year = literal.group("y")
    if raw_year is not None:
        return _safe_date(int(raw_year), month, day)

    candidate = _safe_date(today.year, month, day)
    if candidate is None:
        return None
    if assume_future and candidate < today - timedelta(days=_PAST_TOLERANCE_DAYS):
        return _safe_date(today.year + 1, month, day)
    if not assume_future and candidate > today:
        return _safe_date(today.year - 1, month, day)
    return candidate


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


_API_DATE_FORMATS: Final[tuple[str, ...]] = (
    "%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S",
)


def parse_api_date(value: str | None) -> date | None:
    """Fechas tal y como las devuelve el API de BDNS.

    Vive aquí y no en el crawler porque la resolución de plazos también lee del
    `registry`, y dos parseadores del mismo formato acabarían divergiendo.
    """
    if not value:
        return None
    for fmt in _API_DATE_FORMATS:
        try:
            return datetime.strptime(value[:19], fmt).date()
        except ValueError:
            continue
    return None


# --- Guardas negativas ----------------------------------------------------

# «Resolución de 05/08/2026, de la Consejería…» o «publicada en el DOCM de 8 de
# agosto». Es el falso positivo número uno: toda convocatoria lleva la fecha de
# su propia disposición, y sin esta guarda se toma por el plazo.
_PUBLICATION_CONTEXT_RE = re.compile(
    r"publicad[oa]s?|publicaci[óo]n|resoluci[óo]n\s+de|orden\s+de|decreto\s+de"
    r"|de\s+fecha|b\.?o\.?e\.?\s*n[úu]m|docm\s*n[úu]m|bolet[íi]n\s+oficial"
    r"|diario\s+oficial|firmad[oa]",
    re.IGNORECASE,
)

# Rescata los casos donde publicación y plazo van en la misma frase: «el plazo
# empieza el día siguiente a la publicación y termina el 30 de septiembre».
#
# Las formas de «presentar» van ENUMERADAS, no como prefijo `present`. Ese
# prefijo matcheaba «la presente orden», «el presente convenio», «la presente
# disposición» — boilerplate que lleva encima toda disposición administrativa—,
# y hacía dos daños a la vez: sumaba el `_CONTEXT_BONUS` a texto que no habla de
# plazos, y anulaba la guarda de publicación de `_is_rejected_context`, que solo
# dispara cuando NO hay contexto de plazo. Con «presente» en la ventana no
# disparaba nunca, así que «la presente orden producirá efectos hasta el 20 de
# agosto de 2026» salía como plazo `texto` con 0.92 —rango suficiente para que
# el resolver ni bajase el PDF— y el correo la presentaba como «Leída en el
# texto de las bases». Una fecha inventada con la etiqueta más fiable que hay
# por debajo del registro.
#
# «presente» y «presentes» quedan fuera a propósito: el subjuntivo útil («las
# solicitudes que se presenten») ya entra por `solicitud`.
_PLAZO_CONTEXT_RE = re.compile(
    r"plazo|solicitud|instancia"
    r"|\bpresenta(?:ci[óo]n|rse|r[áa]n|r[áa]|r|n|d[oa]s?)?\b"
    r"|\bpresenten\b",
    re.IGNORECASE,
)

# Fechas del proyecto, no de la solicitud. Se cuelan mucho en las bases porque
# el periodo subvencionable se describe junto a los requisitos.
_EXECUTION_CONTEXT_RE = re.compile(
    # Las formas VERBALES van con la nominal desde que los epígrafes numerados
    # se reconocen (ver `_SECTION_HEADING_RE`). El epígrafe «10.3. El plazo
    # estipulado para justificar la subvención será hasta el 31 de Octubre de
    # 2026» (opp 82, real) dice el concepto en verbo, no en sustantivo. Antes ese
    # rechazo salía de rebote —la frase de al lado hablaba de «actividades
    # subvencionadas» y caía dentro de la ventana—, que es una guarda por
    # casualidad: en cuanto el apartado se acota bien, desaparece.
    #
    # No es ensanchar el vocabulario, es la misma palabra conjugada: `justificar`
    # sin `justificación` deja el concepto a medias. Medido sobre los 19
    # documentos del barrido, el único plazo que cambia es el de la opp 82, y
    # cambia para dejar de inventarse una fecha de justificación.
    r"justific(?:aci[óo]n|ar|ando|ativ[oa]s?)|ejecuci[óo]n|per[íi]odo\s+subvencionable"
    r"|periodo\s+subvencionable|gastos|devengad|facturas?"
    r"|realizaci[óo]n\s+de\s+(?:la\s+)?actividad"
    # «El plazo de ejecución de las actuaciones subvencionadas comprenderá desde
    # el 1 de enero de 2025 hasta el 31 de diciembre de 2026». Es un rango de
    # ejecución, y sin esto E3 se quedaba con el 31 de diciembre y lo presentaba
    # como plazo de solicitud — el falso positivo más caro que hay, porque una
    # fecha holgada y falsa entierra la convocatoria en el bloque de «sin prisa».
    r"|(?:actuaciones?|actividades?|proyectos?|inversiones?)\s+subvencionad"
    r"|subvencionad[oa]s?\s+comprender"
    # «dentro de la anualidad correspondiente, entendiendo por tal el intervalo
    # comprendido desde el 1 de enero hasta el 31 de diciembre de 2027» y «el
    # convenio extenderá su vigencia hasta el…». Las dos describen el periodo
    # del proyecto, no el de la solicitud.
    #
    # `vigencia` sí, `vigente` NO: «conforme a la normativa vigente» es
    # boilerplate que acompaña a cualquier cosa, incluido un plazo bueno, y
    # ponerlo aquí sería cambiar un falso positivo por un falso negativo.
    # «no será necesario aportar nueva certificación si la aportada en la
    # solicitud de concesión no ha rebasado el plazo de seis meses de validez»
    # (Orden ISM/810/2023 real, 140K caracteres): la caducidad de un certificado
    # no es el cierre de nada.
    r"|anualidad|vigencia|validez|prorrogable",
    re.IGNORECASE,
)

# El plazo NO está en este documento: está delegado en la convocatoria, y aquí
# solo consta un suelo. «Las solicitudes se presentarán en el plazo que se
# determine en la correspondiente convocatoria, que será como mínimo de cinco
# días» (Orden 189/2024 del DOCM, real) habla de presentación de solicitudes
# —así que ninguna de las otras guardas la toca— y sin embargo tomarla por el
# plazo da una fecha que no ha fijado nadie. Es justo lo que hacen las BASES
# REGULADORAS, que son los documentos que se estaban bajando por error.
_DELEGATED_TERM_RE = re.compile(
    r"como\s+m[íi]nimo"
    # «El plazo […] no pudiendo ser inferior a diez ni superior a treinta días
    # hábiles, contados a partir del día siguiente al de la publicación del
    # extracto de la correspondiente convocatoria» (Orden ISM/810/2023, real):
    # eso es una HORQUILLA que acota lo que podrá decir la convocatoria, no un
    # plazo. Quedarse con el extremo superior inventa un mes entero.
    r"|no\s+(?:podr[áa]\s+ser|pudiendo\s+ser|ser[áa])\s+inferior\s+a"
    r"|ni\s+superior\s+a"
    r"|(?:que\s+)?se\s+(?:determine|determinar[áa]|establezca|establecer[áa]|fije|fijar[áa])"
    r"\s+en\s+(?:la\s+|el\s+)?(?:correspondiente\s+|respectiva\s+)?(?:convocatoria|resoluci[óo]n)",
    re.IGNORECASE,
)

# --- De qué apartado cuelga una fecha -------------------------------------
#
# Lo que delata a una fecha de ejecución no es lo que tiene pegado delante: es
# el EPÍGRAFE del que cuelga («CUARTA.- PLAZO DE EJECUCIÓN»). Y la distancia
# hasta él no es fija — depende de lo larga que sea la frase—, así que una
# ventana de N caracteres siempre se queda corta en algún documento y larga en
# otro: corta deja pasar el falso positivo, larga se traga el apartado anterior
# entero y tumba plazos buenos.
#
# Por eso se busca el epígrafe y se mira SU TÍTULO, no un trozo de texto a
# ciegas. «CUARTA.- PLAZO DE EJECUCIÓN» y «Quinto. Solicitud, forma de
# presentación y plazo» se distinguen solos, esté la fecha a 100 caracteres o a
# 600.
_ORDINALES: Final[str] = (
    r"primer[oa]|segund[oa]|tercer[oa]|cuart[oa]|quint[oa]|sext[oa]"
    r"|s[ée]ptim[oa]|octav[oa]|noven[oa]|d[ée]cim[oa]|und[ée]cim[oa]"
    r"|duod[ée]cim[oa]|decimo[a-záéíóú]+|vig[ée]sim[oa][a-záéíóú]*"
)

# El `(?:^|[\n.])` es lo que separa un epígrafe de una remisión: «CUARTA.- …»
# abre línea o frase, mientras que «lo previsto en el resuelvo tercero» va en
# mitad de una, y ese no es el apartado del que cuelga la fecha.
#
# Ese anclaje basta MIENTRAS el ordinal lleve puntuación detrás. El estilo
# BOE/BOCM no la pone, y entonces no se reconocía nada: sin epígrafe,
# `_heading_before` devuelve cadena vacía y —por diseño— no se rechaza nada, así
# que el periodo de justificación entraba como plazo de solicitud (opps 56, 57 y
# 159 de la auditoría del 2026-08-12).
#
# Las tres formas que faltaban se añaden con un discriminante ESTRUCTURAL, no
# con más vocabulario. Medido sobre los 19 documentos del barrido:
#
#   forma                                             epígrafes  remisiones
#   ordinal solo en su línea («Quinto\nPlazo de…»)         6          0
#   ordinal numérico con indicador («7º.- RESOLUCIÓN»)    23          0
#   numeración decimal («7.2. Justificación.»)           260          0
#   ── descartadas ──────────────────────────────────────────────────────
#   ordinal abre línea + título en la misma línea          5          0
#   ordinal + espacio SIN exigir inicio de línea           —         15
#
# La última fila es la trampa que había que medir: sin el ancla de línea entran
# «lo previsto en el resuelvo tercero», «segundo Orden AUC/286/2022» o «primera
# Estrategia, y Planes de Acción». Con el ancla, cero. El ancla de línea es lo
# que hace el trabajo, no la lista de palabras.
#
# La penúltima se descarta aunque midiera limpia: sus 5 aciertos ya los cogía la
# forma con puntuación —no cambia ni un plazo del barrido—, y a cambio acepta la
# remisión que el salto de línea de maquetación parte en dos («…lo previsto en
# el resuelvo\ntercero Las solicitudes…»). Cero beneficio medido y riesgo real.
_MAYUS_INICIAL: Final[str] = r"(?-i:[A-ZÁÉÍÓÚÑ])"

_SECTION_HEADING_RE = re.compile(
    rf"(?:^|[\n.])\s*(?:(?:{_ORDINALES})\s*[.\-–—:)]"  # noqa: RUF001
    rf"|art[íi]culo\s+\d+|base\s+(?:{_ORDINALES}))"
    # «Quinto\nPlazo de presentación de solicitudes» (BOCM-20260512-23, opp 159):
    # el ordinal se queda SOLO en su línea y el título baja a la siguiente.
    rf"|(?:^|\n)[ \t]*(?:{_ORDINALES})[ \t]*(?=\n)"
    # «7º.- RESOLUCIÓN, JUSTIFICACIÓN Y PAGO» (opp 56) y «2º- DOTACIÓN».
    r"|(?:^|\n)[ \t]*\d{1,2}\s*[ºª°]\s*[.\-–—:)]"  # noqa: RUF001
    # «7.2. Justificación.» (opp 57) y «1.1.- Es objeto de…». Los subapartados
    # cuentan como epígrafe porque son de quien cuelga la fecha: en la opp 57 el
    # «7º.- RESOLUCIÓN Y JUSTIFICACIÓN» queda a 1.883 caracteres —fuera del
    # `_SECTION_LOOKBACK`— y el «7.2. Justificación.» a 269.
    rf"|(?:^|\n)[ \t]*\d{{1,2}}(?:\.\d{{1,2}})+"
    rf"\s*[.\-–—:)]?[ \t]+(?={_MAYUS_INICIAL})",  # noqa: RUF001
    re.IGNORECASE,
)

# Hasta dónde se busca el epígrafe hacia atrás y cuánto de él se lee. El título
# cabe de sobra en 110 caracteres; leer el apartado entero devolvería el mismo
# problema que la ventana fija, porque el cuerpo de un apartado de solicitudes
# menciona gastos y justificación de pasada.
_SECTION_LOOKBACK: Final[int] = 1200
_HEADING_CHARS: Final[int] = 110


def _section_start(text: str, start: int) -> int:
    """Índice donde abre el apartado del que cuelga la posición `start`.

    Si no se reconoce ningún epígrafe, el suelo de la búsqueda hacia atrás.
    """
    floor = max(0, start - _SECTION_LOOKBACK)
    matches = list(_SECTION_HEADING_RE.finditer(text[floor:start]))
    return floor + matches[-1].start() if matches else floor


def _heading_before(text: str, start: int) -> str:
    """Título del apartado del que cuelga la posición `start`.

    Cadena vacía si no se reconoce ninguno: sin epígrafe no se rechaza nada, que
    la ausencia de dato no excluya es el criterio de todo el proyecto.

    El corte en `start` es obligatorio: si el título se leyera más allá de la
    posición examinada, un apartado corto dejaría entrar el epígrafe SIGUIENTE
    —«Sexto. Gastos subvencionables»— dentro del título del apartado actual, y
    la guarda de ejecución tumbaría un plazo perfectamente bueno.
    """
    floor = max(0, start - _SECTION_LOOKBACK)
    matches = list(_SECTION_HEADING_RE.finditer(text[floor:start]))
    if not matches:
        return ""
    return text[floor + matches[-1].start():start][:_HEADING_CHARS]


# --- Selección positiva: de qué apartado cuelga, no a qué huele -----------
#
# Las dos formas de epígrafe de aquí abajo NO se añaden a `_SECTION_HEADING_RE`,
# y esa separación es el cambio entero. La regex compartida recorta las ventanas
# de las guardas (`_section_bounded_before`/`_after`), así que ensancharla les
# QUITA contexto: añadirle tres formas arreglaba la opp 20 y rompía la 54 —el
# periodo de ejecución del apartado «Décimo. Justificación de los gastos y
# pagos» pasaba a colarse, porque la guarda dejaba de ver la palabra que lo
# delataba—. Ensanchar era una moneda al aire.
#
# Aquí solo se ELIGE. Una forma de más solo puede añadir un sitio donde mirar,
# nunca recortarle la ventana a una guarda, y por eso ensanchar esta lista es
# monótono: gana casos o no hace nada, pero no puede romper ninguno.
_SECTION_HEADING_SELECT_RE = re.compile(
    _SECTION_HEADING_RE.pattern
    # «IV.-Solicitud, plazo de presentación, documentación y subsanación de
    # errores» (opp 20, AECID). Va tras punto además de tras salto porque el
    # extractor pega el epígrafe al final del párrafo anterior. El ordinal y la
    # inicial van en MAYÚSCULA de verdad —`(?-i:…)`, como el resto del fichero—:
    # con `IGNORECASE` un «iv.» de mitad de frase abriría apartado.
    + rf"|(?:^|[\n.])\s*(?-i:[IVX]{{1,5}})\s*[.\-–—:)]+\s*(?={_MAYUS_INICIAL})"  # noqa: RUF001
    # «Artículo tercero. Presentación de solicitudes» (opp 34, BOE). La forma
    # `artículo \d+` ya estaba; la que faltaba es la del ordinal escrito.
    + rf"|(?:^|[\n.])\s*art[íi]culo\s+(?:{_ORDINALES})\b"
    # «3.- Forma, lugar y plazo de presentación de solicitudes» (opp 85), «6. El
    # plazo para la presentación de solicitudes será de veinte días hábiles…»
    # (opp 86): numeración simple, sin `º` y sin decimal. Se quedó fuera al
    # montar la selección positiva por falta de corpus con el que decidir —era
    # la forma más ambigua de todas, porque enumera dentro de un apartado tan a
    # menudo como abre uno—. Medido después sobre los 84 PDFs administrativos
    # cacheados en producción (5,1 M de caracteres, ancla reconstruida con
    # `resolver.base_date_for` y el registro BDNS real):
    #
    #   marcas de epígrafe   2.354 → 5.427  (x2,31)
    #   plazos que cambian   2 de 84
    #
    # Las marcas de más son casi todas inertes: multiplican por dos los sitios
    # donde MIRAR, y solo mueven dos fechas porque el título tiene que nombrar
    # además el concepto. Las dos que mueve las gana:
    #
    #   opp 86: 2026-12-29 → 2026-07-27. Cambia «seis meses desde la
    #           notificación de la resolución» (que no es el plazo de pedir)
    #           por «veinte días hábiles… desde la publicación… en el DOCM».
    #   opp 201: sin fecha → 2026-09-11, que es EXACTAMENTE lo que dice el
    #           `textFin` del registro BDNS por su cuenta. Dos fuentes
    #           independientes, el mismo día.
    #
    # La opp 54 no se mueve: su plazo viene del registro (`registro_texto`), que
    # gana en precedencia a cualquier cosa que se lea del texto.
    + rf"|(?:^|\n)[ \t]*\d{{1,2}}\s*[.\-–—:)]+\s*(?={_MAYUS_INICIAL})",  # noqa: RUF001
    re.IGNORECASE,
)

# El apartado de pedir se titula siempre con una de estas palabras. La lista es
# corta a propósito y esa brevedad ES la hipótesis: son formularios que moldean
# la Ley 39/2015 y la 38/2003. Si hubiera que ensancharla documento a documento,
# el método no valdría más que la lista negra que invierte.
_SOLICITUD_HEADING_RE = re.compile(
    r"solicitud(?:es)?\b"
    r"|instancias?\b"
    r"|peticiones\b"
    # «Plazo y lugar de presentación» (opp 51), «Plazo de presentación», «Plazo
    # y forma de presentación». El relleno acotado a dos palabras es lo que las
    # junta sin abrir la puerta a «plazo … de presentación de la justificación»,
    # que lleva más.
    #
    # Ese relleno acota lo que va ANTES de «de presentación», y hasta ahora
    # bastaba: un epígrafe de verdad se titula «Plazo de presentación» y ahí se
    # acaba. Con la numeración simple ya no, porque el «título» pasa a ser la
    # frase entera — «2.- El plazo de presentación de la justificación de la
    # subvención finalizará el día 31 de agosto» (opp 75)—, y entonces también
    # importa lo que va DETRÁS. Sin esta mirada adelante, la selección positiva
    # elegía el apartado de justificar como si fuera el de pedir.
    #
    # La guarda no es una ampliación encubierta: medida ella sola sobre los 84
    # PDFs cambia 0 plazos. Solo hace trabajo cuando la numeración simple
    # ensancha la selección, que es cuando aparece el fallo que corrige.
    r"|plazos?\s+(?:\w+\s+){0,2}de\s+presentaci[óo]n"
    r"(?!\s+(?:de\s+la\s+|del\s+)?(?:justificaci[óo]n|cuenta\s+justificativa))"
    r"|forma\s+y\s+plazo",
    re.IGNORECASE,
)


def _cuelga_de_apartado_de_solicitudes(text: str, start: int) -> bool:
    """¿La fecha cuelga de un apartado cuyo TÍTULO nombra pedir la subvención?

    Es la selección positiva, y solo dice que sí cuando hay epígrafe reconocible
    Y ese epígrafe nombra el concepto. Donde no lo nombra decide la lista negra
    de siempre, que es lo que conserva las opps 85 y 91.

    La numeración simple («3.-», «2.») entró aquí después de medirla: abre
    apartado tan a menudo como enumera dentro de uno, así que se dejó fuera
    mientras no hubo corpus con el que decidir. El recuento está en
    `_SECTION_HEADING_SELECT_RE`; el resumen es que duplica los sitios donde
    mirar y mueve dos fechas de 84, las dos a mejor.
    """
    floor = max(0, start - _SECTION_LOOKBACK)
    matches = list(_SECTION_HEADING_SELECT_RE.finditer(text[floor:start]))
    if not matches:
        return False
    titulo = text[floor + matches[-1].start():start][:_HEADING_CHARS]
    return bool(_SOLICITUD_HEADING_RE.search(titulo))


# Plazos del PROCEDIMIENTO, no de la solicitud: subsanación, alegaciones,
# recursos, resolución, reformulación. Es la familia de falso positivo que
# apareció al empezar a leer el documento correcto: la convocatoria de verdad
# los enumera todos, y sin esta guarda el catálogo se quedaba con el primero que
# encontraba —«en el plazo de 10 días hábiles, a subsanar la falta»— en vez de
# con el plazo de presentación. Las bases reguladoras que se bajaban antes no
# tenían ninguno, así que el problema no se veía.
#
# «recurso» va CUALIFICADO a propósito. En estas convocatorias «los recursos
# destinados a la atención de personas con…» es el objeto de la subvención, y
# una guarda por la palabra suelta se cargaba el plazo bueno de la 900123.
# «interpon» cubre lo que la cualificación no ve: el texto extraído del PDF
# parte palabras («rec urso de alzada») y ahí solo queda el verbo.
_PROCEDURAL_CONTEXT_RE = re.compile(
    r"subsan(?:ar|aci[óo]n|e|en)|enmend|alegaci[óo]n|alegaciones|interpon"
    r"|recurso\s+(?:potestativo\s+|extraordinario\s+)?(?:de\s+)?"
    r"(?:alzada|reposici[óo]n|revisi[óo]n|contencioso)"
    r"|contencioso[\s-]*administrativo"
    # El PDF también parte «conten- cioso», y entonces lo que queda pegado al
    # plazo para recurrir es el órgano: «del Tribunal Superior de Justicia, en
    # el plazo de dos meses siguientes a la publicación» (BDNS 943981, real).
    r"|tribunal\s+superior|juzgados?\s+de\s+lo"
    r"|para\s+(?:emitir|resolver|dictar|notificar)"
    r"|resoluci[óo]n\s+(?:de\s+concesi[óo]n|expresa|provisional|definitiva)"
    # La redacción MÁS común de todas, y la que se colaba: «El plazo máximo de
    # resolución del procedimiento será de tres meses desde la publicación de la
    # presente Orden» salía como plazo `derivado` a tres meses vista. Es el
    # tiempo que tiene la Administración para resolver, no el que tiene la ONG
    # para pedir.
    #
    # Van cualificadas, no por la palabra «resolución» suelta: el comentario de
    # «recurso» de aquí arriba explica por qué —«los recursos destinados a la
    # atención de personas con…» es el objeto de la subvención—, y con
    # «resolución» pasa lo mismo en «la resolución de concesión se publicará…».
    r"|resoluci[óo]n\s+del\s+procedimiento"
    r"|plazo\s+m[áa]ximo\s+(?:de\s+|para\s+)?(?:resol|notific|dictar)"
    r"|plazo\s+(?:de|para)\s+(?:la\s+)?(?:resolver|resoluci[óo]n|notificaci[óo]n)"
    # Los verbos van en CUALQUIER conjugación, no solo detrás de «para». Los dos
    # casos reales que se colaban ponen el verbo delante: «Las resoluciones se
    # dictarán y notificarán a los solicitantes en el plazo máximo de seis
    # meses» (Orden ISM/810/2023) y «El órgano concedente dictará y notificará
    # la resolución […] en el plazo máximo de cuarenta y cinco días hábiles»
    # (RD 188/2025). Los dos son el tiempo de la Administración para contestar.
    r"|\b(?:dictar|resolver|notificar|emitir)(?:[áa]n|[áa]|se|[áa]s)?\b"
    r"|\b(?:dictad|resuelt|notificad|emitid)[oa]s?\b"
    # Un plazo que cuenta DESDE la presentación de la solicitud no puede ser el
    # plazo PARA presentarla. Igual que uno que cuenta desde que pasa algo:
    # el de solicitud cuenta desde la publicación, siempre.
    r"|desde\s+(?:la\s+fecha\s+de\s+)?(?:la\s+)?presentaci[óo]n\s+de\s+(?:la|su)\s+solicitud"
    r"|desde\s+que\s+se\s+produzca"
    # Un plazo que cuenta desde una NOTIFICACIÓN es del procedimiento, siempre:
    # el de presentación cuenta desde la publicación. «concediendo a tal efecto
    # un plazo de diez días hábiles a partir del día siguiente al de la
    # notificación» (Orden ISM/810/2023, real) es un requerimiento de
    # subsanación disfrazado, sin la palabra «subsanar` cerca.
    r"|(?:desde|a\s+partir\s+de|siguiente\s+al)\s+(?:el\s+|del?\s+)?"
    r"(?:d[íi]a\s+siguiente\s+al\s+(?:de\s+la\s+)?)?(?:su\s+|la\s+)?notificaci[óo]n"
    # Obligación de COMUNICAR algo a la Administración («deberá comunicarlo a la
    # Administración en el plazo de cinco días hábiles desde que se produzca tal
    # circunstancia», Orden 189/2024 del DOCM): es una obligación de la
    # beneficiaria una vez concedida, no la puerta de entrada.
    r"|deber[áa]n?\s+comunicar|comunicarlo"
    r"|reformulaci[óo]n|reformular|desistid|silencio\s+administrativo"
    r"|prescri(?:pci[óo]n|be)|reintegro",
    re.IGNORECASE,
)

# La guarda de procedimiento mira a AMBOS lados. «En el plazo de 10 días
# hábiles, a subsanar la falta» pone el motivo DESPUÉS del plazo, así que una
# ventana solo hacia atrás no lo ve. Es más ancha que `GUARD_WINDOW` porque
# entre el verbo («podrá interponerse») y el plazo suele ir el órgano
# competente entero.
_PROCEDURAL_WINDOW: Final[int] = 130

# La guarda de ejecución miraba 70 caracteres y solo hacia atrás, y con eso se
# le escapaba la palabra que delata el periodo del proyecto en cuanto la frase
# se alargaba un poco: «dentro de la anualidad correspondiente, entendiendo por
# tal el intervalo comprendido desde el 1 de enero hasta el 31 de diciembre de
# 2027» deja «anualidad» a ~95 caracteres de la fecha. Se iguala a la ventana
# procedimental y se mira a los dos lados.
_EXECUTION_WINDOW: Final[int] = _PROCEDURAL_WINDOW


def _context_before(text: str, start: int) -> str:
    return text[max(0, start - GUARD_WINDOW):start]


def _section_bounded_before(text: str, start: int, width: int) -> str:
    """Contexto anterior, sin cruzar hacia el apartado de arriba."""
    return text[max(start - width, _section_start(text, start)):start]


def _section_bounded_after(text: str, end: int, width: int) -> str:
    """Contexto posterior, cortado en el epígrafe siguiente.

    El corte no es cosmético. Sin él, ensanchar la ventana de ejecución a 130
    caracteres hacia delante haría que un «Sexto. Gastos subvencionables» que
    ABRE el apartado siguiente tumbase el plazo bueno del apartado anterior. Ese
    es justo el error que no nos podemos permitir: un falso positivo se descarta
    de un clic, una convocatoria que no se avisa no la reclama nadie.
    """
    ahead = text[end:end + width]
    heading = _SECTION_HEADING_RE.search(ahead)
    return ahead[:heading.start()] if heading is not None else ahead


def _is_rejected_context(text: str, start: int, end: int | None = None) -> bool:
    """¿Esta fecha o plazo habla de otra cosa que no es el cierre de solicitudes?

    Primero se pregunta de qué apartado CUELGA, y solo si eso no lo resuelve se
    mira a qué huele el vecindario. La lista negra sigue entera para el
    documento sin epígrafes reconocibles, que es más de la mitad del corpus.

    Colgar del apartado de solicitudes levanta las dos guardas de OLOR —la de
    ejecución y la procedimental—, y ninguna otra. Son las que rechazan una
    fecha por lo que se dice a su alrededor, y ese razonamiento se cae en cuanto
    el epígrafe dice de qué va el apartado: la cláusula buena de la opp 20 («El
    plazo para la presentación de solicitudes será de veinte días hábiles») se
    perdía por la palabra «subsanación», que está en SU PROPIO TÍTULO
    —«IV.-Solicitud, plazo de presentación, documentación y subsanación de
    errores»—. La lista negra no puede distinguir eso; el epígrafe sí.

    Las otras dos NO las levanta, porque no hablan de olor sino de qué es la
    fecha: la de delegación dice que el plazo no está en este documento («el que
    se determine en la correspondiente convocatoria, como mínimo cinco días»), y
    la de publicación dice que esa fecha es la del boletín. Las dos siguen
    siendo verdad dentro del apartado de solicitudes.
    """
    stop = end or start
    ventana_antes = _section_bounded_before(text, start, _PROCEDURAL_WINDOW)
    ventana_despues = _section_bounded_after(text, stop, _PROCEDURAL_WINDOW)
    if (
        _DELEGATED_TERM_RE.search(ventana_antes)
        or _DELEGATED_TERM_RE.search(ventana_despues)
    ):
        return True

    positiva = _cuelga_de_apartado_de_solicitudes(text, start)
    # La ventana de la guarda de publicación es la misma que la de ejecución, y
    # por el mismo motivo: «Publicada en el Diario Oficial de Castilla-La
    # Mancha, la presente orden producirá efectos hasta el 20 de agosto de 2026»
    # deja «Publicada» a 90 caracteres de la fecha, fuera de los 70 de
    # `GUARD_WINDOW`. Ensancharla es seguro porque la guarda solo dispara cuando
    # en ESA MISMA ventana no hay contexto de plazo, y la cláusula de rescate
    # crece con ella: una frase que de verdad fija un plazo dice «plazo»,
    # «solicitud» o «presentación» dentro de los mismos 130 caracteres.
    window = _section_bounded_before(text, start, _EXECUTION_WINDOW)
    heading = _heading_before(text, start)
    if not positiva and (
        _EXECUTION_CONTEXT_RE.search(window)
        or _EXECUTION_CONTEXT_RE.search(
            _section_bounded_after(text, stop, _EXECUTION_WINDOW)
        )
        or _EXECUTION_CONTEXT_RE.search(heading)
    ):
        return True

    # La procedimental también se acota al apartado, por lo mismo que la de
    # ejecución: su vocabulario es ancho —cualquier conjugación de «dictar»,
    # «resolver» o «notificar»— y sin el corte se llevaría por delante el plazo
    # bueno del apartado anterior en cuanto el siguiente hable de resolver.
    if not positiva and (
        _PROCEDURAL_CONTEXT_RE.search(ventana_antes)
        or _PROCEDURAL_CONTEXT_RE.search(ventana_despues)
    ):
        return True

    return bool(
        _PUBLICATION_CONTEXT_RE.search(window) and not _PLAZO_CONTEXT_RE.search(window)
    )


def _has_plazo_context(text: str, start: int) -> bool:
    return bool(_PLAZO_CONTEXT_RE.search(_context_before(text, start)))


# --- Catálogo de fechas explícitas ---------------------------------------

# Cada entrada es (nombre, regex, confianza base). El nombre viaja en los logs:
# cuando una fecha sale mal, lo primero que se quiere saber es qué patrón la vio.
_EXPLICIT_PATTERNS: Final[tuple[tuple[str, re.Pattern[str], float], ...]] = (
    (
        "E1_fecha_limite",
        re.compile(
            r"fecha\s+(?:l[íi]mite|m[áa]xima|tope|de\s+fin(?:alizaci[óo]n)?)"
            r"(?:\s+(?:de|para)\s+(?:la\s+)?(?:presentaci[óo]n|solicitudes?)"
            r"(?:\s+de\s+(?:las\s+)?solicitudes?)?)?"
            rf"\s*:?\s*(?:el\s+)?(?:d[íi]a\s+)?(?P<fecha>{_FECHA})",
            re.IGNORECASE,
        ),
        0.95,
    ),
    (
        "E2_finaliza",
        re.compile(
            r"(?:finaliz(?:a|ar[áa])|termin(?:a|ar[áa])|conclu(?:ye|ir[áa])"
            r"|expira(?:r[áa])?|vence(?:r[áa])?)"
            rf"\s+(?:el\s+)?(?:d[íi]a\s+)?(?P<fecha>{_FECHA})",
            re.IGNORECASE,
        ),
        0.90,
    ),
    (
        # E3 y E4 del diseño colapsados: son el mismo patrón, y lo que separaba
        # su confianza era el contexto, que ahora se mide aparte (`_CONTEXT_BONUS`).
        "E3_hasta_el",
        re.compile(
            rf"hasta\s+(?:el\s+)?(?:d[íi]a\s+)?(?P<fecha>{_FECHA})",
            re.IGNORECASE,
        ),
        0.85,
    ),
    (
        # El inicio se captura para poder medir cuánto dura el rango: ver
        # `MAX_RANGO_SOLICITUD_DIAS`.
        "E5_rango",
        re.compile(
            rf"(?:desde|entre)\s+(?:el\s+)?(?:d[íi]a\s+)?(?P<inicio>{_FECHA})"
            rf"\s+(?:hasta|y|al)\s+(?:el\s+)?(?:d[íi]a\s+)?(?P<fecha>{_FECHA})",
            re.IGNORECASE,
        ),
        0.85,
    ),
    (
        "E6_ultimo_dia",
        re.compile(
            # El relleno lazy cubre las coletillas («último día PARA PRESENTAR
            # SOLICITUDES: …»). Excluye `:` para no saltar a la fecha de otra
            # línea de una tabla de plazos.
            r"(?:[úu]ltimo\s+d[íi]a|cierre\s+(?:del\s+)?plazo)"
            r"[^:\n]{0,45}?"
            rf"\s*:?\s*(?:el\s+)?(?:d[íi]a\s+)?(?P<fecha>{_FECHA})",
            re.IGNORECASE,
        ),
        0.85,
    ),
)

# Subida por tener «plazo»/«solicitud» delante. Es lo que distinguía E4 de E3:
# «hasta el 31 de diciembre» a secas puede ser cualquier cosa; precedido de
# «las solicitudes podrán presentarse», es el plazo.
_CONTEXT_BONUS: Final[float] = 0.07


def _evidence_around(text: str, match: re.Match[str], span: int = 90) -> str:
    """Cita literal que acompaña a la fecha. Es lo que se enseña en el correo
    para que quien lo recibe pueda juzgar de dónde salió."""
    start = max(0, match.start() - span // 2)
    end = min(len(text), match.end() + span)
    return re.sub(r"\s+", " ", text[start:end]).strip()


# Un plazo de solicitud dura días o semanas. Un rango de casi un año no es la
# ventana para pedir: es el periodo subvencionable, la temporada cuyos méritos se
# valoran o la vigencia del convenio. Apareció en producción con «los mejores
# resultados deportivos desde el 1 de julio de 2025 al 1 de junio de 2026», que
# se guardó como plazo y mandó la convocatoria al bloque de vencidas.
#
# El corte va holgado a propósito: 180 días deja pasar cualquier plazo de
# solicitud real —los largos de verdad son de tres o cuatro meses— y solo tumba
# los rangos que ninguna convocatoria usaría para presentar.
MAX_RANGO_SOLICITUD_DIAS: Final[int] = 180

# Conector que delata que la fecha capturada es el PRINCIPIO de un rango y no un
# cierre. «el último día del periodo 01/01/2026 al 31/12/2026» es un requisito de
# los beneficiarios, no un plazo, y E6 se quedaba con el 01/01.
_RANGO_ABIERTO_RE = re.compile(
    # Los guiones largos van a propósito: son los que usa el texto
    # administrativo para separar los dos extremos de un rango de fechas.
    rf"^\s*(?:al?|hasta|y|[–—-])\s+(?:el\s+)?(?:d[íi]a\s+)?(?:{_FECHA})",  # noqa: RUF001
    re.IGNORECASE,
)


def _abre_un_rango(text: str, match: re.Match[str]) -> bool:
    """¿La fecha capturada es el extremo IZQUIERDO de un rango?

    Un cierre de solicitudes nunca lo es: si detrás viene «al 31/12/2026», lo que
    se ha leído es el principio de un periodo. `E5_rango` no se ve afectado
    porque captura el extremo derecho, que es justo el que sí puede ser un plazo.
    """
    return _RANGO_ABIERTO_RE.match(text[match.end():match.end() + 60]) is not None


# El mismo rango, visto desde el extremo derecho. `E5_rango` lo captura entero y
# lleva su propio grupo `inicio`, pero «desde el 1 de enero hasta el 31 de
# diciembre» también lo muerde `E3_hasta_el` empezando en «hasta», y ahí el
# inicio hay que ir a buscarlo hacia atrás.
_RANGO_CERRADO_RE = re.compile(
    rf"(?:desde|entre)\s+(?:el\s+)?(?:d[íi]a\s+)?(?P<inicio>{_FECHA})\s*$",
    re.IGNORECASE,
)
_RANGO_LOOKBACK: Final[int] = 60


def _inicio_del_rango(text: str, match: re.Match[str]) -> str | None:
    """Fecha de apertura del rango al que pertenece esta fecha, si la hay."""
    grupos = match.groupdict()
    if grupos.get("inicio"):
        return grupos["inicio"]
    antes = text[max(0, match.start() - _RANGO_LOOKBACK):match.start()]
    # Se recorta el conector con el que arranca el propio patrón («hasta», «al»)
    # para que el rango quede pegado al final de la ventana.
    antes = re.sub(r"(?:hasta|al|y)\s*$", "", antes.rstrip(), flags=re.IGNORECASE)
    encontrado = _RANGO_CERRADO_RE.search(antes.rstrip())
    return encontrado.group("inicio") if encontrado is not None else None


_ANO_SIGUIENTE_RE = re.compile(
    r"\s*(?:\(\s*(?:incluid[oa]|inclusive)\s*\)\s*)?,?\s*del\s+"
    r"(?:año|ejercicio)\s+(?:siguiente|posterior)",
    re.IGNORECASE,
)


def find_explicit_deadlines(
    text: str,
    *,
    today: date,
    window: int = DEFAULT_WINDOW,
    allow_past: bool = False,
) -> list[DeadlineCandidate]:
    """Todas las fechas de cierre explícitas del texto, ya filtradas.

    `allow_past` levanta el suelo de año y deja de suponer que una fecha sin año
    apunta al futuro. Lo necesita el `diff_engine`, que compara la convocatoria
    de este año contra la del anterior: ahí una fecha de 2024 es exactamente lo
    que se busca, no un error de lectura. En el descubrimiento sigue en False,
    porque un plazo vencido hace años presentado como vigente sí lo es.
    """
    head = text[:window]
    found: list[DeadlineCandidate] = []

    for name, pattern, base_confidence in _EXPLICIT_PATTERNS:
        for match in pattern.finditer(head):
            if _is_rejected_context(head, match.start(), match.end()):
                continue
            if _abre_un_rango(head, match):
                continue
            # «hasta el 31 de enero del año siguiente» es la memoria o la
            # justificación: para pedir la ayuda nadie da un año relativo.
            if _ANO_SIGUIENTE_RE.match(head[match.end():match.end() + 60]):
                continue
            parsed = parse_spanish_date(
                match.group("fecha"), today=today, assume_future=not allow_past
            )
            if parsed is None:
                continue
            if not allow_past and parsed.year < today.year - 1:
                continue
            # Rango demasiado largo para ser una ventana de solicitud.
            inicio_raw = _inicio_del_rango(head, match)
            if inicio_raw:
                # Sin año, el inicio es el último anterior al cierre: en «entre el
                # 1 de enero al 31 de diciembre de 2026» los dos son de 2026.
                # Contado desde hoy salía enero de 2027, y el rango negativo.
                inicio = parse_spanish_date(
                    inicio_raw, today=parsed, assume_future=False
                )
                if (
                    inicio is not None
                    and (parsed - inicio).days > MAX_RANGO_SOLICITUD_DIAS
                ):
                    continue
            confidence = base_confidence
            if _has_plazo_context(head, match.start()):
                confidence = min(0.99, confidence + _CONTEXT_BONUS)
            found.append(
                DeadlineCandidate(
                    fecha=parsed,
                    origen="texto",
                    confianza=confidence,
                    evidencia=f"[{name}] {_evidence_around(head, match)}",
                )
            )
    return found


# --- Catálogo de plazos relativos ----------------------------------------

# El compuesto va ANTES que los simples: la alternancia se prueba en orden, y si
# «cuarenta» se probara primero se quedaría corto y el barrido acabaría cogiendo
# el «cinco» de «cuarenta y cinco».
_CANT = (
    r"\d{1,3}"
    rf"|(?:{_DECENAS})\s+y\s+(?:{_UNIDADES})"
    "|" + "|".join(sorted(NUMERALES, key=len, reverse=True))
)
# «VEINTE (20) DÍAS HÁBILES»: el lenguaje administrativo repite la cantidad en
# cifra entre paréntesis, y sin admitirlo el patrón no ve la unidad porque se
# topa con el paréntesis. Se ignora el número repetido —manda la palabra, que es
# la que captura `_CANT`— porque las dos dicen lo mismo.
_CANT_BIS = r"\s*(?:\(\s*\d{1,3}\s*\)\s*)?\s*"
# Hábiles y naturales van primero: si `d[íi]as?` se probara antes, se comería
# la palabra que decide la unidad.
_UNID = r"d[íi]as?\s+h[áa]biles|d[íi]as?\s+naturales|d[íi]as?|meses|mes"

# El complemento que puede ir entre «plazo» y «será de». Va enumerado en vez de
# como relleno genérico (`\w+{0,6}`) a propósito: un relleno suelto colaba
# «plazo máximo para emitir y notificar la resolución… será de seis meses», que
# es el plazo de la Administración para resolver, no el de la ONG para pedir.
_PRESENTACION = (
    r"(?:de|para)\s+(?:la\s+)?presentaci[óo]n"
    r"(?:\s+de\s+(?:las\s+|los\s+)?(?:solicitudes?|instancias?|peticiones))?"
)

_RELATIVE_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "R1_plazo_sera_de",
        re.compile(
            r"plazo\s+(?:m[áa]ximo\s+)?"
            rf"(?:{_PRESENTACION}\s*)?"
            rf"(?:ser[áa]\s+de|es\s+de|de)\s+(?P<n>{_CANT}){_CANT_BIS}(?P<u>{_UNID})",
            re.IGNORECASE,
        ),
    ),
    (
        # El conector admite la coma y el participio («15 días hábiles, contados
        # a partir del día siguiente…»), que es como lo redacta la convocatoria
        # de la 900123 y como lo escribe el propio registro en `textFin`. Sin
        # ellos el patrón exigía «días hábiles desde» pegado y no veía ninguno
        # de los dos.
        #
        # `siguientes a` / `posteriores a` son la OTRA forma que usa `textFin`:
        # «Hasta 15 días siguientes a la publicación del extracto de la
        # convocatoria» (BDNS 905291, real). Sin ellas el registro daba el plazo
        # escrito y el catálogo lo dejaba en desconocido — y `textFin` es la
        # fuente más barata que hay: llega en `raw_text`, sin descargar un byte
        # ni gastar una llamada al modelo.
        "R3_transcurridos",
        re.compile(
            rf"(?:transcurrid[oa]s?\s+)?(?P<n>{_CANT}){_CANT_BIS}(?P<u>{_UNID})"
            r"\s*,?\s*(?:(?:a\s+)?contar(?:se)?\s+|contad[oa]s?\s+|computad[oa]s?\s+)?"
            r"(?:desde|a\s+partir\s+del?|tras|(?:siguientes|posteriores)\s+al?)",
            re.IGNORECASE,
        ),
    ),
)

# El ancla que convierte un plazo relativo en calculable: «…a contar desde el
# día siguiente al de la publicación en el DOCM». Sin ella sigue siendo un
# plazo, pero no se sabe desde cuándo (R4 del diseño), y baja la confianza.
# El `del?` no es cosmético: «a partir DEL día siguiente» es la redacción más
# frecuente, y con `de\b` el límite de palabra caía entre «de» y «l», así que no
# anclaba ninguna. Se quedaban todas con el 0.5625 de plazo sin ancla en vez del
# 0.75 que les toca.
# `siguientes a` va aquí por el mismo motivo que en R3: si el conector se
# reconoce en el patrón pero no en el ancla, el plazo se encuentra y acto seguido
# se le aplica `_NO_ANCHOR_FACTOR` por no saber desde cuándo cuenta — cuando la
# frase dice exactamente desde cuándo. Y lleva `al?` por el mismo motivo que
# `a partir del?`: «siguientes AL día siguiente de la publicación» es redacción
# corriente, y con `a\b` el límite de palabra cae entre «a» y «l» y no ancla.
_ANCLA_PUBLICACION_RE = re.compile(
    r"(?:a\s+contar\s+)?"
    r"(?:desde|a\s+partir\s+del?|tras|una\s+vez|(?:siguientes|posteriores)\s+al?)"
    r"\b[^.]{0,90}?publicaci[óo]n",
    re.IGNORECASE,
)
_ANCLA_WINDOW: Final[int] = 200

_RELATIVE_BASE_CONFIDENCE: Final[float] = 0.75
# Penalización por no encontrar el ancla de publicación: el plazo consta, pero
# la fecha desde la que cuenta es una suposición nuestra.
_NO_ANCHOR_FACTOR: Final[float] = 0.75


_SOLO_CANTIDAD_RE = re.compile(
    rf"\W*(?:plazo\s+de\s+)?(?:{_CANT}){_CANT_BIS}(?:{_UNID})\W*", re.IGNORECASE
)


def is_bare_amount(text: str) -> bool:
    """¿Es una duración a secas («10 días hábiles»), sin decir desde cuándo?"""
    return _SOLO_CANTIDAD_RE.fullmatch(text) is not None


def _parse_cantidad(raw: str) -> int | None:
    text = re.sub(r"\s+", " ", _strip_accents(raw).lower()).strip()
    if text.isdigit():
        value = int(text)
        return value if 1 <= value <= 365 else None
    if " y " in text:
        decena, _, unidad = text.partition(" y ")
        base, resto = NUMERALES.get(decena.strip()), NUMERALES.get(unidad.strip())
        return base + resto if base is not None and resto is not None else None
    return NUMERALES.get(text)


def _parse_unidad(raw: str) -> Unidad:
    """Traduce la unidad literal.

    Un «días» a secas es HÁBIL: lo dice el art. 30.2 de la Ley 39/2015 y no
    admite lectura alternativa. Antes se computaba natural a propósito, con el
    argumento de que adelantar la fecha «solo mete prisa de más». El argumento
    era falso, y la auditoría de agosto de 2026 lo midió: de 55 fechas
    deducidas, 31 se enseñaron ya VENCIDAS. Una fecha adelantada no mete prisa,
    manda la convocatoria al bloque de vencidas del final del correo — que es
    donde no mira nadie. Es exactamente lo que `better` (deadline/model.py) ya
    evita al comparar dos plazos, y aquí se contradecía.

    Lo explícito se respeta: «días naturales» sigue siendo natural y «días
    hábiles», hábil. Cuando la unidad no se escribe, `find_relative_terms` baja
    la confianza — la ley la resuelve, pero la lectura la ponemos nosotros.
    """
    text = _strip_accents(raw).lower()
    if "natural" in text:
        return "dias_naturales"
    if "mes" in text:
        return "meses"
    return "dias_habiles"


def find_amounts(text: str) -> list[tuple[int, Unidad, str]]:
    """Las duraciones escritas en un texto: cantidad, unidad y cómo lo pone."""
    found: list[tuple[int, Unidad, str]] = []
    pattern = rf"\b(?P<n>{_CANT}){_CANT_BIS}(?P<u>{_UNID})\b"
    for match in re.finditer(pattern, text, re.IGNORECASE):
        cantidad = _parse_cantidad(match.group("n"))
        if cantidad is not None:
            found.append((cantidad, _parse_unidad(match.group("u")), match.group("u")))
    return found


def _unidad_es_explicita(raw: str) -> bool:
    """¿La unidad la escribe el texto, o la deducimos nosotros?

    «15 días» no dice si son hábiles o naturales. El art. 30.2 lo resuelve, pero
    sigue siendo una lectura nuestra sobre un texto que se calló, y eso vale
    menos que un «quince días hábiles» impreso.
    """
    text = _strip_accents(raw).lower()
    return "natural" in text or "habil" in text or "mes" in text


def find_relative_terms(
    text: str, *, window: int = DEFAULT_WINDOW
) -> list[DeadlineCandidate]:
    """Plazos relativos («quince días hábiles desde la publicación»).

    Devuelve `fecha=None`: sin fecha base no hay nada que calcular, y esa base
    la aporta el llamante (`extract_deadline_from_text`).
    """
    head = text[:window]
    found: list[DeadlineCandidate] = []

    for name, pattern in _RELATIVE_PATTERNS:
        for match in pattern.finditer(head):
            if _is_rejected_context(head, match.start(), match.end()):
                continue
            cantidad = _parse_cantidad(match.group("n"))
            if cantidad is None:
                continue
            unidad = _parse_unidad(match.group("u"))

            around = head[
                max(0, match.start() - _ANCLA_WINDOW): match.end() + _ANCLA_WINDOW
            ]
            anchored = bool(_ANCLA_PUBLICACION_RE.search(around))
            confidence = _RELATIVE_BASE_CONFIDENCE
            if not anchored:
                confidence *= _NO_ANCHOR_FACTOR
            if not _unidad_es_explicita(match.group("u")):
                confidence *= 0.9   # «días» a secas: la unidad la pone la ley

            found.append(
                DeadlineCandidate(
                    fecha=None,
                    origen="derivado",
                    confianza=confidence,
                    evidencia=f"[{name}] {_evidence_around(head, match)}",
                    cantidad=cantidad,
                    unidad=unidad,
                    anclado=anchored,
                )
            )
    return found


# --- Aritmética de plazos (Ley 39/2015, arts. 30.2, 30.4 y 30.5) ----------

@lru_cache(maxsize=16)
def festivos(year: int) -> frozenset[date]:
    """Festivos nacionales + autonómicos de CLM de un año.

    `holidays` los trae ya resueltos por año, incluidos los MÓVILES —Jueves y
    Viernes Santo, Corpus— que antes no se modelaban, y los traslados cuando un
    festivo cae en domingo. No es una lista de fechas fijas copiada a mano: la
    del 2026 no vale para el 2027.

    Lo que NO trae, y no hay manera de traer, son los dos festivos LOCALES que
    fija cada ayuntamiento. Ver el sesgo en `add_business_days`.
    """
    return frozenset(holidays.country_holidays("ES", subdiv=_CLM_SUBDIV, years=year))


def is_business_day(day: date) -> bool:
    return day.weekday() < 5 and day not in festivos(day.year)


def add_business_days(start: date, n: int) -> date:
    """Suma `n` días hábiles a `start`, sin contar el propio `start`.

    `start` es el ANCLA (el día de la publicación): el día siguiente hábil es el
    día 1 y el que devuelve con `n` es el día `n`. Es decir, «`n` días hábiles
    contados a partir del día siguiente al de la publicación» se calcula pasando
    la publicación tal cual, sin sumarle nada — sumarle un día lo cuenta dos
    veces y vence un día tarde.

    El sesgo del calendario está elegido, no sufrido: los festivos que NO
    conocemos —los dos locales de cada municipio— hacen contar como hábil un día
    que no lo era, así que se llega al día `n` ANTES. La fecha resultante es un
    SUELO, nunca un techo: el aviso se adelanta, jamás se retrasa. Por eso sale
    marcada como estimada hasta el correo.
    """
    current = start
    remaining = n
    while remaining > 0:
        current += timedelta(days=1)
        if is_business_day(current):
            remaining -= 1
    return current


def add_natural_days(start: date, n: int) -> date:
    """Misma convención que `add_business_days`: `start` es el ancla, y el día
    siguiente es el día 1."""
    return start + timedelta(days=n)


def add_months_fecha_a_fecha(start: date, n: int) -> date:
    """Art. 30.4: de fecha a fecha, y si el día no existe en el mes destino, el
    último de ese mes. `relativedelta` clampea exactamente así."""
    shifted = start + relativedelta(months=n)
    return date(shifted.year, shifted.month, shifted.day)


def roll_to_next_business_day(day: date) -> date:
    """Art. 30.5: si el último día es inhábil, se prorroga al siguiente hábil."""
    current = day
    while not is_business_day(current):
        current += timedelta(days=1)
    return current


def compute_relative_deadline(*, cantidad: int, unidad: Unidad, base: date) -> date:
    if unidad == "dias_habiles":
        end = add_business_days(base, cantidad)
    elif unidad == "meses":
        end = add_months_fecha_a_fecha(base, cantidad)
    else:
        end = add_natural_days(base, cantidad)
    return roll_to_next_business_day(end)


# --- Fecha de publicación en el propio texto -----------------------------

# LA CABECERA DEL BOLETÍN, Y NADA MÁS. Un documento no puede contener su propia
# fecha de publicación —se firma antes de publicarse—, así que lo único que la
# lleva es la PÁGINA DEL BOLETÍN, con su cabecera impresa. La firma del cuerpo
# («Toledo, a 22 de julio de 2026») y la fecha de la propia disposición
# («Resolución de 05/08/2026») son OTRA COSA y no valen de ancla: van días antes,
# y contar un plazo desde ellas lo cierra antes de tiempo.
#
# Aceptar la firma es el error original de esta auditoría —la opp 54 contaba
# desde el 22/07 cuando la publicación fue el 28/07— y no era un caso raro.
# Medido sobre 240 disposiciones del archivo del DOCM (2026-02-18 → 2026-08-16),
# cuya fecha de publicación REAL consta en el sumario que las lleva, y con el
# mismo extractor que corre en producción:
#
#   forma aceptada como ancla            acierta   se come la firma
#   ── antes ────────────────────────────────────────────────────────
#   «Resolución de 05/08/2026»                0        119   (de 240)
#   ── ahora ────────────────────────────────────────────────────────
#   «AÑO XLV Núm. 132 14 de julio de 2026»  240          0
#
# Cero de 240. Cuando la rama de la firma contestaba, contestaba mal SIEMPRE: la
# firma iba 11 días antes de la publicación en la mediana, y 171 en el peor caso.
_CABECERA_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # «AÑO XLV  Núm. 132 14 de julio de 2026 27058»: la cabecera del DOCM, que va
    # impresa en TODAS las páginas y que el extractor deja al final del texto de
    # cada una, justo detrás de la firma. Es la forma más verificable que hay —
    # año romano, número de boletín y fecha, los tres pegados— y por eso no
    # necesita ancla de línea: no existe la frase que la imite por accidente.
    re.compile(
        rf"a[ñn]o\s+[IVXLCDM]{{1,7}}[\s,.·:\-]*n[úu]m\.?\s*\d{{1,4}}"
        rf"[\s,.·:\-]*(?:de\s+)?(?P<fecha>{_FECHA})",
        re.IGNORECASE,
    ),
    # «DOCM Núm. 152 - 10 de agosto de 2026», «BOE núm. 189, de 6 de agosto de
    # 2026». ANCLADA A LÍNEA, y ahí está toda la diferencia: la cabecera abre
    # línea, mientras que «Orden 45/2025, de 12 de marzo (DOCM núm. 52, de 18 de
    # marzo de 2025), por la que se establecen las bases» va en mitad de una y es
    # una CITA de otro boletín, no la publicación de este documento. Es el mismo
    # discriminante estructural que separa un epígrafe de una remisión en
    # `_SECTION_HEADING_RE`, y por la misma razón: el ancla hace el trabajo que
    # ninguna lista de palabras hace.
    re.compile(
        r"(?:^|\n)[ \t]*(?:docm|boe|bop|bolet[íi]n\s+oficial[^\n,;]{0,40}"
        r"|diario\s+oficial[^\n,;]{0,40})"
        rf"[\s,.·:\-]*(?:n[úu]m\.?\s*\d{{1,4}})?[\s,.·:\-]*(?:de\s+)?(?P<fecha>{_FECHA})",
        re.IGNORECASE,
    ),
)
# «…de 18 de marzo de 2025), POR LA QUE SE ESTABLECEN LAS BASES REGULADORAS»:
# la coletilla va detrás y califica a la fecha que acaba de citarse, así que
# solo cuenta hacia delante.
_BASES_HINT_RE = re.compile(
    r"bases\s+reguladoras|por\s+la\s+que\s+se\s+establecen\s+las\s+bases",
    re.IGNORECASE,
)
_PUBLICATION_HINT_WINDOW: Final[int] = 100

# Cuánto del documento se mira buscando la cabecera. Estaba en 4.000 caracteres,
# que es de sobra para la primera línea de una página de boletín y se queda corto
# para la del DOCM: el extractor la deja al FINAL del texto de cada página, no al
# principio, y en la muestra de 240 disposiciones la primera aparece de media a
# 2.217 caracteres y hasta a 5.068. Con 4.000 se encontraban 194 de 240; con
# 8.000, las 240. Más allá no hace falta —la cabecera de la página 1 siempre ha
# aparecido ya— y mirar el documento entero solo añadiría citas del articulado.
_PUBLICATION_HEAD_CHARS: Final[int] = 8000

# Antigüedad máxima admisible para una fecha de publicación. Estaba en 730 días,
# que aceptaba la publicación de unas bases de hace dos años como si fuera la de
# la convocatoria: contar el plazo desde ahí daba una fecha vencida y mandaba
# una convocatoria VIVA al bloque «Plazo aparentemente vencido» del final del
# correo, que es donde nadie mira. 180 días es de sobra: si de verdad se publicó
# hace más de medio año, ningún plazo relativo contado desde ella sigue abierto.
_PUBLICATION_MAX_AGE_DAYS: Final[int] = 180


def find_publication_date(text: str, *, today: date) -> date | None:
    """La fecha de la CABECERA del boletín, o nada.

    Es la base de los plazos relativos cuando el registro no da
    `fechaInicioSolicitud`. Aquí NO aplican las guardas negativas: esa fecha de
    la disposición que en un plazo es ruido, aquí es justo lo que se busca.

    Solo se acepta lo que se reconoce como cabecera de página de boletín (ver
    `_CABECERA_PATTERNS`). Todo lo demás —la firma del final («Toledo, a 22 de
    julio de 2026»), la fecha de la propia disposición («Resolución de
    05/08/2026»), la cita de otro boletín en mitad de una frase— NO es ancla, y
    devolver `None` es la respuesta correcta: una fecha inventada es peor que
    ninguna fecha porque la usuaria se fía de lo que le llega. Sin ancla, el
    plazo relativo se queda en `desconocido` y `deadline.archive` sigue siendo la
    vía que lo recupera, preguntándole al sumario en vez de al documento.

    Se recogen TODAS las coincidencias antes de elegir, en vez de devolver la
    primera. La primera es sistemáticamente la equivocada: el documento cita las
    bases reguladoras antes que a sí mismo, y las bases son de años anteriores.
    Por eso la coletilla que declara unas bases descarta a su fecha —no la
    degrada: la descarta—, y a igualdad gana la más reciente. En la muestra de
    240 disposiciones, 7 traían dos fechas de cabecera distintas y la más
    reciente era la buena en las 7.
    """
    head = text[:_PUBLICATION_HEAD_CHARS]
    floor = today - timedelta(days=_PUBLICATION_MAX_AGE_DAYS)

    candidatos: list[date] = []
    for pattern in _CABECERA_PATTERNS:
        for match in pattern.finditer(head):
            parsed = parse_spanish_date(
                match.group("fecha"), today=today, assume_future=False
            )
            if parsed is None or not (floor <= parsed <= today):
                continue
            after = head[match.end():match.end() + _PUBLICATION_HINT_WINDOW]
            if _BASES_HINT_RE.search(after):
                continue
            candidatos.append(parsed)

    return max(candidatos) if candidatos else None


# --- Punto de entrada -----------------------------------------------------

def best_candidate(
    candidates: list[DeadlineCandidate],
    *,
    today: date | None = None,
) -> DeadlineCandidate | None:
    """Gana la confianza; a igual confianza, una fecha futura y la más temprana.

    El desempate por fecha temprana es el mismo criterio de `model.better` y por
    la misma razón: adelantar un aviso se recupera, retrasarlo no. Pero ese
    razonamiento solo vale ENTRE FECHAS VIVAS. Aplicado a una pasada hace lo
    contrario de lo que pretende: en «…mantener la actividad hasta el 31 de
    marzo de 2026, y los fondos estarán disponibles hasta el 30 de noviembre de
    2026 para las solicitudes» las dos salen con 0.85, ganaba la de marzo por
    ser anterior, y con ella la convocatoria se iba entera al bloque de
    vencidas. Por eso la asimetría se acota al futuro: primero vive, luego
    temprana.

    Los relativos (`fecha=None`) cuentan como futuros: todavía no se ha
    calculado nada que se pueda haber pasado.

    `today=None` desactiva la penalización del pasado. Lo usa el `diff_engine`,
    que compara con la convocatoria del año anterior: allí una fecha vencida es
    exactamente el dato que se busca.
    """
    if not candidates:
        return None
    reference = today or date.min

    def orden(candidate: DeadlineCandidate) -> tuple[float, int, date]:
        fecha = candidate.fecha or date.max
        return (-candidate.confianza, 1 if fecha < reference else 0, fecha)

    return min(candidates, key=orden)


# Cuánto se penaliza un plazo derivado cuando la fecha base es una estimación
# (la fecha de detección, no una publicación real).
_ESTIMATED_BASE_FACTOR: Final[float] = 0.6


def extract_deadline_from_text(
    text: str,
    *,
    today: date,
    base_date: date | None = None,
    base_is_estimated: bool = False,
    base_label: str = "la detección",
    base_display: date | None = None,
    window: int = DEFAULT_WINDOW,
    fuente_url: str | None = None,
    allow_past: bool = False,
) -> ResolvedDeadline:
    """Resuelve el plazo de un texto. Es la única puerta pública del catálogo.

    Lo explícito manda sobre lo derivado aunque el derivado tenga más
    confianza: una fecha escrita en el documento no la mejora ningún cálculo.

    `base_date` es el ANCLA del plazo —el día de la publicación, día 0—, porque
    es lo que espera la aritmética de abajo: el día siguiente al ancla es el día
    1. `base_display` es la fecha que se enseña en la evidencia cuando no es la
    misma que el ancla; por defecto se enseña el ancla, que es lo normal.
    """
    if not text:
        return UNKNOWN

    explicit = best_candidate(
        find_explicit_deadlines(
            text, today=today, window=window, allow_past=allow_past
        ),
        # Con `allow_past` (el `diff_engine`, que lee la convocatoria del año
        # pasado) una fecha vencida es el dato correcto, no un descarte: ahí no
        # se penaliza el pasado.
        today=None if allow_past else today,
    )
    if explicit is not None and explicit.fecha is not None:
        return ResolvedDeadline(
            fecha=explicit.fecha,
            origen="texto",
            confianza=explicit.confianza,
            evidencia=explicit.evidencia,
            fuente_url=fuente_url,
        )

    if base_date is None:
        return UNKNOWN

    relative = best_candidate(find_relative_terms(text, window=window), today=today)
    if relative is None or relative.cantidad is None or relative.unidad is None:
        return UNKNOWN

    # Dos conjeturas apiladas no son un plazo. Si el texto no dice desde cuándo
    # cuenta Y la fecha base también es una estimación nuestra, lo único cierto
    # es la cantidad de días: la fecha que saldría de ahí no la ha escrito
    # nadie. Es el caso de «deberá presentar las solicitudes en el plazo máximo
    # de un mes desde su incorporación a la fase previa formativa», que es un
    # plazo individual de cada beneficiaria, no la puerta de la convocatoria.
    #
    # Con base FIRME sí se acepta sin ancla —ahí solo falta una de las dos— y la
    # confianza ya lo penaliza con `_NO_ANCHOR_FACTOR`.
    if base_is_estimated and not relative.anclado:
        return UNKNOWN

    fecha = compute_relative_deadline(
        cantidad=relative.cantidad, unidad=relative.unidad, base=base_date
    )
    # La fecha base viaja SIEMPRE en la evidencia. Un plazo derivado sin decir
    # desde cuándo se contó no se puede verificar de un vistazo, que es justo lo
    # que tiene que poder hacer quien recibe el correo.
    confidence = relative.confianza
    mostrada = base_display if base_display is not None else base_date
    evidence = (
        f"{relative.evidencia} — contado desde {base_label} "
        f"({mostrada.strftime('%d/%m/%Y')})"
    )
    if base_is_estimated:
        confidence *= _ESTIMATED_BASE_FACTOR
        evidence = f"estimado, {evidence}"

    return ResolvedDeadline(
        fecha=fecha,
        origen="derivado",
        confianza=round(confidence, 3),
        evidencia=evidence,
        fuente_url=fuente_url,
        # Contada desde `base_date`: es la única rama que lo hace, y es lo que
        # deja saber después si la búsqueda de la publicación todavía puede
        # afinarla. La rama explícita de arriba sale con `calculada=False`
        # porque allí la fecha estaba escrita, no calculada.
        calculada=True,
        # Y con QUÉ ancla se contó. La penalización de confianza de tres líneas
        # más arriba no basta para transportar el dato: es un número, y quien
        # decide si una convocatoria sigue abierta necesita el HECHO, no un 0,45
        # del que haya que deducirlo hacia atrás. La rama explícita no lo marca
        # porque una fecha escrita no depende de ningún ancla.
        base_estimada=base_is_estimated,
    )


__all__ = [
    "DEFAULT_WINDOW",
    "MESES",
    "NUMERALES",
    "DeadlineCandidate",
    "Unidad",
    "add_business_days",
    "add_months_fecha_a_fecha",
    "add_natural_days",
    "best_candidate",
    "compute_relative_deadline",
    "extract_deadline_from_text",
    "festivos",
    "find_explicit_deadlines",
    "find_publication_date",
    "find_relative_terms",
    "is_business_day",
    "normalize",
    "parse_api_date",
    "parse_spanish_date",
    "roll_to_next_business_day",
]
