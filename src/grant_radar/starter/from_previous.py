"""Builder `from_previous`: clona una solicitud pasada y mete marcadores
[COPILOT:...] solo donde la usuaria/sistema decide modificar.

Dos modos:
- `exact`: convocatoria recurrente. Solo modifica las secciones que la usuaria
  marca explícitamente. Si hay diff_summary del diff_engine, lo inyecta como
  cabecera y razona los marcadores con el cambio detectado (importe ↑, plazo
  movido, requisito nuevo) en su sección lógica.
- `analogous`: convocatoria nueva con base análoga (no exactamente la misma).
  Mismas secciones marcadas que en `exact`, PERO además marca agresivamente
  `entidad`, `presupuesto` y `equipo` por defecto, ya que esos datos siempre
  cambian entre convocatorias distintas.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import structlog

from grant_radar.corpus.base import SectionLabel
from grant_radar.crawler.base import Opportunity
from grant_radar.diff_engine.change_summary import ConvocatoriaDiff
from grant_radar.starter import StarterDoc, StarterMode
from grant_radar.starter.docx_builder import clone_docx_with_markers
from grant_radar.starter.markers import (
    build_diff_summary_block,
    build_header_block,
)

log = structlog.get_logger(__name__)


# Secciones que SIEMPRE deben revisarse en modo analogous (la base es de
# distinta convocatoria, así que datos clave casi seguro cambian).
_ANALOGOUS_FORCED_SECTIONS: tuple[SectionLabel, ...] = (
    "entidad",
    "presupuesto",
    "equipo",
    "objetivos",
)


def _diff_marker_for_section(
    section: SectionLabel, diff: ConvocatoriaDiff | None
) -> str | None:
    """Si el diff_engine detectó cambios atribuibles a esta sección, devuelve
    el texto del marker COPILOT con la razón concreta."""
    if diff is None:
        return None
    if section == "presupuesto" and diff.amount_changed:
        old, new = diff.amount_changed
        arrow = "↑" if new > old else "↓"
        return (
            f"[COPILOT: redacta — importe cambia {arrow} "
            f"{old:,}€ → {new:,}€ respecto al año anterior]".replace(",", ".")
        )
    if section in {"metodologia", "evaluacion"} and diff.deadline_changed:
        old_d, new_d = diff.deadline_changed
        return f"[COPILOT: redacta — plazo: {old_d} → {new_d}, ajusta cronograma]"
    if section in {"justificacion", "objetivos"} and diff.new_requirements:
        first = diff.new_requirements[0][:120]
        return f"[COPILOT: redacta — nuevo requisito a cubrir: {first}…]"
    return None


async def _resolve_base_document_path(
    base_document_id: int, db_path: Path
) -> tuple[Path, str | None]:
    """Devuelve (file_path, title) del documento del corpus."""
    from grant_radar.storage.db import connect

    async with connect(db_path) as conn:
        cursor = await conn.execute(
            "SELECT file_path, title, year FROM corpus_documents WHERE id = ?",
            (base_document_id,),
        )
        row = await cursor.fetchone()
    if row is None:
        raise ValueError(f"corpus_document #{base_document_id} no existe")
    label = (
        f"{row['title'] or '(sin título)'} ({row['year'] or '?'})"
        if row["year"]
        else (row["title"] or "(sin título)")
    )
    return Path(row["file_path"]), label


async def build_from_previous(
    opp: Opportunity,
    *,
    base_document_id: int,
    sections_to_modify: list[SectionLabel],
    mode: StarterMode = "from_previous_exact",
    diff_summary: ConvocatoriaDiff | None = None,
    output_dir: Path,
    db_path: Path,
) -> StarterDoc:
    """Construye un starter doc clonando la solicitud pasada referenciada por
    `base_document_id`."""
    if mode not in ("from_previous_exact", "from_previous_analogous"):
        raise ValueError(f"modo inválido para from_previous: {mode}")
    if opp.id is None:
        raise ValueError("opportunity sin id (debe persistirse antes)")

    base_path, base_label = await _resolve_base_document_path(
        base_document_id, db_path
    )

    sections_set: set[SectionLabel] = set(sections_to_modify)
    if mode == "from_previous_analogous":
        sections_set.update(_ANALOGOUS_FORCED_SECTIONS)

    # Construir mapping seccion → texto_marker contextualizado.
    section_marker_text: dict[SectionLabel, str] = {}
    for sec in sections_set:
        diff_text = _diff_marker_for_section(sec, diff_summary)
        if diff_text is not None:
            section_marker_text[sec] = diff_text
        elif mode == "from_previous_analogous" and sec in _ANALOGOUS_FORCED_SECTIONS:
            section_marker_text[sec] = (
                f"[COPILOT: redacta — base de distinta convocatoria; "
                f"verifica {sec} para esta nueva]"
            )
        # En exact sin diff_text, dejamos el default genérico del builder.

    # Header + diff summary block.
    header_paragraphs = build_header_block(
        opp.title,
        organism=opp.organism,
        deadline=opp.deadline.isoformat() if opp.deadline else None,
        amount_eur=opp.amount_eur,
        mode=mode,
        base_label=base_label,
    )
    diff_paragraphs = (
        build_diff_summary_block(diff_summary.summary_human)
        if diff_summary is not None and diff_summary.has_changes
        else None
    )

    output_path = output_dir / f"starter_{opp.id}_{mode}.docx"
    clone_docx_with_markers(
        base_path,
        output_path,
        sections_to_modify=sections_set,
        section_marker_text=section_marker_text,
        header_paragraphs=header_paragraphs,
        diff_summary_paragraphs=diff_paragraphs,
    )

    return StarterDoc(
        opportunity_id=opp.id,
        mode=mode,
        docx_path=output_path,
        sections_to_modify=list(sections_set),
        references_used=[],
        diff_summary=diff_summary,
        base_document_id=base_document_id,
        status="ready",
        generated_at=datetime.now(UTC),
    )
