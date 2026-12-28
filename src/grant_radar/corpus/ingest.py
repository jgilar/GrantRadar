"""Pipeline de ingesta del corpus: parse → seccionar → upsert.

Recorre `corpus_dir` recursivamente, detecta ficheros soportados (PDF/DOCX/ODT),
parsea, secciona y persiste en SQLite + FTS5. Idempotente por sha256 — si un
fichero ya está indexado con el mismo hash, se salta.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import structlog

from grant_radar.corpus.base import CorpusDocument
from grant_radar.corpus.fts import CorpusRepo
from grant_radar.corpus.metadata import extract_metadata
from grant_radar.corpus.parsers import (
    SUPPORTED_EXTENSIONS,
    file_sha256,
    parse_document,
)
from grant_radar.corpus.sectioner import section_paragraphs

log = structlog.get_logger(__name__)


@dataclass
class IngestResult:
    files_seen: int
    skipped_unchanged: int
    ingested: int
    failed: int
    errors: list[tuple[str, str]]  # (path, error_message)


def _list_supported_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower().lstrip(".") in SUPPORTED_EXTENSIONS:
            files.append(path)
    return sorted(files)


async def ingest_corpus(corpus_dir: Path, db_path: Path) -> IngestResult:
    """Ingesta idempotente del directorio del corpus."""
    if not corpus_dir.exists():
        log.warning("corpus.dir_missing", path=str(corpus_dir))
        return IngestResult(0, 0, 0, 0, [])

    repo = CorpusRepo(db_path)
    seen_hashes = await repo.hashes_seen()

    files = _list_supported_files(corpus_dir)
    log.info("corpus.ingest.start", n_files=len(files), corpus_dir=str(corpus_dir))

    skipped = 0
    ingested = 0
    failed = 0
    errors: list[tuple[str, str]] = []

    for path in files:
        try:
            file_hash = file_sha256(path)
            if file_hash in seen_hashes:
                skipped += 1
                continue

            parsed = parse_document(path)
            if not parsed.raw_text.strip():
                log.warning("corpus.empty_text_skip", path=str(path))
                failed += 1
                errors.append((str(path), "texto vacío (probable PDF escaneado)"))
                continue

            chunks = section_paragraphs(parsed.paragraphs)
            if not chunks:
                log.warning("corpus.no_chunks", path=str(path))
                failed += 1
                errors.append((str(path), "sin chunks tras seccionar"))
                continue

            meta = extract_metadata(parsed.raw_text, parsed.file_path.name)
            stat = path.stat()

            doc = CorpusDocument(
                file_path=parsed.file_path,
                file_name=parsed.file_path.name,
                file_hash=parsed.file_hash,
                mime_type=parsed.mime_type,
                raw_text=parsed.raw_text,
                chunks=chunks,
                title=parsed.title,
                year=meta.year,
                organism=meta.organism,
                amount_eur=meta.amount_eur,
                last_modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
            )

            doc_id, is_new = await repo.upsert_document(doc)
            ingested += 1
            log.info(
                "corpus.ingested",
                path=str(path),
                document_id=doc_id,
                is_new=is_new,
                chunks=len(chunks),
                year=meta.year,
            )
        except Exception as exc:
            failed += 1
            err_msg = f"{type(exc).__name__}: {exc}"
            errors.append((str(path), err_msg))
            log.error("corpus.ingest.error", path=str(path), error=err_msg)

    result = IngestResult(
        files_seen=len(files),
        skipped_unchanged=skipped,
        ingested=ingested,
        failed=failed,
        errors=errors,
    )
    log.info(
        "corpus.ingest.done",
        files_seen=result.files_seen,
        ingested=result.ingested,
        skipped=result.skipped_unchanged,
        failed=result.failed,
    )
    return result
