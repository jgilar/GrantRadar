"""Selector top-K sobre el corpus para preparar starter docs.

Dos vistas (decisión arquitectónica del plan):

1. `top_k_hits_per_section()` — granular: para cada sección de la taxonomía
   devuelve los top-K chunks más relevantes. Usado por `from_outline` (modo
   raro: convocatoria genuinamente nueva sin análoga).

2. `top_k_full_documents()` — agregado: top-K solicitudes pasadas completas,
   ordenadas por suma BM25 de sus chunks. Usado por `from_previous_analogous`
   (el caso real para el ~70-80% de "nuevas con análoga").
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from grant_radar.corpus.base import (
    ALL_SECTION_LABELS,
    CorpusDocumentHit,
    CorpusHit,
    SectionLabel,
)
from grant_radar.corpus.fts import CorpusRepo
from grant_radar.crawler.base import Opportunity


@dataclass
class SectionHits:
    section: SectionLabel
    hits: list[CorpusHit]


def opportunity_query(opp: Opportunity) -> str:
    """Construye query natural para FTS5 desde una Opportunity.

    Estrategia simple: título + organismo. raw_text se omite (suele ser ruido).
    """
    parts = [opp.title]
    if opp.organism:
        parts.append(opp.organism)
    return " ".join(parts)


class StarterSelector:
    """Fachada read-only sobre CorpusRepo para alimentar starter builders."""

    def __init__(self, db_path: Path) -> None:
        self.repo = CorpusRepo(db_path)

    async def top_k_hits_per_section(
        self,
        opp: Opportunity,
        *,
        sections: list[SectionLabel] | None = None,
        k_per_section: int = 3,
        year_range: tuple[int | None, int | None] | None = None,
    ) -> list[SectionHits]:
        """Para cada sección, devuelve los top-K chunks más relevantes."""
        sections = sections or list(ALL_SECTION_LABELS)
        query = opportunity_query(opp)
        result: list[SectionHits] = []
        for section in sections:
            if section == "otros":
                continue
            hits = await self.repo.search_chunks(
                query,
                sections=[section],
                year_range=year_range,
                k=k_per_section,
            )
            if hits:
                result.append(SectionHits(section=section, hits=hits))
        return result

    async def top_k_full_documents(
        self,
        opp: Opportunity,
        *,
        k: int = 5,
        year_range: tuple[int | None, int | None] | None = None,
        organism: str | None = None,
        theme: str | None = None,
    ) -> list[CorpusDocumentHit]:
        """Top-K solicitudes pasadas similares (BM25 agregado por documento)."""
        query = opportunity_query(opp)
        # Si la opportunity tiene organismo y no se pasó filtro explícito, lo
        # NO usamos como filtro hard — solo lo metemos en la query (BM25 lo pondera).
        # Razón: el organismo de una nueva convocatoria a menudo es distinto al
        # del análogo histórico (ej. Generalitat → Junta), y filtrar hard descarta
        # análogos válidos.
        return await self.repo.search_documents(
            query,
            year_range=year_range,
            organism=organism,
            theme=theme,
            k=k,
        )
