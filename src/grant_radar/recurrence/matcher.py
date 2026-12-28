"""Matcher de opportunities contra el histórico de SQLite.

Si una opp **no matchea ninguna entrada del tracker.yaml**, todavía puede ser
recurrente: el sistema puede haberla detectado el año pasado sin que la usuaria
la hubiera añadido al tracker.yaml. Este matcher buscan parecidos en
`opportunities` por (organism + título normalizado).

La similitud se basa en SequenceMatcher de difflib (rápido, sin deps externas).
Threshold conservador (>=0.65 título + organism igual) para evitar falsos
positivos. La usuaria puede confirmar/forzar matches dudosos desde la dashboard.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from grant_radar.crawler.base import Opportunity
from grant_radar.enrichment.content_fetcher import is_weak_title
from grant_radar.storage.db import connect

TITLE_SIMILARITY_THRESHOLD = 0.65
HIGH_CONFIDENCE_THRESHOLD = 0.85


@dataclass
class HistoricalMatch:
    candidate_id: int
    candidate_title: str
    candidate_year: int | None
    candidate_detected_at: datetime
    similarity: float            # 0..1


def _normalize(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def title_similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def _extract_year_from_title(title: str) -> int | None:
    import re

    matches = re.findall(r"(?<!\d)(20\d{2})(?!\d)", title)
    if matches:
        return max(int(m) for m in matches)
    return None


async def find_similar_in_history(
    opp: Opportunity,
    db_path: Path,
    *,
    threshold: float = TITLE_SIMILARITY_THRESHOLD,
    exclude_self: bool = True,
    max_candidates: int = 50,
    detected_before: datetime | None = None,
) -> HistoricalMatch | None:
    """Busca la opportunity histórica más similar, por (organismo + título).

    Dos guardas que el sembrado de la fase 1 demostró imprescindibles:

    - `detected_before`: el histórico es lo detectado ANTES de este run. Sin
      esto las opportunities del propio run se matcheaban entre sí (se
      persisten antes de clasificarse), y 100 de 227 salieron marcadas como
      recurrentes.
    - Título genérico u organismo desconocido → no se intenta el match. Dos
      títulos "disposicion" dan similitud 1.0 sin tener nada que ver, y sin
      organismo la consulta degeneraba en "compárate con las últimas 50".
    """
    if not opp.organism:
        return None
    if is_weak_title(opp.title):
        return None

    candidates_sql = """
        SELECT id, title, organism, detected_at
        FROM opportunities
        WHERE lower(coalesce(organism, '')) = lower(?)
    """
    params: list[Any] = [opp.organism]

    if exclude_self and opp.id is not None:
        candidates_sql += " AND id != ?"
        params.append(opp.id)

    if detected_before is not None:
        candidates_sql += " AND detected_at < ?"
        params.append(detected_before.isoformat())

    candidates_sql += " ORDER BY detected_at DESC LIMIT ?"
    params.append(max_candidates)

    async with connect(db_path) as conn:
        cursor = await conn.execute(candidates_sql, params)
        rows = await cursor.fetchall()

    best: HistoricalMatch | None = None
    for row in rows:
        sim = title_similarity(opp.title, row["title"])
        if sim < threshold:
            continue
        if best is None or sim > best.similarity:
            year = _extract_year_from_title(row["title"])
            best = HistoricalMatch(
                candidate_id=row["id"],
                candidate_title=row["title"],
                candidate_year=year,
                candidate_detected_at=datetime.fromisoformat(row["detected_at"]),
                similarity=sim,
            )

    return best
