"""Experimento: ¿acota el problema la SELECCIÓN POSITIVA de apartado?

**No cambia el comportamiento del sistema.** Es un script de medida: importa
`deadline.rules` y `deadline.resolver` tal cual están desplegados, no los
modifica, y solo compara dos formas de elegir qué fecha de un documento es el
plazo de presentación de solicitudes.

- **Hoy (lista negra):** `extract_deadline_from_text` barre el documento entero
  y descarta las fechas cuyo contexto delata ejecución, justificación o
  procedimiento.
- **Selección positiva:** se localiza el APARTADO cuyo título nombra el
  concepto, con `_SECTION_HEADING_RE` —la misma pieza que hoy sirve para
  rechazar— y se corre el MISMO catálogo solo dentro de él.

El ancla de los plazos relativos se reconstruye llamando a la propia
`resolver.base_date_for` con el registro BDNS real, así que los dos brazos
cuentan desde exactamente la misma fecha que contó producción: lo que se compara
es la selección, no el ancla.

El corpus son los 19 documentos cacheados en `convocatorias_pdfs` del barrido
del 2026-08-12.

Uso:
    PYTHONPATH=src python scripts/experimento_seleccion_positiva.py DUMP.json
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import resolver, rules
from grant_radar.deadline.model import UNKNOWN, ResolvedDeadline

# Día del barrido que produjo el corpus. Fijarlo es obligatorio: `today` mueve
# el suelo de año de `parse_spanish_date` y la caducidad de la publicación, así
# que medir con la fecha de hoy compararía contra otro sistema.
BARRIDO: Final[date] = date(2026, 8, 12)


# --- Apartados ------------------------------------------------------------

@dataclass(frozen=True)
class Seccion:
    """Un apartado del documento, con su título y sus límites."""

    inicio: int
    fin: int
    nivel: int
    titulo: str


# Un epígrafe decimal («7.2.») cuelga del que lleva su primer número («7º.-»),
# así que un apartado no termina en su propio subapartado: termina en el
# siguiente epígrafe de nivel igual o superior.
_DECIMAL_RE = re.compile(r"^\s*[\n.]?\s*(\d{1,2})((?:\.\d{1,2})+)")

# Cuánto del arranque del apartado se lee como título. Es el mismo tope que usa
# `_heading_before` en producción (`_HEADING_CHARS`), pero aquí además se corta
# por líneas: para RECHAZAR, colarse en el cuerpo solo añade vocabulario; para
# ELEGIR, el cuerpo de cualquier apartado dice «solicitud» y seleccionaría todo.
_TITULO_MAX: Final[int] = 110

# Las formas de titular que `_SECTION_HEADING_RE` NO reconoce y que aparecen en
# el corpus. Van aparte y medidas aparte: la pieza desplegada tiene contados sus
# 289 epígrafes y 0 remisiones, y ensancharla es justo la clase de decisión que
# este experimento tiene que informar con números, no dar por buena.
#
# Son formas ESTRUCTURALES, no vocabulario nuevo: el discriminante sigue siendo
# el ancla de línea o de frase, que es lo que hace el trabajo.
_FORMAS_AMPLIADAS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        # «IV.-Solicitud, plazo de presentación, documentación y subsanación de
        # errores» (opp 20, AECID) y «V.-Criterios». Va tras punto además de
        # tras salto: el extractor de PDF pega el epígrafe al final del párrafo
        # anterior.
        "romano",
        re.compile(
            r"(?:^|[\n.])\s*[IVX]{1,5}\s*[.\-–—:)]+\s*(?=[A-ZÁÉÍÓÚÑ])",  # noqa: RUF001
        ),
    ),
    (
        # «Artículo tercero. Presentación de solicitudes» (opp 34, BOE). La
        # pieza desplegada ya acepta `artículo \d+` y `base <ordinal>`; esta es
        # la combinación que faltaba.
        "articulo_ordinal",
        re.compile(rf"(?:^|[\n.])\s*art[íi]culo\s+(?:{rules._ORDINALES})\b", re.I),
    ),
    (
        # «3.- Forma, lugar y plazo de presentación de solicitudes.» (opp 85) y
        # «2. El plazo de presentación será de 30 días naturales…» (opp 91): la
        # numeración simple, sin `º` y sin decimal. Es el mismo caso que la
        # decimal que ya se acepta —un subapartado del que cuelga la fecha— y
        # por eso entra con el mismo ancla de línea, no de frase.
        "numero_simple",
        # El `+` en la puntuación no es cosmético: «3.- Forma, lugar y plazo de
        # presentación de solicitudes» (opp 85) lleva dos signos, y con uno solo
        # el epígrafe no se reconocía y el apartado no se seleccionaba.
        re.compile(r"(?:^|\n)[ \t]*\d{1,2}\s*[.\-–—:)]+\s*(?=[A-ZÁÉÍÓÚÑ])"),  # noqa: RUF001
    ),
)


def _marcas(text: str, *, ampliadas: bool) -> list[int]:
    """Posiciones donde abre un epígrafe."""
    posiciones = {m.start() for m in rules._SECTION_HEADING_RE.finditer(text)}
    if ampliadas:
        for _, patron in _FORMAS_AMPLIADAS:
            posiciones |= {m.start() for m in patron.finditer(text)}
    return sorted(posiciones)


# «3.-» y «2.» son numeración simple: en el corpus abren apartado de primer
# nivel tan a menudo como enumeran dentro de uno, y no hay forma de saberlo por
# la marca. Cuentan como nivel 2 —subapartado— porque es el lado seguro: un
# apartado de nivel 1 no se ve truncado por ellas, y ellas sí acotan su propio
# párrafo, que es de donde cuelga la fecha.
_SIMPLE_RE = re.compile(
    r"^\s*\n?[ \t]*\d{1,2}\s*[.\-–—:)]+\s*(?=[A-ZÁÉÍÓÚÑ])",  # noqa: RUF001
)


def _nivel(text: str, inicio: int) -> int:
    """1 para «4º.- SOLICITUD» o «Quinto»; 2 para «7.2.» o «3.-»; 3 para «7.2.1.»."""
    match = _DECIMAL_RE.match(text[inicio:inicio + 20])
    if match is not None:
        return 1 + match.group(2).count(".")
    return 2 if _SIMPLE_RE.match(text[inicio:inicio + 20]) else 1


def _titulo(text: str, inicio: int) -> str:
    """Título del epígrafe: su línea, y la siguiente si el ordinal va solo.

    «Quinto\\nPlazo de presentación de solicitudes» es un epígrafe partido en
    dos líneas por la maquetación del BOCM, y el concepto está en la segunda.
    """
    trozo = text[inicio:inicio + _TITULO_MAX * 2].lstrip("\n. \t")
    lineas = [ln.strip() for ln in trozo.split("\n")]
    titulo = lineas[0] if lineas else ""
    # ¿La primera línea es solo el marcador («Quinto», «7.2.»)? Entonces el
    # título está en la siguiente.
    if len(lineas) > 1 and re.fullmatch(
        rf"(?:{rules._ORDINALES}|[IVX]{{1,5}}|\d{{1,2}}[ºª°]?(?:\.\d{{1,2}})*)"
        r"\s*[.\-–—:)]?",  # noqa: RUF001
        titulo,
        re.IGNORECASE,
    ):
        titulo = f"{titulo} {lineas[1].strip()}"
    return titulo[:_TITULO_MAX]


def secciones(text: str, *, ampliadas: bool = False) -> list[Seccion]:
    """Todos los apartados del documento, con su título y hasta dónde llegan."""
    marcas = [
        (inicio, _nivel(text, inicio), _titulo(text, inicio))
        for inicio in _marcas(text, ampliadas=ampliadas)
    ]
    salida: list[Seccion] = []
    for indice, (inicio, nivel, titulo) in enumerate(marcas):
        fin = len(text)
        for otro_inicio, otro_nivel, _ in marcas[indice + 1:]:
            if otro_nivel <= nivel:
                fin = otro_inicio
                break
        salida.append(Seccion(inicio, fin, nivel, titulo))
    return salida


# --- El vocabulario positivo ---------------------------------------------
#
# La lista es corta a propósito, y esa brevedad ES la hipótesis: son formularios
# que moldean la Ley 39/2015 y la 38/2003, y el apartado de pedir se titula
# siempre con una de estas palabras. Si hiciera falta ensancharla documento a
# documento, el método no valdría más que la lista negra que sustituye.
_POSITIVO_RE = re.compile(
    r"solicitud(?:es)?\b"
    r"|instancias?\b"
    r"|peticiones\b"
    # «Plazo y lugar de presentación» (opp 51), «Plazo de presentación»,
    # «Plazo y forma de presentación». El relleno acotado a dos palabras es lo
    # que las junta sin abrir la puerta a «plazo … de presentación de la
    # justificación», que lleva más.
    r"|plazos?\s+(?:\w+\s+){0,2}de\s+presentaci[óo]n"
    r"|forma\s+y\s+plazo",
    re.IGNORECASE,
)

# Conceptos que, si comparten título con «solicitud», mandan: «7º.- RESOLUCIÓN,
# JUSTIFICACIÓN Y PAGO» no necesita esto (no dice «solicitud»), pero un
# «Justificación de las solicitudes concedidas» sí. Se mide aparte para saber si
# hace falta: el interés del método es no necesitar lista negra.
_NEGATIVO_TITULO_RE = re.compile(
    r"justificaci[óo]n|ejecuci[óo]n|resoluci[óo]n|seguimiento|pago"
    r"|reintegro|subsanaci[óo]n|recursos?\b",
    re.IGNORECASE,
)


def apartados_de_solicitud(
    text: str, *, con_negativo: bool = False, ampliadas: bool = False
) -> list[Seccion]:
    """Apartados cuyo TÍTULO nombra el concepto de presentar solicitudes.

    Se devuelven TODOS los que matchean, incluidos los que se contienen unos a
    otros. Quedarse con el más específico parecía lo fino y es lo que rompe la
    opp 38: «Quinto. Presentación de solicitudes.» lleva dentro un «2. Las
    solicitudes se formularán a través de TAYS», el subapartado desplazaba al
    apartado, y la cláusula —que estaba en el punto 1— se quedaba fuera. Evaluar
    los dos no cuesta nada y no puede meter ruido: el contenido de un
    subapartado ya está dentro del apartado que lo contiene.
    """
    candidatos = [
        s for s in secciones(text, ampliadas=ampliadas)
        if _POSITIVO_RE.search(s.titulo)
    ]
    if con_negativo:
        candidatos = [
            s for s in candidatos if not _NEGATIVO_TITULO_RE.search(s.titulo)
        ]
    return candidatos


# --- Las dos formas de resolver ------------------------------------------

def _resolver(texto: str, *, base: date | None, estimada: bool) -> ResolvedDeadline:
    """El catálogo tal cual, sobre el trozo de texto que se le dé."""
    if not texto.strip():
        return UNKNOWN
    return rules.extract_deadline_from_text(
        texto, today=BARRIDO, base_date=base, base_is_estimated=estimada
    )


def por_lista_negra(
    text: str, *, base: date | None, estimada: bool
) -> ResolvedDeadline:
    """Lo que hace hoy el sistema: barrer el documento entero."""
    return _resolver(text, base=base, estimada=estimada)


def por_seleccion_positiva(
    text: str,
    *,
    base: date | None,
    estimada: bool,
    con_negativo: bool = False,
    ampliadas: bool = False,
) -> tuple[ResolvedDeadline, list[Seccion]]:
    """Correr el mismo catálogo SOLO dentro del apartado de solicitudes."""
    apartados = apartados_de_solicitud(
        text, con_negativo=con_negativo, ampliadas=ampliadas
    )
    mejor = UNKNOWN
    for apartado in apartados:
        resuelto = _resolver(
            text[apartado.inicio:apartado.fin], base=base, estimada=estimada
        )
        if resuelto.is_known and (
            not mejor.is_known or resuelto.confianza > mejor.confianza
        ):
            mejor = resuelto
    return mejor, apartados


# --- Corpus ---------------------------------------------------------------

def base_de(registro: dict[str, Any], text: str) -> tuple[date | None, bool]:
    """El ancla exacta que usó producción, por la propia `base_date_for`.

    `Opportunity.registry` no se persiste en la base, así que el registro se
    vuelve a pedir al API público de BDNS y se le da a la MISMA función que
    corre en el barrido. La misma base va a los dos brazos.
    """
    opp = Opportunity(
        fingerprint="exp",
        source="bdns" if registro else "otro",
        url="",
        title="",
        detected_at=datetime(2026, 8, 12, tzinfo=UTC),
        registry=registro,
    )
    base = resolver.base_date_for(opp, text)
    return base.fecha, base.estimada


def _fila(opp: int, datos: dict[str, Any]) -> dict[str, Any]:
    text = datos["text"]
    base, estimada = base_de(datos.get("registry") or {}, text)
    hoy = por_lista_negra(text, base=base, estimada=estimada)
    positiva, apartados = por_seleccion_positiva(text, base=base, estimada=estimada)
    con_neg, _ = por_seleccion_positiva(
        text, base=base, estimada=estimada, con_negativo=True
    )
    ampl, apartados_ampl = por_seleccion_positiva(
        text, base=base, estimada=estimada, ampliadas=True
    )
    return {
        "opp": opp,
        "almacenado": datos.get("deadline"),
        "origen_almacenado": datos.get("origin"),
        "base": base.isoformat() if base else None,
        "base_estimada": estimada,
        "apartados": [s.titulo for s in apartados],
        "apartados_ampliadas": [s.titulo for s in apartados_ampl],
        "hoy": hoy.fecha.isoformat() if hoy.fecha else None,
        "hoy_conf": round(hoy.confianza, 3) if hoy.is_known else None,
        "hoy_evidencia": hoy.evidencia[:200],
        "positiva": positiva.fecha.isoformat() if positiva.fecha else None,
        "positiva_conf": round(positiva.confianza, 3) if positiva.is_known else None,
        "positiva_evidencia": positiva.evidencia[:200],
        "positiva_con_negativo": (
            con_neg.fecha.isoformat() if con_neg.fecha else None
        ),
        "positiva_ampliadas": ampl.fecha.isoformat() if ampl.fecha else None,
        "positiva_ampliadas_evidencia": ampl.evidencia[:200],
    }


# --- Veredicto verificado -------------------------------------------------
#
# Las nueve de la auditoría del 2026-08-12 con veredicto humano, más las tres
# que el registro BDNS corrobora de forma independiente (38, 75, 85: su `textFin`
# dice el mismo plazo que el articulado del PDF, y son documentos distintos).
# `None` = el documento no fija plazo de solicitudes y `desconocido` es correcto.
CORRECTO: Final[dict[int, str | None]] = {
    # Deben salir bien: es la regresión que importa.
    51: "2026-08-20", 72: "2026-07-24", 82: "2026-07-28",
    34: "2026-07-23", 91: "2026-07-17",
    # Corroboradas por el `textFin` del registro.
    38: "2026-07-03", 75: "2026-07-22", 85: "2026-07-15",
    # Deben corregirse: hoy salían falsas.
    20: "2026-08-11", 56: "2026-08-11", 57: "2026-09-01",
    # Control negativo: 54 lleva el ancla equivocada (el alta en BDNS, no el
    # DOCM), y eso no lo arregla ninguna selección; 126, 136 y 159 no tienen
    # ancla que ofrecer. Se espera que NO mejoren.
    54: "2026-08-12", 126: None, 136: None, 159: None,
    # Sin cláusula de plazo en el documento.
    78: None, 141: None, 147: None, 161: None,
}


def _resumen(filas: list[dict[str, Any]]) -> str:
    lineas = [
        "opp  | epígrafe        | hoy        | positiva   | pos+formas | correcta",
        "-----|-----------------|------------|------------|------------|-----------",
    ]
    con_apartado = con_apartado_ampl = 0
    aciertos_hoy = aciertos_pos = aciertos_ampl = 0
    perdidas_pos = perdidas_ampl = 0
    for fila in filas:
        opp = fila["opp"]
        esperado = CORRECTO.get(opp, "?")
        hoy, pos, ampl = fila["hoy"], fila["positiva"], fila["positiva_ampliadas"]
        con_apartado += bool(fila["apartados"])
        con_apartado_ampl += bool(fila["apartados_ampliadas"])
        aciertos_hoy += hoy == esperado
        aciertos_pos += pos == esperado
        aciertos_ampl += ampl == esperado
        perdidas_pos += hoy == esperado and esperado is not None and pos != esperado
        perdidas_ampl += hoy == esperado and esperado is not None and ampl != esperado
        epigrafe = (
            f"sí ({len(fila['apartados'])})" if fila["apartados"]
            else (f"solo ampl ({len(fila['apartados_ampliadas'])})"
                  if fila["apartados_ampliadas"] else "no")
        )
        lineas.append(
            f"{opp:<4} | {epigrafe:<15} | {hoy!s:<10} | {pos!s:<10} "
            f"| {ampl!s:<10} | {esperado!s}"
        )
    total = len(filas)
    lineas += [
        "",
        f"1. Cobertura de epígrafes: {con_apartado}/{total} con la pieza tal cual, "
        f"{con_apartado_ampl}/{total} añadiendo las formas que faltan.",
        f"2. Aciertos contra el veredicto: hoy {aciertos_hoy}/{total}, "
        f"selección positiva {aciertos_pos}/{total}, "
        f"con las formas añadidas {aciertos_ampl}/{total}.",
        f"3. Pérdidas (hoy acierta y la selección positiva no): "
        f"{perdidas_pos} con la pieza tal cual, {perdidas_ampl} con las formas añadidas.",
    ]
    return "\n".join(lineas)


def main(dump: Path) -> int:
    corpus = json.loads(dump.read_text())
    filas = [_fila(int(opp), corpus[opp]) for opp in sorted(corpus, key=int)]
    sys.stderr.write(_resumen(filas) + "\n")
    print(json.dumps(filas, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
