"""Selección automática de la memoria base para una nueva opportunity.

No usa LLM — solo BM25 sobre el corpus + lookup por `previous_year_match_id`
en la tabla `corpus_to_opp`. Esto permite ejecutar el finder por cada opp
filtrada en `discovery_daily` sin coste, y ofrecer la memoria sugerida en el
dashboard antes de que el usuario decida generar el borrador.

Niveles de confianza:

- "high":   hay una memoria explícitamente vinculada a la opp histórica
            (`corpus_to_opp.kind = 'finalized_draft'`). Es la base ideal.
- "medium": hay `previous_year_match_id` pero no hay vinculación explícita;
            buscamos por BM25 restringiendo al organismo de la opp anterior.
- "low":    sin opp anterior, BM25 sobre todo el corpus. Aceptamos top-1 si
            score > umbral, si no devolvemos None con confidence "none".
- "none":   no hay match razonable.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import aiosqlite
import structlog

from grant_radar.corpus.base import CorpusDocumentHit
from grant_radar.crawler.base import Opportunity
from grant_radar.starter.selector import StarterSelector
from grant_radar.storage.db import connect

log = structlog.get_logger(__name__)

Confidence = Literal["high", "medium", "low", "none"]

# Umbral mínimo de BM25 agregado para aceptar fallback "low". El score viene
# de la suma negada de bm25() de SQLite — valores típicos en este corpus
# están entre 1-15. 5.0 filtra matches accidentales por tokens sueltos.
_MIN_BM25_FOR_LOW = 5.0


@dataclass
class BaseFinderResult:
    base_doc_id: int | None
    confidence: Confidence
    reason: str
    candidate: CorpusDocumentHit | None = None


async def _linked_memoria_for_prev_opp(
    db_path: Path, prev_opp_id: int
) -> int | None:
    """Devuelve el corpus_doc_id de la última memoria finalizada vinculada a
    una opp histórica, si existe en `corpus_to_opp`.
    """
    sql = (
        "SELECT corpus_doc_id FROM corpus_to_opp "
        "WHERE opp_id = ? AND kind = 'finalized_draft' "
        "ORDER BY linked_at DESC LIMIT 1"
    )
    async with connect(db_path) as conn:
        cursor = await conn.execute(sql, (prev_opp_id,))
        row = await cursor.fetchone()
        return row["corpus_doc_id"] if row else None


async def _get_prev_opp_organism(
    db_path: Path, prev_opp_id: int
) -> str | None:
    sql = "SELECT organism FROM opportunities WHERE id = ?"
    async with connect(db_path) as conn:
        cursor = await conn.execute(sql, (prev_opp_id,))
        row = await cursor.fetchone()
        return row["organism"] if row else None


async def _hit_to_doc_summary(
    db_path: Path, doc_id: int
) -> CorpusDocumentHit | None:
    """Construye un CorpusDocumentHit minimal a partir del doc id (para el
    caso 'high' donde no venimos de una búsqueda BM25)."""
    sql = (
        "SELECT id, title, year, organism, theme, file_path "
        "FROM corpus_documents WHERE id = ?"
    )
    async with connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(sql, (doc_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return CorpusDocumentHit(
            document_id=row["id"],
            title=row["title"],
            year=row["year"],
            organism=row["organism"],
            theme=row["theme"],
            file_path=row["file_path"],
            score=0.0,           # marcador "no hubo búsqueda BM25"
            n_matching_chunks=0,
        )


async def find_base_document(
    opp: Opportunity, db_path: Path
) -> BaseFinderResult:
    """Pipeline determinista para sugerir memoria base para una opp.

    Orden:
      1. corpus_to_opp linked a previous_year_match_id  → high
      2. BM25 restringido al organismo de la opp anterior → medium
      3. BM25 global top-1 (sin filtro) si supera umbral  → low
      4. None                                              → none
    """
    selector = StarterSelector(db_path)

    # (1) high: memoria finalizada vinculada a la opp histórica
    if opp.previous_year_match_id:
        linked_id = await _linked_memoria_for_prev_opp(
            db_path, opp.previous_year_match_id
        )
        if linked_id is not None:
            doc = await _hit_to_doc_summary(db_path, linked_id)
            if doc is not None:
                return BaseFinderResult(
                    base_doc_id=linked_id,
                    confidence="high",
                    reason=(
                        f"Memoria vinculada explícitamente a la opp "
                        f"#{opp.previous_year_match_id} (mismo programa, año anterior)."
                    ),
                    candidate=doc,
                )

        # (2) medium: BM25 restringido al organismo del año anterior
        prev_organism = await _get_prev_opp_organism(
            db_path, opp.previous_year_match_id
        )
        if prev_organism:
            hits = await selector.top_k_full_documents(
                opp, k=1, organism=prev_organism
            )
            if hits:
                top = hits[0]
                return BaseFinderResult(
                    base_doc_id=top.document_id,
                    confidence="medium",
                    reason=(
                        f"BM25 contra memorias del organismo «{prev_organism}» "
                        f"(opp histórica #{opp.previous_year_match_id})."
                    ),
                    candidate=top,
                )

    # (3) low: BM25 global sin filtro
    hits = await selector.top_k_full_documents(opp, k=1)
    if hits and hits[0].score >= _MIN_BM25_FOR_LOW:
        top = hits[0]
        return BaseFinderResult(
            base_doc_id=top.document_id,
            confidence="low",
            reason=(
                f"Sin opp histórica vinculada; BM25 global eligió esta memoria "
                f"(score={top.score:.2f}). Revisa antes de generar borrador."
            ),
            candidate=top,
        )

    return BaseFinderResult(
        base_doc_id=None,
        confidence="none",
        reason="No hay ninguna memoria en el corpus con relevancia suficiente.",
        candidate=None,
    )


async def link_finalized_memoria(
    db_path: Path,
    *,
    corpus_doc_id: int,
    opp_id: int,
) -> None:
    """Persiste vinculación explícita de una memoria finalizada con su opp.

    Llamado desde el inbox_watcher cuando entra un borrador finalizado por la
    carpeta `finalizadas/`. Idempotente vía UNIQUE(corpus_doc_id, opp_id, kind).
    """
    from datetime import UTC, datetime

    async with connect(db_path) as conn:
        await conn.execute(
            "INSERT OR IGNORE INTO corpus_to_opp "
            "(corpus_doc_id, opp_id, kind, linked_at) "
            "VALUES (?, ?, 'finalized_draft', ?)",
            (corpus_doc_id, opp_id, datetime.now(UTC).isoformat()),
        )
        await conn.commit()
    log.info(
        "drafter.base_finder.linked",
        corpus_doc_id=corpus_doc_id,
        opp_id=opp_id,
    )
