"""Construcción de DOCX del starter doc.

Tres operaciones primitivas:

1. `clone_docx_with_markers`: copia un DOCX base y mete marcadores [COPILOT:...]
   al inicio de las secciones que la usuaria pidió modificar. Usado por
   `from_previous` (exact y analogous).

2. `build_outline_docx`: crea un DOCX desde cero con outline (un heading por
   sección de la taxonomía) + referencias literales por sección. Usado por
   `from_outline` cuando no hay base análoga aceptable.

3. `prepend_header`: inserta un bloque de cabecera con metadata de la
   convocatoria al inicio de cualquier DOCX generado.

Diseño: NO replicamos una librería de manipulación DOCX. Usamos python-docx
como caja negra. Si la plantilla de la ONG existe en `data/templates/
plantilla_ong.docx`, la usamos como esqueleto base para `build_outline_docx`;
si no, generamos un esqueleto genérico decente.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

import structlog

from grant_radar.corpus.base import (
    ALL_SECTION_LABELS,
    CorpusHit,
    SectionLabel,
)

log = structlog.get_logger(__name__)


SECTION_DISPLAY_NAMES: dict[SectionLabel, str] = {
    "entidad": "Datos de la entidad",
    "mision": "Misión y visión",
    "proyecto": "Descripción del proyecto",
    "justificacion": "Justificación del proyecto",
    "objetivos": "Objetivos generales y específicos",
    "metodologia": "Metodología y cronograma",
    "presupuesto": "Presupuesto",
    "equipo": "Equipo humano",
    "impacto": "Impacto y beneficiarios",
    "evaluacion": "Plan de evaluación",
    "otros": "Otros",
}


# === Heuristic: clasificar headings (reusa lógica del sectioner) ===

def _normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def _classify_heading(text: str) -> SectionLabel:
    # Lazy import para no acoplar starter <- corpus.sectioner.
    from grant_radar.corpus.sectioner import classify_heading

    return classify_heading(text)


# === Operación 1: clone con markers ===

def clone_docx_with_markers(
    base_path: Path,
    output_path: Path,
    *,
    sections_to_modify: set[SectionLabel],
    section_marker_text: dict[SectionLabel, str] | None = None,
    header_paragraphs: list[str] | None = None,
    diff_summary_paragraphs: list[str] | None = None,
) -> Path:
    """Lee `base_path` (DOCX), inserta `[COPILOT:...]` al inicio de cada sección
    cuyo heading matchee un `SectionLabel` en `sections_to_modify`, y guarda
    el resultado en `output_path`.

    `section_marker_text[label]` sobreescribe el texto del marker para esa
    sección (útil para inyectar la razón concreta del diff_engine).
    """
    from docx import Document  # type: ignore[import-untyped]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document(str(base_path))
    section_marker_text = section_marker_text or {}

    # 1. Header al inicio (insertado antes del primer paragraph).
    new_header_paragraphs: list[str] = []
    if header_paragraphs:
        new_header_paragraphs.extend(header_paragraphs)
        new_header_paragraphs.append("")  # separador
    if diff_summary_paragraphs:
        new_header_paragraphs.extend(diff_summary_paragraphs)
        new_header_paragraphs.append("")

    if new_header_paragraphs:
        first_existing = doc.paragraphs[0] if doc.paragraphs else None
        for line in reversed(new_header_paragraphs):
            new_p = doc.add_paragraph(line)
            # Mover el nuevo paragraph al inicio.
            if first_existing is not None:
                first_existing._element.addprevious(new_p._element)

    # 2. Detectar headings en el body y meter [COPILOT:...] tras los que
    #    correspondan a `sections_to_modify`.
    body_paragraphs = list(doc.paragraphs)
    n_marked = 0
    for p in body_paragraphs:
        style_name = (p.style.name or "").lower() if p.style else ""
        if not (style_name.startswith("heading") or style_name.startswith("título")):
            continue
        text = (p.text or "").strip()
        if not text:
            continue
        label = _classify_heading(text)
        if label not in sections_to_modify:
            continue
        marker_text = section_marker_text.get(
            label,
            "[COPILOT: redacta — sección marcada como modificable]",
        )
        if not marker_text.startswith("["):
            marker_text = f"[COPILOT: {marker_text}]"
        # Insertar un paragraph nuevo INMEDIATAMENTE después del heading.
        new_p = doc.add_paragraph(marker_text)
        p._element.addnext(new_p._element)
        n_marked += 1

    doc.save(str(output_path))
    log.info(
        "starter.docx.cloned",
        base=str(base_path),
        output=str(output_path),
        n_sections_marked=n_marked,
    )
    return output_path


# === Operación 2: outline desde plantilla o esqueleto genérico ===

def _ong_template_path() -> Path | None:
    """Devuelve la ruta a la plantilla de la ONG si existe."""
    from grant_radar.config.settings import PROJECT_ROOT

    candidate = PROJECT_ROOT / "data" / "templates" / "plantilla_ong.docx"
    return candidate if candidate.exists() else None


def build_outline_docx(
    output_path: Path,
    *,
    sections: list[SectionLabel] | None = None,
    references_per_section: dict[SectionLabel, list[CorpusHit]] | None = None,
    header_paragraphs: list[str] | None = None,
    template_path: Path | None = None,
) -> Path:
    """Crea un DOCX con outline + referencias literales por sección.

    Si hay plantilla ONG (data/templates/plantilla_ong.docx), úsala como base
    (preserva estilos). Si no, esqueleto genérico.
    """
    from docx import Document  # type: ignore[import-untyped]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    sections = sections or [s for s in ALL_SECTION_LABELS if s != "otros"]
    references_per_section = references_per_section or {}

    template = template_path or _ong_template_path()
    if template:
        log.info("starter.outline.using_template", template=str(template))
        doc = Document(str(template))
        # Añadir contenido al final de la plantilla.
    else:
        log.info("starter.outline.using_generic_skeleton")
        doc = Document()

    # Header
    if header_paragraphs:
        for line in header_paragraphs:
            doc.add_paragraph(line)
        doc.add_paragraph("")

    # Una sección por SectionLabel
    for label in sections:
        display = SECTION_DISPLAY_NAMES.get(label, label.title())
        doc.add_heading(display, level=1)
        # Marker COPILOT
        doc.add_paragraph(f"[COPILOT: redacta esta sección — {display.lower()}]")
        # Referencias literales
        hits = references_per_section.get(label, [])
        if hits:
            doc.add_paragraph("Referencias de memorias previas:")
            for hit in hits:
                cite = f"[{hit.document_year or '?'} · {hit.document_title or hit.document_id}]"
                doc.add_paragraph(f"{cite} {hit.text}")
        else:
            doc.add_paragraph("[REVISAR: sin referencias previas para esta sección]")
        doc.add_paragraph("")  # separador

    doc.save(str(output_path))
    log.info(
        "starter.outline.built",
        output=str(output_path),
        n_sections=len(sections),
        n_references=sum(len(v) for v in references_per_section.values()),
    )
    return output_path


# === Helper público por si en M5 alguien quiere prepender un header ad-hoc ===

def detect_sections_in_docx(docx_path: Path) -> list[SectionLabel]:
    """Lista las SectionLabel presentes en un DOCX. Útil para mostrar a la
    usuaria qué secciones puede marcar como "modificar"."""
    from docx import Document  # type: ignore[import-untyped]

    doc = Document(str(docx_path))
    found: list[SectionLabel] = []
    seen: set[SectionLabel] = set()
    for p in doc.paragraphs:
        style_name = (p.style.name or "").lower() if p.style else ""
        if not (style_name.startswith("heading") or style_name.startswith("título")):
            continue
        text = (p.text or "").strip()
        if not text:
            continue
        label = _classify_heading(text)
        if label not in seen:
            seen.add(label)
            found.append(label)
    return found


__all__ = [
    "SECTION_DISPLAY_NAMES",
    "build_outline_docx",
    "clone_docx_with_markers",
    "detect_sections_in_docx",
]
