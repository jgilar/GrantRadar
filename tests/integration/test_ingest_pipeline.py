"""Test integración del pipeline completo: parse → seccionar → upsert → search."""

from pathlib import Path

import pytest

from grant_radar.corpus.fts import CorpusRepo
from grant_radar.corpus.ingest import ingest_corpus
from grant_radar.crawler.base import Opportunity
from grant_radar.starter.selector import StarterSelector
from grant_radar.storage.db import init_db


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    await init_db(path)
    return path


async def test_full_pipeline(
    tmp_path: Path,
    db_path: Path,
    memoria_docx: Path,
    memoria_docx_cooperacion: Path,
) -> None:
    # Mover ambos DOCX al mismo dir para ingest recursivo.
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    target1 = corpus_dir / memoria_docx.name
    target2 = corpus_dir / memoria_docx_cooperacion.name
    target1.write_bytes(memoria_docx.read_bytes())
    target2.write_bytes(memoria_docx_cooperacion.read_bytes())

    # Ingesta
    result = await ingest_corpus(corpus_dir, db_path)
    assert result.files_seen == 2
    assert result.ingested == 2
    assert result.failed == 0

    # Re-ingesta debería skip por hash
    result2 = await ingest_corpus(corpus_dir, db_path)
    assert result2.skipped_unchanged == 2
    assert result2.ingested == 0

    # Búsqueda
    repo = CorpusRepo(db_path)

    docs = await repo.list_documents()
    assert len(docs) == 2
    years = {d["year"] for d in docs}
    assert 2024 in years
    assert 2023 in years

    # Query "infancia" → debería encontrar el doc 2024 (memoria_infancia)
    hits = await repo.search_chunks("infancia rural", k=5)
    assert hits
    {h.document_title for h in hits}
    # El título extraído del primer heading puede variar, verificamos vía año
    years_hit = {h.document_year for h in hits}
    assert 2024 in years_hit

    # search_documents agregado: el doc 2024 debe ganar para "infancia"
    doc_hits = await repo.search_documents("infancia menores rural", k=2)
    assert doc_hits
    assert doc_hits[0].year == 2024


async def test_selector_full_documents(
    tmp_path: Path,
    db_path: Path,
    memoria_docx: Path,
    memoria_docx_cooperacion: Path,
) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
    (corpus_dir / memoria_docx_cooperacion.name).write_bytes(
        memoria_docx_cooperacion.read_bytes()
    )
    await ingest_corpus(corpus_dir, db_path)

    selector = StarterSelector(db_path)
    from datetime import UTC
    from datetime import datetime as dt

    opp_infancia = Opportunity(
        fingerprint="x", source="boe",
        url="https://example.com",
        title="Convocatoria de subvenciones para programas de infancia en Andalucía",
        organism="Ministerio",
        raw_text="",
        detected_at=dt.now(UTC),
    )
    docs = await selector.top_k_full_documents(opp_infancia, k=2)
    assert docs
    # El de infancia 2024 debería ir primero
    assert docs[0].year == 2024

    sections = await selector.top_k_hits_per_section(opp_infancia, k_per_section=2)
    # Debería haber al menos hits en las secciones más comunes
    section_labels = {s.section for s in sections}
    assert "mision" in section_labels or "justificacion" in section_labels
