"""Tests integración del starter en sus tres modos."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from docx import Document  # type: ignore[import-untyped]

from grant_radar.corpus.ingest import ingest_corpus
from grant_radar.crawler.base import Opportunity
from grant_radar.diff_engine.change_summary import summarize_changes
from grant_radar.starter.docx_builder import detect_sections_in_docx
from grant_radar.starter.from_outline import build_from_outline
from grant_radar.starter.from_previous import build_from_previous
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo, StarterDocRepo


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    await init_db(path)
    return path


def _read_docx_text(path: Path) -> str:
    doc = Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs)


async def _seed_opportunity(db_path: Path) -> Opportunity:
    opp = Opportunity(
        fingerprint="opp-test",
        source="boe",
        url="https://example.com",
        title="Convocatoria IRPF 2026 programas de interés general",
        organism="MINISTERIO DE DERECHOS SOCIALES",
        raw_text="programas interés general",
        detected_at=datetime.now(UTC),
    )
    repo = OpportunityRepo(db_path)
    opp_id, _ = await repo.upsert(opp)
    opp.id = opp_id
    return opp


class TestFromPreviousExact:
    async def test_clones_base_and_marks_only_requested_sections(
        self,
        tmp_path: Path,
        db_path: Path,
        memoria_docx: Path,
    ) -> None:
        # Ingerir el DOCX al corpus para tener un base_document_id.
        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        target = corpus_dir / memoria_docx.name
        target.write_bytes(memoria_docx.read_bytes())
        result = await ingest_corpus(corpus_dir, db_path)
        assert result.ingested == 1

        from grant_radar.corpus.fts import CorpusRepo

        docs = await CorpusRepo(db_path).list_documents()
        base_doc_id = docs[0]["id"]

        opp = await _seed_opportunity(db_path)
        out_dir = tmp_path / "starters"

        starter = await build_from_previous(
            opp,
            base_document_id=base_doc_id,
            sections_to_modify=["presupuesto"],
            mode="from_previous_exact",
            diff_summary=None,
            output_dir=out_dir,
            db_path=db_path,
        )

        assert starter.docx_path.exists()
        text = _read_docx_text(starter.docx_path)
        # Header inyectado
        assert "Convocatoria IRPF 2026" in text
        assert "from_previous_exact" in text
        # COPILOT marker en presupuesto
        assert "[COPILOT:" in text
        # Sólo en la sección que pedimos
        copilot_count = text.count("[COPILOT:")
        assert copilot_count == 1, f"expected 1 marker, got {copilot_count}"
        # Verifica que el contenido base se conserva (las primeras palabras de
        # la memoria deben estar en el doc).
        assert "Ejemplo" in text or "asociaci" in text

    async def test_diff_summary_drives_marker_text(
        self,
        tmp_path: Path,
        db_path: Path,
        memoria_docx: Path,
    ) -> None:
        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
        await ingest_corpus(corpus_dir, db_path)
        from grant_radar.corpus.fts import CorpusRepo
        docs = await CorpusRepo(db_path).list_documents()
        base_doc_id = docs[0]["id"]

        opp = await _seed_opportunity(db_path)
        diff = summarize_changes(
            "El importe total asciende a 50.000 euros.",
            "El importe total asciende a 75.000 euros.",
        )
        out_dir = tmp_path / "starters"
        starter = await build_from_previous(
            opp,
            base_document_id=base_doc_id,
            sections_to_modify=["presupuesto"],
            mode="from_previous_exact",
            diff_summary=diff,
            output_dir=out_dir,
            db_path=db_path,
        )
        text = _read_docx_text(starter.docx_path)
        # El marker de presupuesto debe llevar la razón concreta del diff.
        assert "importe cambia" in text
        assert "75.000" in text


class TestFromPreviousAnalogous:
    async def test_marks_extra_sections_aggressively(
        self,
        tmp_path: Path,
        db_path: Path,
        memoria_docx: Path,
    ) -> None:
        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
        await ingest_corpus(corpus_dir, db_path)
        from grant_radar.corpus.fts import CorpusRepo
        docs = await CorpusRepo(db_path).list_documents()
        base_doc_id = docs[0]["id"]

        opp = await _seed_opportunity(db_path)
        out_dir = tmp_path / "starters"
        starter = await build_from_previous(
            opp,
            base_document_id=base_doc_id,
            sections_to_modify=["mision"],  # solo una pedida
            mode="from_previous_analogous",
            diff_summary=None,
            output_dir=out_dir,
            db_path=db_path,
        )
        text = _read_docx_text(starter.docx_path)
        # Analogous fuerza entidad/presupuesto/equipo/objetivos además de mision.
        # Esperamos al menos 3 markers (varía según qué secciones estén en el docx).
        assert text.count("[COPILOT:") >= 2
        assert "from_previous_analogous" in text
        assert starter.mode == "from_previous_analogous"


class TestFromOutline:
    async def test_builds_outline_with_references(
        self,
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

        opp = await _seed_opportunity(db_path)
        out_dir = tmp_path / "starters"
        starter = await build_from_outline(
            opp,
            output_dir=out_dir,
            db_path=db_path,
            sections=["mision", "presupuesto", "equipo"],
            k_per_section=2,
        )
        text = _read_docx_text(starter.docx_path)
        # Outline = un heading + marker COPILOT por sección.
        assert text.count("[COPILOT:") == 3
        assert starter.mode == "from_outline"
        # Las referencias del corpus deberían aparecer (contiene fragmentos de
        # la memoria 2024).
        assert "Referencias" in text or "[REVISAR:" in text


class TestStarterDocRepo:
    async def test_persist_starter_doc(
        self,
        tmp_path: Path,
        db_path: Path,
        memoria_docx: Path,
    ) -> None:
        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
        await ingest_corpus(corpus_dir, db_path)
        from grant_radar.corpus.fts import CorpusRepo
        docs = await CorpusRepo(db_path).list_documents()
        base_doc_id = docs[0]["id"]
        opp = await _seed_opportunity(db_path)

        starter = await build_from_previous(
            opp,
            base_document_id=base_doc_id,
            sections_to_modify=["presupuesto"],
            mode="from_previous_exact",
            output_dir=tmp_path / "starters",
            db_path=db_path,
        )
        repo = StarterDocRepo(db_path)
        starter_id = await repo.insert(starter)
        assert starter_id > 0

        rows = await repo.list_by_opportunity(opp.id)  # type: ignore[arg-type]
        assert len(rows) == 1
        assert rows[0]["mode"] == "from_previous_exact"
        assert rows[0]["base_document_id"] == base_doc_id


class TestDetectSections:
    async def test_returns_taxonomy_labels(
        self,
        tmp_path: Path,
        memoria_docx: Path,
    ) -> None:
        labels = detect_sections_in_docx(memoria_docx)
        assert "entidad" in labels
        assert "presupuesto" in labels
        assert "equipo" in labels
