"""Tests de búsqueda FTS5 sobre el corpus."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from grant_radar.corpus.base import CorpusChunk, CorpusDocument
from grant_radar.corpus.fts import CorpusRepo, _sanitize_fts_query
from grant_radar.storage.db import init_db


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    await init_db(path)
    return path


def _make_doc(
    file_hash: str,
    *,
    year: int,
    organism: str,
    title: str,
    chunks_data: list[tuple[str, str]],
) -> CorpusDocument:
    chunks = [
        CorpusChunk(section_label=label, text=text, chunk_index=i)  # type: ignore[arg-type]
        for i, (label, text) in enumerate(chunks_data)
    ]
    return CorpusDocument(
        file_path=Path("/fake") / f"{title}.docx",
        file_name=f"{title}.docx",
        file_hash=file_hash,
        mime_type="docx",
        raw_text="\n".join(t for _, t in chunks_data),
        chunks=chunks,
        title=title,
        year=year,
        organism=organism,
        last_modified_at=datetime.now(UTC),
    )


class TestSanitize:
    def test_simple_query_uses_or(self) -> None:
        # Tokens van entre comillas dobles para forzar literal en FTS5
        # (sin esto, "La" se interpretaría como nombre de columna).
        assert _sanitize_fts_query("infancia rural") == '"infancia" OR "rural"'

    def test_and_operator_explicit(self) -> None:
        assert _sanitize_fts_query("infancia rural", operator="AND") == '"infancia" AND "rural"'

    def test_drops_short_tokens(self) -> None:
        out = _sanitize_fts_query("memoria de infancia")
        # "de" tiene <3 chars, se descarta
        assert "OR" in out
        assert "de" not in out.split(" OR ")

    def test_drops_stopwords(self) -> None:
        out = _sanitize_fts_query("infancia para programas")
        # "para" es stopword pese a tener 4 chars
        assert "para" not in out.lower().split(" or ")

    def test_preserves_phrase_quotes(self) -> None:
        out = _sanitize_fts_query('infancia "tercer sector"')
        assert '"tercer sector"' in out

    def test_strips_unsafe_chars(self) -> None:
        out = _sanitize_fts_query("infancia (rural)")
        assert "(" not in out
        assert ")" not in out

    def test_empty_returns_empty(self) -> None:
        assert _sanitize_fts_query("   ") == ""


class TestCorpusRepo:
    async def test_upsert_and_search_chunk(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        doc = _make_doc(
            "h1",
            year=2024,
            organism="Ministerio",
            title="Memoria infancia",
            chunks_data=[
                ("mision", "Promovemos el desarrollo integral de menores en zonas rurales."),
                ("presupuesto", "Coste total del proyecto 45000 euros para 200 menores."),
            ],
        )
        doc_id, is_new = await repo.upsert_document(doc)
        assert is_new is True
        assert doc_id > 0

        hits = await repo.search_chunks("menores rurales")
        assert hits
        assert hits[0].section_label == "mision"
        assert "menores" in hits[0].text.lower()

    async def test_search_with_section_filter(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        doc = _make_doc(
            "h2", year=2024, organism="Org", title="Doc",
            chunks_data=[
                ("mision", "menores en zonas rurales"),
                ("presupuesto", "menores presupuesto 50000 euros"),
            ],
        )
        await repo.upsert_document(doc)

        hits = await repo.search_chunks("menores", sections=["presupuesto"])
        assert all(h.section_label == "presupuesto" for h in hits)

    async def test_search_with_year_filter(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        await repo.upsert_document(_make_doc(
            "h3", year=2020, organism="X", title="Old",
            chunks_data=[("mision", "infancia rural antigua")],
        ))
        await repo.upsert_document(_make_doc(
            "h4", year=2024, organism="X", title="New",
            chunks_data=[("mision", "infancia rural reciente")],
        ))
        recent = await repo.search_chunks("infancia", year_range=(2023, None))
        assert all(h.document_year and h.document_year >= 2023 for h in recent)
        assert any("reciente" in h.text for h in recent)

    async def test_idempotent_by_hash(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        doc1 = _make_doc("same", year=2024, organism="X", title="A",
                          chunks_data=[("mision", "primera version del texto")])
        doc2 = _make_doc("same", year=2024, organism="X", title="A",
                          chunks_data=[("mision", "segunda version del texto")])
        _id1, _ = await repo.upsert_document(doc1)
        _id2, is_new2 = await repo.upsert_document(doc2)
        assert is_new2 is False
        # mismo file_hash → reemplaza, así que el id puede cambiar pero solo hay 1 doc
        docs = await repo.list_documents()
        assert len(docs) == 1

    async def test_search_documents_aggregates(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        # Doc A: matchea 2 chunks
        await repo.upsert_document(_make_doc(
            "a", year=2024, organism="X", title="A",
            chunks_data=[
                ("mision", "infancia rural andalucia"),
                ("justificacion", "infancia situacion vulnerabilidad rural"),
            ],
        ))
        # Doc B: matchea 1 chunk
        await repo.upsert_document(_make_doc(
            "b", year=2023, organism="Y", title="B",
            chunks_data=[("mision", "cooperacion internacional")],
        ))
        hits = await repo.search_documents("infancia rural", k=5)
        assert hits
        # A debería ir primero (más matches)
        assert hits[0].title == "A"
        assert hits[0].n_matching_chunks >= 2

    async def test_empty_query_returns_empty(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        assert await repo.search_chunks("") == []
        assert await repo.search_documents("") == []

    async def test_hashes_seen(self, db_path: Path) -> None:
        repo = CorpusRepo(db_path)
        await repo.upsert_document(_make_doc(
            "h-aaa", year=2024, organism="X", title="A",
            chunks_data=[("mision", "uno dos tres cuatro cinco")],
        ))
        hashes = await repo.hashes_seen()
        assert "h-aaa" in hashes
