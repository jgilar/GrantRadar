"""Builder `from_outline`: fallback cuando NO hay base análoga aceptable.

Genera un DOCX con outline + referencias literales por sección de la taxonomía,
usando el `StarterSelector` (corpus FTS5) para encontrar top-K hits relevantes
por sección.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import structlog

from grant_radar.corpus.base import ALL_SECTION_LABELS, SectionLabel
from grant_radar.crawler.base import Opportunity
from grant_radar.starter import StarterDoc
from grant_radar.starter.docx_builder import build_outline_docx
from grant_radar.starter.markers import build_header_block
from grant_radar.starter.selector import StarterSelector

log = structlog.get_logger(__name__)

# Secciones que tiene sentido outlinedear por defecto (excluimos "otros").
_DEFAULT_OUTLINE_SECTIONS: list[SectionLabel] = [
    s for s in ALL_SECTION_LABELS if s != "otros"
]


async def build_from_outline(
    opp: Opportunity,
    *,
    output_dir: Path,
    db_path: Path,
    sections: list[SectionLabel] | None = None,
    k_per_section: int = 3,
    template_path: Path | None = None,
    selected_chunk_ids: list[int] | None = None,
) -> StarterDoc:
    """Construye un starter doc desde outline con referencias literales del corpus.

    Si `selected_chunk_ids` viene rellenado, usa exactamente esos chunks como
    referencias (curados manualmente por la usuaria desde la dashboard). Si no,
    cae al `selector.top_k_hits_per_section` automático.
    """
    if opp.id is None:
        raise ValueError("opportunity sin id (debe persistirse antes)")

    sections = sections or _DEFAULT_OUTLINE_SECTIONS

    references_per_section: dict[SectionLabel, list] = {}
    all_hits: list = []

    if selected_chunk_ids:
        from grant_radar.corpus.fts import CorpusRepo

        repo = CorpusRepo(db_path)
        hits = await repo.fetch_chunks_by_ids(selected_chunk_ids)
        for h in hits:
            references_per_section.setdefault(h.section_label, []).append(h)
        all_hits = list(hits)
    else:
        selector = StarterSelector(db_path)
        section_hits = await selector.top_k_hits_per_section(
            opp,
            sections=sections,
            k_per_section=k_per_section,
        )
        references_per_section = {sh.section: sh.hits for sh in section_hits}
        all_hits = [h for sh in section_hits for h in sh.hits]

    header_paragraphs = build_header_block(
        opp.title,
        organism=opp.organism,
        deadline=opp.deadline.isoformat() if opp.deadline else None,
        amount_eur=opp.amount_eur,
        mode="from_outline",
        base_label=None,
    )

    output_path = output_dir / f"starter_{opp.id}_from_outline.docx"
    build_outline_docx(
        output_path,
        sections=sections,
        references_per_section=references_per_section,
        header_paragraphs=header_paragraphs,
        template_path=template_path,
    )

    return StarterDoc(
        opportunity_id=opp.id,
        mode="from_outline",
        docx_path=output_path,
        sections_to_modify=list(sections),
        references_used=all_hits,
        diff_summary=None,
        base_document_id=None,
        status="ready",
        generated_at=datetime.now(UTC),
    )
