"""Resumen humano de cambios entre dos convocatorias.

Toma el texto de la convocatoria del año N-1 y la del año N (extraídos por
`crawler.extractor`) y produce un `ConvocatoriaDiff` con cambios estructurados
que la dashboard muestra a la usuaria, y que `starter.from_previous` usa para
inyectar marcadores `[COPILOT: revisar — cambio: ...]` en las secciones
afectadas.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from grant_radar.corpus.metadata import extract_amount
from grant_radar.crawler.extractor import (
    extract_deadline,
    extract_eligible_lines,
)
from grant_radar.diff_engine.pdf_diff import (
    TextDiffResult,
    added_blocks,
    diff_texts,
    removed_blocks,
)


@dataclass
class ConvocatoriaDiff:
    """Resumen estructurado de los cambios entre año N-1 y año N."""

    amount_changed: tuple[int, int] | None = None       # (viejo, nuevo)
    deadline_changed: tuple[date | None, date | None] | None = None
    new_requirements: list[str] = field(default_factory=list)
    removed_requirements: list[str] = field(default_factory=list)
    added_eligible_lines: list[str] = field(default_factory=list)
    removed_eligible_lines: list[str] = field(default_factory=list)
    n_added_blocks: int = 0
    n_removed_blocks: int = 0
    n_replaced_blocks: int = 0
    summary_human: str = ""

    @property
    def has_changes(self) -> bool:
        return any(
            (
                self.amount_changed is not None,
                self.deadline_changed is not None,
                bool(self.new_requirements),
                bool(self.removed_requirements),
                bool(self.added_eligible_lines),
                bool(self.removed_eligible_lines),
                self.n_added_blocks > 0,
                self.n_removed_blocks > 0,
                self.n_replaced_blocks > 0,
            )
        )


_REQUIREMENT_HINT_RE = re.compile(
    r"\b(requisito|deber[áa]n|elegibilidad|condici[oó]n|criterio|deber[áa])\b",
    re.IGNORECASE,
)


def _extract_requirement_lines(blocks: list[str]) -> list[str]:
    """De una lista de bloques, devuelve los que parecen requisitos."""
    out: list[str] = []
    for b in blocks:
        for line in b.split("\n"):
            line = line.strip()
            if 30 <= len(line) <= 400 and _REQUIREMENT_HINT_RE.search(line):
                out.append(line)
    return out


def _format_amount(amount: int | None) -> str:
    if amount is None:
        return "—"
    return f"{amount:,}€".replace(",", ".")


def _format_date(d: date | None) -> str:
    return d.isoformat() if d else "—"


def _build_human_summary(diff: ConvocatoriaDiff) -> str:
    lines: list[str] = []
    if diff.amount_changed:
        old, new = diff.amount_changed
        arrow = "↑" if new > old else "↓"
        lines.append(
            f"Importe {arrow} {_format_amount(old)} → {_format_amount(new)}"
        )
    if diff.deadline_changed:
        old_d, new_d = diff.deadline_changed
        lines.append(f"Plazo: {_format_date(old_d)} → {_format_date(new_d)}")
    if diff.new_requirements:
        lines.append(f"{len(diff.new_requirements)} requisito(s) nuevo(s):")
        for r in diff.new_requirements[:3]:
            lines.append(f"  + {r[:160]}")
    if diff.removed_requirements:
        lines.append(f"{len(diff.removed_requirements)} requisito(s) retirado(s).")
    if diff.added_eligible_lines:
        lines.append(
            f"{len(diff.added_eligible_lines)} línea(s) elegible(s) nueva(s):"
        )
        for line_text in diff.added_eligible_lines[:3]:
            lines.append(f"  + {line_text[:160]}")
    if diff.removed_eligible_lines:
        lines.append(
            f"{len(diff.removed_eligible_lines)} línea(s) elegible(s) retirada(s)."
        )
    if not lines:
        if diff.n_added_blocks or diff.n_removed_blocks or diff.n_replaced_blocks:
            lines.append(
                f"Cambios menores: +{diff.n_added_blocks} bloque(s), "
                f"-{diff.n_removed_blocks}, ~{diff.n_replaced_blocks}"
            )
        else:
            lines.append("Sin cambios significativos detectados.")
    return "\n".join(lines)


def summarize_changes(old_text: str, new_text: str) -> ConvocatoriaDiff:
    """Compara dos versiones de la convocatoria y produce un ConvocatoriaDiff."""
    diff = ConvocatoriaDiff()

    # Diff bruto a nivel de bloque
    text_diff: TextDiffResult = diff_texts(old_text, new_text)
    diff.n_added_blocks = text_diff.n_added_blocks
    diff.n_removed_blocks = text_diff.n_removed_blocks
    diff.n_replaced_blocks = text_diff.n_replaced_blocks

    # 1. Importe
    old_amount = extract_amount(old_text)
    new_amount = extract_amount(new_text)
    if old_amount is not None and new_amount is not None and old_amount != new_amount:
        diff.amount_changed = (old_amount, new_amount)

    # 2. Plazo
    old_deadline = extract_deadline(old_text)
    new_deadline = extract_deadline(new_text)
    if old_deadline != new_deadline and (old_deadline or new_deadline):
        diff.deadline_changed = (old_deadline, new_deadline)

    # 3. Requisitos (de los bloques añadidos/eliminados)
    diff.new_requirements = _extract_requirement_lines(added_blocks(text_diff))
    diff.removed_requirements = _extract_requirement_lines(removed_blocks(text_diff))

    # 4. Líneas elegibles
    old_lines = set(extract_eligible_lines(old_text))
    new_lines = set(extract_eligible_lines(new_text))
    diff.added_eligible_lines = sorted(new_lines - old_lines)
    diff.removed_eligible_lines = sorted(old_lines - new_lines)

    # 5. Resumen humano
    diff.summary_human = _build_human_summary(diff)
    return diff
