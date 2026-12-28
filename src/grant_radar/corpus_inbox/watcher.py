"""Watcher del inbox del corpus (sirve a WebDAV + Syncthing simultáneamente).

Vigila `inbox_dir` (típicamente `/var/corpus_inbox` montado por compose) con
`watchfiles` (inotify cross-platform). Cualquier creación, modificación o
eliminación de PDF/DOCX/ODT dentro dispara una **reindexación parcial**.

Estrategia de reindexación:
- Si un fichero nuevo aparece o cambia: copia idempotente al `corpus_dir`
  oficial y llama a `ingest_corpus` que ya es idempotente por sha256.
- Si se elimina del inbox: NO eliminamos del corpus (decisión conservadora —
  la usuaria puede haber movido el fichero accidentalmente).
- Sub-convención: si la ruta cae bajo `<inbox>/finalizadas/` Y el filename
  matchea `<opp_id>__final.docx`, también vinculamos a la opp y disparamos
  `analyze_outcomes` para medir aceptación de propuestas (M8 sesión 3).

Coalescencia: aplicamos un debounce de 2s para evitar reindexar 10 veces
durante una copia masiva (Syncthing arroja muchos eventos seguidos).
"""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path

import structlog
from watchfiles import awatch

from grant_radar.corpus.ingest import ingest_corpus
from grant_radar.corpus.parsers import SUPPORTED_EXTENSIONS

# Pattern para borradores finalizados: <opp_id>__final.docx
_FINAL_PATTERN = re.compile(r"^(\d+)__final\.docx$", re.IGNORECASE)

log = structlog.get_logger(__name__)

DEBOUNCE_SECONDS = 2.0


def _is_supported(path: Path) -> bool:
    return path.is_file() and path.suffix.lower().lstrip(".") in SUPPORTED_EXTENSIONS


def _mirror_to_corpus(inbox: Path, corpus_dir: Path, changed: set[Path]) -> list[Path]:
    """Copia los ficheros soportados del inbox al corpus_dir (skip si ya existe
    el mismo path con mismo mtime+size — copia2 lo gestiona)."""
    corpus_dir.mkdir(parents=True, exist_ok=True)
    mirrored: list[Path] = []
    for src in changed:
        if not _is_supported(src):
            continue
        try:
            rel = src.relative_to(inbox)
        except ValueError:
            rel = Path(src.name)
        dst = corpus_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dst)
            mirrored.append(dst)
        except FileNotFoundError:
            # El fichero pudo eliminarse mientras procesábamos el evento.
            log.warning("inbox.mirror.race", src=str(src))
        except OSError as exc:
            log.warning("inbox.mirror.error", src=str(src), error=str(exc))
    return mirrored


async def _coalesce(events_iter: AsyncIterator, debounce: float) -> AsyncIterator[set[Path]]:
    """Agrupa eventos en bursts: emite un set de paths únicos cada `debounce` s
    máximo, en cuanto haya silencio (>= debounce) tras al menos un evento."""
    pending: set[Path] = set()
    while True:
        # Esperar el primer evento del próximo burst.
        try:
            batch = await events_iter.__anext__()
        except StopAsyncIteration:
            if pending:
                yield pending
            return

        for _change_kind, path in batch:
            pending.add(Path(path))

        # Esperar más eventos hasta que pase el debounce sin novedades.
        while pending:
            try:
                next_batch = await asyncio.wait_for(
                    events_iter.__anext__(), timeout=debounce
                )
                for _change_kind, path in next_batch:
                    pending.add(Path(path))
            except TimeoutError:
                break
            except StopAsyncIteration:
                break

        if pending:
            yield pending
            pending = set()


async def watch_inbox(
    inbox: Path,
    corpus_dir: Path,
    db_path: Path,
    *,
    debounce: float = DEBOUNCE_SECONDS,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Loop principal del watcher. Corre hasta que `stop_event` se setea o
    se cancela la tarea."""
    inbox.mkdir(parents=True, exist_ok=True)
    log.info("inbox.watcher.start", inbox=str(inbox), corpus_dir=str(corpus_dir))

    stop = stop_event or asyncio.Event()

    raw = awatch(inbox, stop_event=stop, recursive=True)
    coalesced = _coalesce(raw, debounce)

    async for changed in coalesced:
        log.info("inbox.watcher.batch", n_paths=len(changed))
        mirrored = _mirror_to_corpus(inbox, corpus_dir, changed)
        if not mirrored:
            continue
        try:
            result = await ingest_corpus(corpus_dir, db_path)
            log.info(
                "inbox.watcher.ingest.done",
                ingested=result.ingested,
                skipped=result.skipped_unchanged,
                failed=result.failed,
            )
        except Exception as exc:
            log.error("inbox.watcher.ingest.error", error=str(exc))
            continue

        # Sub-convención M8: borradores finalizados — vincular + analizar outcomes.
        # Detectar en `mirrored` los que matchean `finalizadas/<opp_id>__final.docx`.
        finalized_in_batch = [
            p for p in mirrored
            if "finalizadas" in p.parts and _FINAL_PATTERN.match(p.name)
        ]
        for finalized_path in finalized_in_batch:
            await _process_finalized(finalized_path, db_path)


async def _process_finalized(finalized_path: Path, db_path: Path) -> None:
    """Para un DOCX finalizado, extrae opp_id, vincula al corpus y lanza
    analyze_outcomes (M8 sesión 3). Best-effort — cualquier error se loggea."""
    match = _FINAL_PATTERN.match(finalized_path.name)
    if not match:
        return
    opp_id = int(match.group(1))

    # Buscar el corpus_doc_id por filename (ya está ingestado en este punto)
    from grant_radar.corpus.fts import CorpusRepo
    docs = await CorpusRepo(db_path).list_documents()
    target = next(
        (d for d in docs if d["file_name"] == finalized_path.name),
        None,
    )
    if target is None:
        log.warning(
            "inbox.watcher.finalized.no_corpus_doc",
            finalized_path=str(finalized_path),
        )
        return

    # 1) Vinculación corpus_doc ↔ opp para el year-over-year
    try:
        from grant_radar.drafter.base_finder import link_finalized_memoria
        await link_finalized_memoria(
            db_path, corpus_doc_id=target["id"], opp_id=opp_id
        )
    except Exception as exc:
        log.warning(
            "inbox.watcher.finalized.link_error",
            opp_id=opp_id,
            error=str(exc),
        )

    # 2) Análisis de outcomes (ratio + persistencia en proposals)
    try:
        from grant_radar.config.settings import get_settings
        from grant_radar.drafter.finalization import analyze_outcomes
        settings = get_settings()
        await analyze_outcomes(
            db_path,
            opp_id=opp_id,
            finalized_path=finalized_path,
            settings=settings,
        )
    except Exception as exc:
        log.warning(
            "inbox.watcher.finalized.analyze_error",
            opp_id=opp_id,
            error=str(exc),
        )


async def run_watcher_until_signal(inbox: Path, corpus_dir: Path, db_path: Path) -> None:
    """Versión CLI: corre el watcher y captura SIGTERM/SIGINT cleanly."""
    import signal

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _stop_signal(*_: object) -> None:
        log.info("inbox.watcher.signal_received")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, _stop_signal)

    await watch_inbox(inbox, corpus_dir, db_path, stop_event=stop)
    log.info("inbox.watcher.stopped")
