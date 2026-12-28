"""Generación de starter docs (Word) para Copilot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from grant_radar.corpus.base import CorpusHit, SectionLabel
from grant_radar.diff_engine.change_summary import ConvocatoriaDiff

StarterMode = Literal["from_previous_exact", "from_previous_analogous", "from_outline"]


@dataclass
class StarterDoc:
    """Producto del builder. La row en SQLite refleja este shape."""

    opportunity_id: int
    mode: StarterMode
    docx_path: Path
    sections_to_modify: list[SectionLabel] = field(default_factory=list)
    references_used: list[CorpusHit] = field(default_factory=list)
    diff_summary: ConvocatoriaDiff | None = None
    base_document_id: int | None = None
    status: Literal["pending", "building", "ready", "presented", "discarded"] = "ready"
    generated_at: datetime | None = None
    id: int | None = None
