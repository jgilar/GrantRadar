"""Traza del embudo de descubrimiento: dónde se pierde cada convocatoria.

Los contadores que ya se emiten al log (`bdns.details.done`,
`gate.prefilter.done`, `orchestrator.gate.done`) dicen CUÁNTAS cayeron en cada
etapa, pero no CUÁLES. Para auditar la cobertura contra una lista de
convocatorias que deberían aparecer hace falta lo segundo: sin esto solo se
puede afirmar cuántas hay, no cuáles faltan ni en qué punto se perdieron.

Dos decisiones de diseño que conviene no deshacer:

1. **Apagada por defecto.** Sin `GRANT_TRACE_PATH` en el entorno, `record()` es un
   `return` y no se acumula nada. La traza es una herramienta de auditoría, no
   una función del producto, y no debe costar memoria en el job de cada noche.

2. **Alcanzable sin enhebrar parámetros.** El crawler de BDNS descarta
   convocatorias que nunca llegan a ser `Opportunity` —se caen entre el listado
   y el detalle—, así que la traza tiene que poder escribirse desde dentro del
   crawler. Pasarla por la firma obligaría a tocar `build_bdns_crawler`,
   `discover`, `_fetch_details` y sus tests para algo que está apagado en
   producción. Se sigue el patrón que ya usa `observability.metrics`.

El fichero de salida es JSONL, una línea por convocatoria, claveada por código
BDNS cuando lo hay y por URL cuando no.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

TRACE_PATH_ENV = "GRANT_TRACE_PATH"

_CODIGO_EN_URL_RE = re.compile(r"/convocatoria/(\d+)")

# Etapas en el orden del embudo. El orden importa: `lost_at` devuelve la primera
# que registró un descarte, y para eso tiene que saber cuál va antes de cuál.
STAGES: tuple[str, ...] = ("crawler", "prefilter", "gate", "deadline", "notify")

# Las que pueden tirar una convocatoria. `deadline` NO está, y es deliberado:
# `resolve_deadlines` no descarta nunca —lo que se queda sin fecha sigue camino
# al correo, a su bloque «sin confirmar»—, así que contar un `sin_plazo` como
# pérdida mezclaría el éxito parcial aceptable con el fallo de cobertura, que es
# justo lo que la auditoría tiene que mantener separado.
DROPPING_STAGES: tuple[str, ...] = ("crawler", "prefilter", "gate", "notify")

# Valor de `resultado` que significa "siguió adelante" en cada etapa.
_PASSED: frozenset[str] = frozenset({"aceptada", "kept", "notificable", "enviada"})


def trace_key(url: str | None, *, codigo: str | None = None) -> str:
    """Clave estable de una convocatoria: el código BDNS si lo hay, si no la URL.

    Que sea estable entre etapas es todo el propósito: el crawler solo tiene el
    código, el pre-filtro y el gate solo tienen la `Opportunity` con su URL, y
    las dos cosas tienen que caer en la misma fila del volcado.
    """
    if codigo:
        return f"bdns:{codigo}"
    match = _CODIGO_EN_URL_RE.search(url or "")
    if match is not None:
        return f"bdns:{match.group(1)}"
    return url or "sin-url"


def lost_at(row: dict[str, Any]) -> str | None:
    """Etapa en la que se perdió la convocatoria, o None si llegó al correo.

    Quedarse sin plazo no cuenta: ver `DROPPING_STAGES`.
    """
    for stage in DROPPING_STAGES:
        data = row.get(stage)
        if not isinstance(data, dict):
            continue
        resultado = data.get("resultado")
        if resultado is not None and resultado not in _PASSED:
            return stage
    return None


class RunTrace:
    """Acumulador de la traza de un run. Inerte si no tiene ruta de salida."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._rows: dict[str, dict[str, Any]] = {}

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def record(self, key: str, stage: str, **fields: Any) -> None:
        """Anota el paso de una convocatoria por una etapa.

        Las etapas no se pisan entre sí: cada una vive en su propia clave del
        objeto. Dentro de una etapa, una segunda llamada actualiza los campos
        (el gate escribe el veredicto y luego el resultado de `is_notifiable`).
        """
        if self.path is None:
            return
        row = self._rows.setdefault(key, {"key": key})
        stage_data = row.setdefault(stage, {})
        if isinstance(stage_data, dict):
            stage_data.update(fields)

    def rows(self) -> list[dict[str, Any]]:
        return [
            {**row, "perdida_en": lost_at(row)}
            for _, row in sorted(self._rows.items())
        ]

    def dump(self) -> int:
        """Vuelca a JSONL. Devuelve cuántas filas escribió (0 si está apagada).

        No levanta nunca: la traza es un instrumento de medida y no puede
        tumbar el run que está midiendo.
        """
        if self.path is None:
            return 0
        rows = self.rows()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False, default=str))
                    handle.write("\n")
        except OSError as exc:
            log.warning("trace.dump.error", path=str(self.path), error=str(exc))
            return 0
        log.info("trace.dump.done", path=str(self.path), filas=len(rows))
        return len(rows)


_current: RunTrace | None = None


def trace() -> RunTrace:
    """La traza del proceso. Se configura sola desde `GRANT_TRACE_PATH`."""
    global _current
    if _current is None:
        raw = os.environ.get(TRACE_PATH_ENV, "").strip()
        _current = RunTrace(Path(raw) if raw else None)
    return _current


def reset_trace(path: Path | None = None) -> RunTrace:
    """Reemplaza la traza actual. Para los tests y para un segundo run."""
    global _current
    _current = RunTrace(path)
    return _current


__all__ = [
    "DROPPING_STAGES",
    "STAGES",
    "TRACE_PATH_ENV",
    "RunTrace",
    "lost_at",
    "reset_trace",
    "trace",
    "trace_key",
]
