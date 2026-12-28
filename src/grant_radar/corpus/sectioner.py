"""Detección heurística de secciones + chunking con taxonomía.

Estrategia:
1. Recorre `paragraphs` (StyledParagraph) y agrupa por "secciones" delimitadas
   por headings.
2. Para cada sección, asigna un `SectionLabel` matcheando el título contra
   patrones por categoría (con tolerancia a acentos y mayúsculas).
3. Si una sección no matchea ningún patrón → "otros".
4. Si el body de una sección es muy largo (> MAX_CHARS_PER_CHUNK), se trocea
   en chunks contiguos preservando el `section_label`.

Decisión: NO dependemos del orden ni de los nombres exactos de sección — solo
de patrones léxicos. El usuario puede luego corregir `section_label` a mano
desde la dashboard (M5+).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from grant_radar.corpus.base import ALL_SECTION_LABELS, CorpusChunk, SectionLabel
from grant_radar.corpus.parsers import StyledParagraph

MAX_CHARS_PER_CHUNK = 1500
MIN_CHARS_PER_CHUNK = 50

# Patrones por categoría. El primer match gana. Patterns son regex sobre texto
# normalizado (lowercase + sin acentos).
_SECTION_PATTERNS: dict[SectionLabel, list[str]] = {
    "entidad": [
        r"\b(datos|informacion)\s+(de\s+la\s+)?(entidad|asociacion|fundacion|organizacion)",
        r"\bentidad\s+solicitante\b",
        r"\b(identificacion|ficha)\s+(de\s+la\s+)?entidad\b",
        r"\bdatos\s+de\s+(contacto|la\s+entidad)\b",
        r"\brepresentante\s+legal\b",
    ],
    "mision": [
        r"\bmision\b",
        r"\bvision\b",
        r"\bvalores\b",
        r"\bquienes\s+somos\b",
        r"\bsobre\s+(nosotros|la\s+entidad)\b",
        r"\bhistoria\s+(de\s+la\s+)?(entidad|asociacion)\b",
        r"\btrayectoria\b",
    ],
    "proyecto": [
        r"\bdescripcion\s+(del|de\s+la)\s+(proyecto|programa|actividad)\b",
        r"\b(proyecto|programa)\s+(propuesto|solicitado)\b",
        r"\bdescripcion\s+general\b",
        r"\bnaturaleza\s+(del\s+proyecto|de\s+la\s+actuacion)\b",
        r"\bcontenido\s+(del\s+proyecto|tecnico)\b",
    ],
    "justificacion": [
        r"\bjustificacion\b",
        r"\bnecesidad\s+social\b",
        r"\bproblematica\b",
        r"\b(diagnostico|analisis)\s+(de\s+la\s+)?(situacion|realidad|necesidad)",
        r"\brelevancia\b",
        r"\bcontexto\s+(social|del\s+proyecto)\b",
    ],
    "objetivos": [
        r"\bobjetivos?\s+(generales?|especificos?|del\s+proyecto)?\b",
        r"\bfinalidad\b",
        r"\bmetas?\b",
    ],
    "metodologia": [
        r"\bmetodologia\b",
        r"\bplan\s+(de\s+(accion|trabajo)|operativo)\b",
        r"\bfases\s+(del\s+proyecto|de\s+ejecucion)\b",
        r"\bcronograma\b",
        r"\bcalendario\s+(de\s+actividades|de\s+ejecucion)\b",
        r"\bactividades\b",
    ],
    "presupuesto": [
        r"\bpresupuesto\b",
        r"\bfinanciacion\b",
        r"\bcoste\s+(total|del\s+proyecto)\b",
        r"\bdesglose\s+economico\b",
        r"\bgastos\s+(elegibles|previstos)\b",
        r"\bsubvencion\s+solicitada\b",
        r"\bplan\s+economico\b",
    ],
    "equipo": [
        r"\bequipo\s+(humano|tecnico|de\s+trabajo|del\s+proyecto)\b",
        r"\brecursos\s+humanos\b",
        r"\bpersonal\s+(tecnico|del\s+proyecto)\b",
        r"\bcurriculum\b",
        r"\bperfiles\s+profesionales\b",
        r"\bvoluntariado\b",
    ],
    "impacto": [
        r"\bimpacto\s+(esperado|previsto|social|del\s+proyecto)?\b",
        r"\bbeneficiarios?\b",
        r"\bpoblacion\s+(diana|destinataria|beneficiaria)\b",
        r"\bresultados?\s+(esperados?|previstos?)\b",
        r"\bindicadores?\b",
    ],
    "evaluacion": [
        r"\bevaluacion\b",
        r"\bseguimiento\s+(y\s+evaluacion)?\b",
        r"\bplan\s+de\s+evaluacion\b",
        r"\bsistemas?\s+de\s+control\b",
    ],
    "otros": [],  # fallback
}


def _normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def classify_heading(heading_text: str) -> SectionLabel:
    """Devuelve el `SectionLabel` que mejor matchea el heading."""
    norm = _normalize(heading_text)
    for label, patterns in _SECTION_PATTERNS.items():
        for pattern in patterns:
            if re.search(pattern, norm):
                return label  # type: ignore[return-value]
    return "otros"


def _chunk_text(text: str, max_chars: int = MAX_CHARS_PER_CHUNK) -> list[str]:
    """Trocea texto largo en chunks <= max_chars, intentando cortar en límites de oración."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    chunks: list[str] = []
    cursor = 0
    while cursor < len(text):
        end = min(cursor + max_chars, len(text))
        if end < len(text):
            # Buscar fin de oración hacia atrás para cortar limpio.
            window = text[cursor:end]
            for separator in (". ", ".\n", "? ", "! ", "\n\n"):
                idx = window.rfind(separator)
                if idx > max_chars // 2:
                    end = cursor + idx + len(separator)
                    break
        chunk = text[cursor:end].strip()
        if chunk:
            chunks.append(chunk)
        cursor = end
    return chunks


def section_paragraphs(paragraphs: Iterable[StyledParagraph]) -> list[CorpusChunk]:
    """Agrupa paragraphs en chunks etiquetados por SectionLabel.

    Algoritmo: cada heading abre una nueva sección. El body se acumula hasta el
    siguiente heading; si supera MAX_CHARS_PER_CHUNK, se trocea preservando label.
    """
    chunks: list[CorpusChunk] = []
    current_label: SectionLabel = "otros"
    current_title: str | None = None
    current_body: list[str] = []
    chunk_index = 0

    def flush() -> None:
        nonlocal chunk_index, current_body
        if not current_body:
            return
        joined = "\n\n".join(current_body).strip()
        if len(joined) < MIN_CHARS_PER_CHUNK:
            current_body = []
            return
        for piece in _chunk_text(joined):
            chunks.append(
                CorpusChunk(
                    section_label=current_label,
                    section_title=current_title,
                    chunk_index=chunk_index,
                    text=piece,
                )
            )
            chunk_index += 1
        current_body = []

    for para in paragraphs:
        if para.is_heading:
            flush()
            current_label = classify_heading(para.text)
            current_title = para.text
        else:
            current_body.append(para.text)
    flush()

    return chunks


__all__ = [
    "ALL_SECTION_LABELS",
    "MAX_CHARS_PER_CHUNK",
    "MIN_CHARS_PER_CHUNK",
    "classify_heading",
    "section_paragraphs",
]
