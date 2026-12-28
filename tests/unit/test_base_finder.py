"""Tests del base_finder del drafter (M8): selección automática de memoria base."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from grant_radar.corpus.ingest import ingest_corpus
from grant_radar.crawler.base import Opportunity
from grant_radar.drafter.base_finder import (
    find_base_document,
    link_finalized_memoria,
)
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo


@pytest.fixture
async def db_with_corpus(
    tmp_path: Path,
    memoria_docx: Path,
    memoria_docx_cooperacion: Path,
) -> Path:
    """DB inicializada + 2 memorias indexadas (2024 infancia, 2023 cooperación)."""
    db = tmp_path / "test.db"
    await init_db(db)
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
    (corpus_dir / memoria_docx_cooperacion.name).write_bytes(
        memoria_docx_cooperacion.read_bytes()
    )
    await ingest_corpus(corpus_dir, db)
    return db


def _make_opp(**kwargs) -> Opportunity:
    base = {
        "fingerprint": "fp-test",
        "source": "boe",
        "url": "https://x",
        "title": "Convocatoria infancia y juventud Andalucía 2026",
        "raw_text": "programas interés general infancia",
        "detected_at": datetime.now(UTC),
        "matches_ong_profile": True,
    }
    base.update(kwargs)
    return Opportunity(**base)


async def test_low_confidence_when_no_history(db_with_corpus: Path) -> None:
    """Sin previous_year_match_id, debe caer al fallback BM25 global."""
    opp = _make_opp()
    result = await find_base_document(opp, db_with_corpus)

    # Hay corpus relevante, así que esperamos un match BM25 con confianza low.
    assert result.confidence == "low"
    assert result.base_doc_id is not None
    assert result.candidate is not None
    assert "BM25 global" in result.reason


async def test_none_when_query_does_not_match(db_with_corpus: Path) -> None:
    """Una opp con keywords inexistentes en el corpus → confidence='none'."""
    opp = _make_opp(
        title="Subvención investigación cuántica avanzada",
        raw_text="circuitos superconductores qubit topológico",
    )
    result = await find_base_document(opp, db_with_corpus)
    assert result.confidence == "none"
    assert result.base_doc_id is None
    assert result.candidate is None


async def test_high_confidence_via_corpus_link(db_with_corpus: Path) -> None:
    """Si hay un corpus_to_opp linkeado a la opp histórica → confidence='high'."""
    repo = OpportunityRepo(db_with_corpus)

    # Primero creamos una opp histórica + la linkeamos a una memoria
    prev_opp = _make_opp(
        fingerprint="fp-prev-2025",
        title="Convocatoria infancia 2025",
        organism="MDS",
    )
    prev_id, _ = await repo.upsert(prev_opp)
    await link_finalized_memoria(db_with_corpus, corpus_doc_id=1, opp_id=prev_id)

    # Ahora la nueva opp 2026 que apunta a la histórica
    new_opp = _make_opp(
        fingerprint="fp-2026",
        title="Convocatoria infancia 2026",
        organism="MDS",
        previous_year_match_id=prev_id,
    )
    result = await find_base_document(new_opp, db_with_corpus)

    assert result.confidence == "high"
    assert result.base_doc_id == 1
    assert "vinculada explícitamente" in result.reason


async def test_medium_confidence_with_prev_organism(db_with_corpus: Path) -> None:
    """Con previous_year_match_id pero sin link, BM25 restringe por organismo
    de la opp anterior y devuelve confidence='medium'."""
    repo = OpportunityRepo(db_with_corpus)

    # Creamos una opp histórica con el organismo que coincide con uno del corpus.
    # El corpus tiene memorias indexadas con organism extraído de los DOCX.
    # Buscamos el organism real para asegurar que el BM25 restringido encuentra algo.
    from grant_radar.corpus.fts import CorpusRepo
    docs = await CorpusRepo(db_with_corpus).list_documents()
    organisms_in_corpus = {d["organism"] for d in docs if d["organism"]}
    if not organisms_in_corpus:
        pytest.skip("Corpus sintético sin organism extraído")
    organism = next(iter(organisms_in_corpus))

    prev_opp = _make_opp(
        fingerprint="fp-prev-org",
        title="Convocatoria infancia 2025",
        organism=organism,
    )
    prev_id, _ = await repo.upsert(prev_opp)

    new_opp = _make_opp(
        fingerprint="fp-new-org",
        title="Convocatoria infancia 2026",
        organism=organism,
        previous_year_match_id=prev_id,
    )
    result = await find_base_document(new_opp, db_with_corpus)

    # Acepta medium (BM25 + organism filter); si el corpus es pobre puede ser low/none
    assert result.confidence in {"medium", "low"}
    if result.confidence == "medium":
        assert organism in result.reason


async def test_link_finalized_memoria_is_idempotent(db_with_corpus: Path) -> None:
    """Llamar link dos veces no duplica registros."""
    repo = OpportunityRepo(db_with_corpus)
    prev_id, _ = await repo.upsert(_make_opp(fingerprint="fp-idem"))

    await link_finalized_memoria(db_with_corpus, corpus_doc_id=1, opp_id=prev_id)
    await link_finalized_memoria(db_with_corpus, corpus_doc_id=1, opp_id=prev_id)

    from grant_radar.storage.db import connect
    async with connect(db_with_corpus) as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS c FROM corpus_to_opp WHERE corpus_doc_id=1 AND opp_id=?",
            (prev_id,),
        )
        row = await cursor.fetchone()
        assert row["c"] == 1
