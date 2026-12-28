"""Tests del watcher del inbox (M6)."""

import asyncio
from pathlib import Path

import pytest

from grant_radar.corpus.fts import CorpusRepo
from grant_radar.corpus_inbox.watcher import (
    _mirror_to_corpus,
    watch_inbox,
)
from grant_radar.storage.db import init_db


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "test.db"
    await init_db(p)
    return p


class TestMirrorToCorpus:
    def test_copies_supported_file(self, tmp_path: Path) -> None:
        inbox = tmp_path / "inbox"
        corpus = tmp_path / "corpus"
        inbox.mkdir()
        src = inbox / "memoria.docx"
        src.write_bytes(b"PK\x03\x04dummy_docx_content")

        mirrored = _mirror_to_corpus(inbox, corpus, {src})
        assert len(mirrored) == 1
        assert (corpus / "memoria.docx").exists()
        assert (corpus / "memoria.docx").read_bytes() == src.read_bytes()

    def test_skips_unsupported_extension(self, tmp_path: Path) -> None:
        inbox = tmp_path / "inbox"
        corpus = tmp_path / "corpus"
        inbox.mkdir()
        bad = inbox / "notas.txt"
        bad.write_text("hola")

        mirrored = _mirror_to_corpus(inbox, corpus, {bad})
        assert mirrored == []

    def test_handles_missing_file_race(self, tmp_path: Path) -> None:
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        corpus = tmp_path / "corpus"
        ghost = inbox / "ghost.pdf"
        # Fichero no existe → retorna vacío sin levantar.
        mirrored = _mirror_to_corpus(inbox, corpus, {ghost})
        assert mirrored == []

    def test_preserves_relative_path(self, tmp_path: Path) -> None:
        inbox = tmp_path / "inbox"
        corpus = tmp_path / "corpus"
        sub = inbox / "2024" / "infancia"
        sub.mkdir(parents=True)
        src = sub / "memoria.docx"
        src.write_bytes(b"PK\x03\x04")
        mirrored = _mirror_to_corpus(inbox, corpus, {src})
        assert len(mirrored) == 1
        assert (corpus / "2024" / "infancia" / "memoria.docx").exists()


class TestWatchInboxIngest:
    """Smoke test: simula que un fichero llega al inbox y que el watcher
    lo mirroriza + ingestiona. Usamos un stop_event para terminar el loop."""

    async def test_full_loop_with_file_drop(
        self, tmp_path: Path, db_path: Path, memoria_docx: Path
    ) -> None:
        inbox = tmp_path / "inbox"
        corpus = tmp_path / "corpus"
        inbox.mkdir()
        # Pre-poblamos el inbox para que el watcher detecte el cambio inmediato.
        # Como awatch reporta cambios desde que arranca, dropeamos el fichero
        # justo antes de iniciar el watcher en una tarea.
        target_in_inbox = inbox / memoria_docx.name

        stop = asyncio.Event()

        async def _drop_then_stop() -> None:
            # Pequeño delay para que el watcher esté ya escuchando.
            await asyncio.sleep(0.3)
            target_in_inbox.write_bytes(memoria_docx.read_bytes())
            # Esperar a que el watcher ingeste (debounce 0.5s + procesamiento).
            await asyncio.sleep(2.5)
            stop.set()

        async def _watch() -> None:
            await watch_inbox(
                inbox, corpus, db_path, debounce=0.5, stop_event=stop
            )

        await asyncio.gather(_drop_then_stop(), _watch())

        # Verifica que el fichero esté en corpus/ y en la DB.
        assert (corpus / memoria_docx.name).exists()
        repo = CorpusRepo(db_path)
        docs = await repo.list_documents()
        assert any(d["file_name"] == memoria_docx.name for d in docs)
