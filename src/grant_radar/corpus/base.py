"""Tipos base del corpus + taxonomía de secciones."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

# Taxonomía de secciones que reconocemos en memorias/solicitudes de subvención.
# Si una sección no encaja en ninguna categoría, va a "otros".
SectionLabel = Literal[
    "entidad",          # datos de la entidad solicitante (CIF, dirección, representante)
    "mision",           # misión, visión, valores, historia
    "proyecto",         # descripción del proyecto / programa propuesto
    "justificacion",    # justificación de la necesidad social
    "presupuesto",      # presupuesto desglosado, financiación
    "equipo",           # personal técnico, currículos, RR.HH.
    "impacto",          # impacto previsto, beneficiarios, indicadores
    "objetivos",        # objetivos generales y específicos
    "metodologia",      # metodología, fases, cronograma
    "evaluacion",       # plan de evaluación, seguimiento
    "otros",            # cajón de sastre
]

ALL_SECTION_LABELS: list[SectionLabel] = [
    "entidad", "mision", "proyecto", "justificacion", "presupuesto",
    "equipo", "impacto", "objetivos", "metodologia", "evaluacion", "otros",
]


SupportedMime = Literal["pdf", "docx", "odt"]


@dataclass
class CorpusChunk:
    """Fragmento de un documento del corpus, anclado a una sección."""

    section_label: SectionLabel
    text: str
    chunk_index: int
    section_title: str | None = None  # heading literal del documento, si lo había
    id: int | None = None
    document_id: int | None = None

    @property
    def n_chars(self) -> int:
        return len(self.text)


@dataclass
class CorpusDocument:
    """Documento parseado del corpus con metadata + chunks."""

    file_path: Path
    file_name: str
    file_hash: str
    mime_type: SupportedMime
    raw_text: str
    chunks: list[CorpusChunk] = field(default_factory=list)
    title: str | None = None
    year: int | None = None
    organism: str | None = None
    theme: str | None = None
    convocatoria_id: str | None = None
    amount_eur: int | None = None
    last_modified_at: datetime | None = None
    id: int | None = None

    @property
    def n_chars(self) -> int:
        return len(self.raw_text)


@dataclass
class CorpusHit:
    """Resultado de búsqueda FTS5 sobre el corpus."""

    chunk_id: int
    document_id: int
    section_label: SectionLabel
    text: str
    bm25_score: float
    document_title: str | None
    document_year: int | None
    document_organism: str | None
    document_theme: str | None


@dataclass
class CorpusDocumentHit:
    """Resultado agregado: documento completo, ordenado por suma BM25 de sus chunks."""

    document_id: int
    title: str | None
    year: int | None
    organism: str | None
    theme: str | None
    file_path: str
    score: float
    n_matching_chunks: int
