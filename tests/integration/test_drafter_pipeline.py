"""Test integración del pipeline drafter (M8): mockea Ollama y verifica flujo completo."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from grant_radar.config.settings import Settings
from grant_radar.corpus.ingest import ingest_corpus
from grant_radar.crawler.base import Opportunity
from grant_radar.drafter.pipeline import (
    draft_for_opportunity,
    group_paragraphs_by_section,
)
from grant_radar.llm.ollama_client import ChatResponse
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import (
    DraftRunRepo,
    DraftSectionProposalRepo,
    OpportunityRepo,
)


@pytest.fixture
async def settings_with_corpus(
    tmp_path: Path, memoria_docx: Path
) -> Settings:
    """Settings con DB inicializada + drafter_enabled=True + corpus indexado."""
    db = tmp_path / "test.db"
    starter_dir = tmp_path / "starters"
    starter_dir.mkdir()
    await init_db(db)

    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir()
    (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
    await ingest_corpus(corpus_dir, db)

    return Settings(
        smtp_user="",
        notify_to="",
        db_path=db,
        corpus_dir=corpus_dir,
        starter_dir=starter_dir,
        log_file=tmp_path / "test.log",
        drafter_enabled=True,
        ollama_url="http://test-ollama:11434",
        ollama_model="qwen2.5:14b-instruct-q4_K_M",
    )


def _make_opp(**kwargs) -> Opportunity:
    base = {
        "fingerprint": "fp",
        "source": "boe",
        "url": "https://x",
        "title": "Convocatoria infancia 2026",
        "organism": "Ministerio Derechos Sociales",
        "raw_text": "infancia juventud",
        "detected_at": datetime.now(UTC),
        "matches_ong_profile": True,
    }
    base.update(kwargs)
    return Opportunity(**base)


@pytest.fixture(autouse=True)
def mock_ollama(monkeypatch):
    """Mock global del OllamaClient — todas las llamadas devuelven KEEP_AS_IS."""
    mock_chat = AsyncMock(
        return_value=ChatResponse(content="KEEP_AS_IS", model="qwen", eval_count=5)
    )
    monkeypatch.setattr(
        "grant_radar.drafter.pipeline.OllamaClient.chat",
        mock_chat,
    )
    return mock_chat


async def test_pipeline_skipped_when_drafter_disabled(
    settings_with_corpus: Settings, tmp_path: Path
) -> None:
    settings_with_corpus.drafter_enabled = False
    repo = OpportunityRepo(settings_with_corpus.db_path)
    opp_id, _ = await repo.upsert(_make_opp())
    opp = await repo.get_by_id(opp_id)

    result = await draft_for_opportunity(opp, settings_with_corpus)
    assert result.status == "skipped"
    assert "feature flag" in (result.error or "").lower()


async def test_pipeline_creates_draft_run_and_keeps_all(
    settings_with_corpus: Settings, mock_ollama
) -> None:
    """Caso happy path: LLM devuelve KEEP_AS_IS para todas las secciones.
    Resultado: draft_run con status='ok', n_proposed=0, sin .docx vacío."""
    repo = OpportunityRepo(settings_with_corpus.db_path)
    opp_id, _ = await repo.upsert(_make_opp())
    opp = await repo.get_by_id(opp_id)

    # Asignamos manualmente una memoria base (sin esperar al orchestrator)
    from grant_radar.corpus.fts import CorpusRepo
    docs = await CorpusRepo(settings_with_corpus.db_path).list_documents()
    await repo.update_selected_base(opp_id, base_doc_id=docs[0]["id"])
    opp = await repo.get_by_id(opp_id)

    result = await draft_for_opportunity(opp, settings_with_corpus)
    assert result.status == "ok", result.error
    assert result.run_id > 0
    assert result.output_path is not None and result.output_path.exists()

    # draft_run persistido correctamente
    runs = DraftRunRepo(settings_with_corpus.db_path)
    latest = await runs.get_latest_for_opp(opp_id)
    assert latest is not None
    assert latest["status"] == "ok"
    assert latest["base_doc_id"] == docs[0]["id"]
    assert latest["n_sections_proposed"] == 0
    # n_sections_kept puede ser 0 si convo_diff vacío (skip LLM) — pero la
    # secciones SE recorren y se persisten como "keep"
    proposals_repo = DraftSectionProposalRepo(settings_with_corpus.db_path)
    section_proposals = await proposals_repo.list_by_run(result.run_id)
    # Memoria fixture tiene varias secciones identificables
    assert len(section_proposals) >= 1
    assert all(sp["action"] == "keep" for sp in section_proposals)


async def test_pipeline_error_when_no_base(tmp_path: Path) -> None:
    """Con corpus vacío, el pipeline debe fallar gracefully con status=error."""
    db = tmp_path / "test.db"
    starter_dir = tmp_path / "starters"
    starter_dir.mkdir()
    await init_db(db)
    settings = Settings(
        smtp_user="",
        notify_to="",
        db_path=db,
        corpus_dir=tmp_path / "corpus",
        starter_dir=starter_dir,
        log_file=tmp_path / "test.log",
        drafter_enabled=True,
    )

    repo = OpportunityRepo(settings.db_path)
    opp_id, _ = await repo.upsert(_make_opp())
    opp = await repo.get_by_id(opp_id)

    result = await draft_for_opportunity(opp, settings)
    assert result.status == "error"
    assert "memoria base" in (result.error or "").lower()


async def test_pipeline_lock_prevents_concurrent_runs(
    settings_with_corpus: Settings,
) -> None:
    """Si hay un run en estado 'running', segundo intento sin force devuelve skipped."""
    repo = OpportunityRepo(settings_with_corpus.db_path)
    opp_id, _ = await repo.upsert(_make_opp())
    opp = await repo.get_by_id(opp_id)

    runs = DraftRunRepo(settings_with_corpus.db_path)
    await runs.create(
        opp_id=opp_id,
        base_doc_id=None,
        base_doc_confidence="none",
        model="qwen",
    )  # status='running' por defecto, no se finaliza

    result = await draft_for_opportunity(opp, settings_with_corpus)
    assert result.status == "skipped"
    assert "ya hay un draft_run" in (result.error or "")


def test_group_paragraphs_basic(memoria_docx: Path) -> None:
    """El helper agrupa párrafos por sección detectando headings."""
    from grant_radar.corpus.parsers import parse_docx
    parsed = parse_docx(memoria_docx)
    groups = group_paragraphs_by_section(parsed.paragraphs)
    # La memoria fixture tiene varias secciones
    assert len(groups) >= 3
    # Todos los grupos tienen body no vacío
    assert all(g.text.strip() for g in groups)
    # Hay al menos una sección clasificada como conocida (no "otros")
    labels = {g.label for g in groups}
    assert labels - {"otros"}
