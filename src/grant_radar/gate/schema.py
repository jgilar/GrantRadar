"""Contrato del veredicto del gate.

Este dataclass es el **único** formato estructurado de decisión del sistema:
lo produce el gate LLM (o el camino determinista de BDNS), lo consume el
notifier y lo consumirá el intake del drafter (M8). Se diseña una sola vez.

Un veredicto responde a cinco preguntas sobre un item descubierto:

1. ¿Qué clase de página es? (`tipo_pagina`)
2. ¿Pueden pedirlo entidades sin ánimo de lucro? (`elegible_entidades_sin_animo_lucro`)
3. ¿Aplica al territorio de la ONG? (`territorio_aplica`)
4. ¿Sigue abierto el plazo? (`plazo_vigente`)
5. ¿Cuánto encaja con el perfil? (`encaje_perfil`)

Más tres campos de limpieza que antes hacía el enricher per-item:
`titulo_limpio`, `deadline_iso` y `resumen_1_linea`.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Literal

TipoPagina = Literal[
    "convocatoria_abierta",  # bases/convocatoria que se puede solicitar
    "noticia",               # prensa o nota sobre una ayuda (pista, no acción)
    "portal",                # home, buscador, listado, directorio
    "servicio",              # página de un servicio o programa, no una ayuda
    "otro",
]

TIPOS_PAGINA: tuple[str, ...] = (
    "convocatoria_abierta",
    "noticia",
    "portal",
    "servicio",
    "otro",
)

Origen = Literal["llm", "determinista"]

# Máximo de "pistas" (noticias) que acompañan al email.
MAX_HINTS = 5

# Encaje mínimo con el perfil para que una convocatoria llegue al correo.
# Override por `GRANT_MIN_ENCAJE`. Deliberadamente bajo: mientras el gate siga
# clasificando de forma irregular, es peor esconder una buena que colar una
# mala, y la usuaria puede descartar desde el panel de un clic.
MIN_ENCAJE_DEFAULT = 0.3


@dataclass
class GateVerdict:
    """Decisión estructurada sobre un item. `item_id` referencia al item de
    entrada del lote (para BDNS/BOE/... es el fingerprint de la Opportunity)."""

    item_id: str
    tipo_pagina: TipoPagina
    elegible_entidades_sin_animo_lucro: bool
    territorio_aplica: bool
    plazo_vigente: bool
    encaje_perfil: float                 # 0..1
    titulo_limpio: str
    deadline_iso: str | None             # "YYYY-MM-DD" o None
    resumen_1_linea: str
    origen: Origen = "llm"
    modelo: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def is_relevant(verdict: GateVerdict, *, min_encaje: float = MIN_ENCAJE_DEFAULT) -> bool:
    """`is_notifiable` **sin** la comprobación de plazo: ¿esto le interesa a la
    ONG, con independencia de cuándo cierre?

    Existe separada porque `plazo_vigente` es lo único del veredicto que
    caduca. Es una foto del momento en que el gate evaluó, y la sección de
    abiertas del correo necesita justo lo contrario: la relevancia congelada
    del veredicto, pero la vigencia recalculada hoy contra `opportunities.deadline`.
    Preguntarle al veredicto si el plazo sigue vivo es lo que hacía que una
    fecha corregida al alza no reviviera la convocatoria — el veredicto sigue
    diciendo lo que dijo el día que se evaluó, y nadie lo vuelve a mirar.

    No es una segunda regla: `is_notifiable` se define sobre esta, así que no
    pueden divergir.
    """
    return (
        verdict.tipo_pagina == "convocatoria_abierta"
        and verdict.elegible_entidades_sin_animo_lucro
        and verdict.territorio_aplica
        and verdict.encaje_perfil >= min_encaje
    )


def is_notifiable(verdict: GateVerdict, *, min_encaje: float = MIN_ENCAJE_DEFAULT) -> bool:
    """Regla única de notificación: convocatoria abierta, elegible, del
    territorio, con plazo vigente **y** con encaje suficiente.

    El encaje entró en la regla porque sin él se colaban avisos con 0%: los
    cuatro booleanos los aprueba cualquier convenio bien redactado, y el
    `encaje_perfil` solo se usaba para pintarlo en el correo y ordenar pistas.
    """
    return is_relevant(verdict, min_encaje=min_encaje) and verdict.plazo_vigente


# Nombre de cada uno de los cinco criterios, en el orden del docstring del
# módulo. Se usan para auditar: «esta convocatoria no llegó al correo, ¿por
# cuál de los cinco?».
NOTIFIABLE_CRITERIA: tuple[str, ...] = (
    "tipo_pagina",
    "elegibilidad",
    "territorio",
    "plazo_vigente",
    "encaje",
)


def failed_criteria(
    verdict: GateVerdict, *, min_encaje: float = MIN_ENCAJE_DEFAULT
) -> list[str]:
    """Qué criterios de `is_notifiable` tumban el veredicto. Vacío si pasa.

    Existe para la auditoría de cobertura: un agregado de «no notificable» no
    distingue un descarte por territorio (defendible) de uno por encaje (que
    suele ser el gate infravalorando una convocatoria buena). Es una función
    aparte y no la implementación de `is_notifiable` a propósito — la regla de
    notificación es el camino caliente y no debe depender de construir una
    lista. `test_gate_batch` barre las combinaciones y exige que coincidan.
    """
    fallos: list[str] = []
    if verdict.tipo_pagina != "convocatoria_abierta":
        fallos.append("tipo_pagina")
    if not verdict.elegible_entidades_sin_animo_lucro:
        fallos.append("elegibilidad")
    if not verdict.territorio_aplica:
        fallos.append("territorio")
    if not verdict.plazo_vigente:
        fallos.append("plazo_vigente")
    if verdict.encaje_perfil < min_encaje:
        fallos.append("encaje")
    return fallos


def is_hint(verdict: GateVerdict) -> bool:
    """Las noticias no se notifican como convocatorias: van a la sección
    "pistas" (máx. `MAX_HINTS`, ordenadas por encaje)."""
    return verdict.tipo_pagina == "noticia" and not is_notifiable(verdict)


def select_hints(verdicts: list[GateVerdict], *, limit: int = MAX_HINTS) -> list[GateVerdict]:
    hints = [v for v in verdicts if is_hint(v)]
    hints.sort(key=lambda v: v.encaje_perfil, reverse=True)
    return hints[:limit]


# --- Validación / coerción de la respuesta del LLM -------------------------

_REQUIRED_FIELDS = (
    "id",
    "tipo_pagina",
    "elegible_entidades_sin_animo_lucro",
    "territorio_aplica",
    "plazo_vigente",
    "encaje_perfil",
    "titulo_limpio",
    "deadline_iso",
    "resumen_1_linea",
)


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "si", "sí", "yes", "1"}
    return bool(value)


def _coerce_float(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, num))


def _coerce_deadline(value: Any) -> str | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10 or text.lower() in {"null", "none", "n/a"}:
        return None
    return text[:10]


def verdict_from_dict(payload: dict[str, Any], *, modelo: str | None = None) -> GateVerdict:
    """Convierte un objeto del array JSON del LLM en `GateVerdict`.

    Tolerante por diseño: un modelo pequeño puede devolver "true" como string o
    un `encaje_perfil` fuera de rango. Lo que NO se tolera es la ausencia de
    `id` o un `tipo_pagina` desconocido (se degrada a "otro", que no notifica).
    """
    item_id = str(payload.get("id") or payload.get("item_id") or "").strip()
    if not item_id:
        raise ValueError("veredicto sin 'id'")

    tipo = str(payload.get("tipo_pagina", "otro")).strip().lower()
    if tipo not in TIPOS_PAGINA:
        tipo = "otro"

    return GateVerdict(
        item_id=item_id,
        tipo_pagina=tipo,  # type: ignore[arg-type]
        elegible_entidades_sin_animo_lucro=_coerce_bool(
            payload.get("elegible_entidades_sin_animo_lucro")
        ),
        territorio_aplica=_coerce_bool(payload.get("territorio_aplica")),
        plazo_vigente=_coerce_bool(payload.get("plazo_vigente")),
        encaje_perfil=_coerce_float(payload.get("encaje_perfil")),
        titulo_limpio=str(payload.get("titulo_limpio") or "").strip()[:250],
        deadline_iso=_coerce_deadline(payload.get("deadline_iso")),
        resumen_1_linea=str(payload.get("resumen_1_linea") or "").strip()[:300],
        origen="llm",
        modelo=modelo,
    )


# Esquema literal que se inyecta en el prompt del gate. Se mantiene aquí para
# que prompt y dataclass no puedan divergir.
VERDICT_JSON_SCHEMA = """{
  "id": "<el id exacto del item de entrada>",
  "tipo_pagina": "convocatoria_abierta | noticia | portal | servicio | otro",
  "elegible_entidades_sin_animo_lucro": true | false,
  "territorio_aplica": true | false,
  "plazo_vigente": true | false,
  "encaje_perfil": 0.0,
  "titulo_limpio": "<título real de la convocatoria, sin prefijos ni nombre del sitio>",
  "deadline_iso": "YYYY-MM-DD o null",
  "resumen_1_linea": "<una línea, máx 200 caracteres>"
}"""
