"""Wrapper de SQLite FTS5 para búsqueda BM25 sobre el corpus.

Operaciones:
- `upsert_document`: registra un CorpusDocument + sus chunks. Idempotente por file_hash.
- `search_chunks`: top-K chunks por relevancia BM25, opcionalmente filtrados.
- `search_documents`: top-K documentos completos (agregando BM25 de sus chunks).
- `delete_document`: borra documento + chunks (CASCADE) — útil al re-ingestar versiones.

FTS5 query language: nuestros usuarios escriben queries naturales (ej. "infancia rural").
Las normalizamos para que sean válidas en FTS5 (escapar comillas, dividir por espacios
con AND implícito, soportar comillas para frase exacta).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from grant_radar.corpus.base import (
    CorpusDocument,
    CorpusDocumentHit,
    CorpusHit,
    SectionLabel,
)
from grant_radar.storage.db import connect

log = structlog.get_logger(__name__)


# === Query sanitization ===

# Caracteres que necesitan escape en FTS5: comillas dobles. Quitamos paréntesis y
# operadores extraños para evitar inyección de operadores FTS5 inesperados.
# Caracteres que FTS5 trata como puntuación o sintaxis. Los reemplazamos por
# espacio antes de tokenizar. Lista ampliada tras detectar fallos con títulos
# del BOE/BDNS que contienen comas, puntos, hashes, slashes, etc.
_FTS_UNSAFE = re.compile(r'[\"()\[\]\{\}\^\$:,;.!?#@/\\*+=<>~|&%`]')

# Stopwords en español (sin acentos ya que el tokenizer FTS5 los quita).
# Lista deliberadamente corta — el filtro <4 chars se queda con muchas; añadimos
# las que sí pasan el filtro pero son ruido para retrieval.
_STOPWORDS: frozenset[str] = frozenset({
    "para", "como", "este", "esta", "estos", "estas", "pero", "donde", "cuando",
    "sobre", "entre", "todos", "todas", "porque", "tambien", "segun", "desde",
    "hasta", "ante", "tras", "ello", "todo", "toda",
})


def _sanitize_fts_query(query: str, *, operator: str = "OR") -> str:
    """Convierte una query de usuario a una query FTS5 válida.

    - "infancia rural" → "infancia OR rural" (default OR para mejor recall;
      BM25 sigue ordenando por relevancia).
    - 'frase exacta "subvenciones ong"' → 'frase OR exacta OR "subvenciones ong"'.
    - Tokens cortos (<3 chars) y stopwords se descartan.
    - Frases entrecomilladas se preservan literales.
    """
    query = query.strip()
    if not query:
        return ""

    # Detectar frases entrecomilladas y preservarlas.
    phrases: list[str] = []
    def _stash_phrase(match: re.Match[str]) -> str:
        phrases.append(match.group(1))
        return f"__FR{len(phrases) - 1}__"

    cleaned = re.sub(r'"([^"]+)"', _stash_phrase, query)
    cleaned = _FTS_UNSAFE.sub(" ", cleaned)
    tokens: list[str] = []
    for raw in cleaned.split():
        if raw.startswith("__FR") and raw.endswith("__"):
            tokens.append(raw)
            continue
        tok = raw.lower()
        if len(tok) < 3:
            continue
        # Normalizar acentos para comparar con stopwords.
        import unicodedata
        nfkd = unicodedata.normalize("NFKD", tok)
        tok_no_acc = "".join(c for c in nfkd if not unicodedata.combining(c))
        if tok_no_acc in _STOPWORDS:
            continue
        tokens.append(raw)

    rebuilt: list[str] = []
    for tok in tokens:
        if tok.startswith("__FR") and tok.endswith("__"):
            idx = int(tok[4:-2])
            phrase = phrases[idx].replace('"', "")
            rebuilt.append(f'"{phrase}"')
        else:
            # Envolver tokens individuales en comillas dobles fuerza a FTS5 a
            # tratarlos como literales. Sin esto, palabras como "La" se
            # interpretan como nombres de columna y la query peta con
            # `no such column: La`. También evita que palabras lookalike a
            # operadores ("OR", "AND", "NOT") cambien la semántica.
            sanitized = tok.replace('"', "")
            if sanitized:
                rebuilt.append(f'"{sanitized}"')
    if not rebuilt:
        return ""
    op = " OR " if operator.upper() == "OR" else " AND "
    return op.join(rebuilt)


# === Repos ===

class CorpusRepo:
    """Acceso a corpus_documents + corpus_chunks + FTS5."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    async def upsert_document(self, doc: CorpusDocument) -> tuple[int, bool]:
        """Inserta o reemplaza un documento + sus chunks. Idempotente por file_hash.

        Si el file_hash ya existe, se borra el documento previo (CASCADE chunks)
        y se reinserta — más simple que diff de chunks.
        Devuelve (document_id, is_new).
        """
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT id FROM corpus_documents WHERE file_hash = ?",
                (doc.file_hash,),
            )
            existing = await cursor.fetchone()

            if existing is not None:
                await conn.execute(
                    "DELETE FROM corpus_documents WHERE id = ?",
                    (existing["id"],),
                )

            cursor = await conn.execute(
                """
                INSERT INTO corpus_documents (
                    file_hash, file_path, file_name, mime_type,
                    year, organism, theme, convocatoria_id, amount_eur,
                    title, n_chunks, n_chars, raw_text,
                    ingested_at, last_modified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.file_hash,
                    str(doc.file_path),
                    doc.file_name,
                    doc.mime_type,
                    doc.year,
                    doc.organism,
                    doc.theme,
                    doc.convocatoria_id,
                    doc.amount_eur,
                    doc.title,
                    len(doc.chunks),
                    doc.n_chars,
                    doc.raw_text,
                    datetime.now(UTC).isoformat(),
                    doc.last_modified_at.isoformat() if doc.last_modified_at else None,
                ),
            )
            doc_id = int(cursor.lastrowid)  # type: ignore[arg-type]

            for chunk in doc.chunks:
                await conn.execute(
                    """
                    INSERT INTO corpus_chunks (
                        document_id, section_label, section_title,
                        chunk_index, text, n_chars
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        chunk.section_label,
                        chunk.section_title,
                        chunk.chunk_index,
                        chunk.text,
                        len(chunk.text),
                    ),
                )

            await conn.commit()
            return doc_id, existing is None

    async def delete_document(self, document_id: int) -> None:
        async with connect(self.db_path) as conn:
            await conn.execute(
                "DELETE FROM corpus_documents WHERE id = ?",
                (document_id,),
            )
            await conn.commit()

    async def hashes_seen(self) -> set[str]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute("SELECT file_hash FROM corpus_documents")
            rows = await cursor.fetchall()
            return {r["file_hash"] for r in rows}

    async def fetch_chunks_by_ids(self, chunk_ids: list[int]) -> list[CorpusHit]:
        """Recupera chunks específicos por ID (sin BM25 — orden preservado)."""
        if not chunk_ids:
            return []
        placeholders = ",".join("?" * len(chunk_ids))
        sql = f"""
            SELECT
                c.id            AS chunk_id,
                c.document_id   AS document_id,
                c.section_label AS section_label,
                c.text          AS text,
                d.title         AS doc_title,
                d.year          AS doc_year,
                d.organism      AS doc_organism,
                d.theme         AS doc_theme
            FROM corpus_chunks c
            JOIN corpus_documents d ON d.id = c.document_id
            WHERE c.id IN ({placeholders})
        """
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql, chunk_ids)
            rows = await cursor.fetchall()
        # Preserve input order.
        by_id = {
            r["chunk_id"]: CorpusHit(
                chunk_id=r["chunk_id"],
                document_id=r["document_id"],
                section_label=r["section_label"],
                text=r["text"],
                bm25_score=0.0,  # no BM25 cuando se piden por ID
                document_title=r["doc_title"],
                document_year=r["doc_year"],
                document_organism=r["doc_organism"],
                document_theme=r["doc_theme"],
            )
            for r in rows
        }
        return [by_id[i] for i in chunk_ids if i in by_id]

    async def list_documents(self) -> list[dict[str, Any]]:
        async with connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT id, file_name, file_path, mime_type, year, organism, theme,
                       convocatoria_id, amount_eur, title, n_chunks, n_chars
                FROM corpus_documents
                ORDER BY year DESC, id DESC
                """
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def search_chunks(
        self,
        query: str,
        *,
        sections: list[SectionLabel] | None = None,
        year_range: tuple[int | None, int | None] | None = None,
        organism: str | None = None,
        theme: str | None = None,
        k: int = 8,
    ) -> list[CorpusHit]:
        """Búsqueda BM25 sobre chunks con filtros opcionales."""
        fts_query = _sanitize_fts_query(query)
        if not fts_query:
            return []

        # bm25() de FTS5 devuelve menor=mejor; lo invertimos para devolver score positivo.
        sql = """
            SELECT
                c.id              AS chunk_id,
                c.document_id     AS document_id,
                c.section_label   AS section_label,
                c.text            AS text,
                bm25(corpus_chunks_fts) AS bm25_raw,
                d.title           AS doc_title,
                d.year            AS doc_year,
                d.organism        AS doc_organism,
                d.theme           AS doc_theme
            FROM corpus_chunks_fts f
            JOIN corpus_chunks c ON c.id = f.rowid
            JOIN corpus_documents d ON d.id = c.document_id
            WHERE corpus_chunks_fts MATCH ?
        """
        params: list[Any] = [fts_query]

        if sections:
            placeholders = ",".join("?" * len(sections))
            sql += f" AND c.section_label IN ({placeholders})"
            params.extend(sections)
        if year_range:
            ymin, ymax = year_range
            if ymin is not None:
                sql += " AND d.year >= ?"
                params.append(ymin)
            if ymax is not None:
                sql += " AND d.year <= ?"
                params.append(ymax)
        if organism:
            sql += " AND d.organism = ?"
            params.append(organism)
        if theme:
            sql += " AND d.theme = ?"
            params.append(theme)

        sql += " ORDER BY bm25_raw LIMIT ?"
        params.append(k)

        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()

        return [
            CorpusHit(
                chunk_id=r["chunk_id"],
                document_id=r["document_id"],
                section_label=r["section_label"],
                text=r["text"],
                bm25_score=-r["bm25_raw"],  # invertido: mayor = mejor
                document_title=r["doc_title"],
                document_year=r["doc_year"],
                document_organism=r["doc_organism"],
                document_theme=r["doc_theme"],
            )
            for r in rows
        ]

    async def search_documents(
        self,
        query: str,
        *,
        year_range: tuple[int | None, int | None] | None = None,
        organism: str | None = None,
        theme: str | None = None,
        k: int = 5,
    ) -> list[CorpusDocumentHit]:
        """Búsqueda BM25 agregada por documento (suma de scores de sus chunks).

        Útil para `from_previous_analogous`: queremos solicitudes pasadas similares
        completas, no fragmentos sueltos.
        """
        fts_query = _sanitize_fts_query(query)
        if not fts_query:
            return []

        # bm25() solo se puede usar en queries que tocan directamente la FTS5
        # table y SQLite es estricto con el contexto. Estrategia robusta:
        # (1) traer todos los matches con su score como en search_chunks,
        # (2) agregar por document_id en Python aplicando los filtros a los
        # joins de la primera query.
        sql = """
            SELECT
                c.document_id AS document_id,
                d.title       AS title,
                d.year        AS year,
                d.organism    AS organism,
                d.theme       AS theme,
                d.file_path   AS file_path,
                bm25(corpus_chunks_fts) AS bm25_raw
            FROM corpus_chunks_fts f
            JOIN corpus_chunks c ON c.id = f.rowid
            JOIN corpus_documents d ON d.id = c.document_id
            WHERE corpus_chunks_fts MATCH ?
        """
        params: list[Any] = [fts_query]

        if year_range:
            ymin, ymax = year_range
            if ymin is not None:
                sql += " AND d.year >= ?"
                params.append(ymin)
            if ymax is not None:
                sql += " AND d.year <= ?"
                params.append(ymax)
        if organism:
            sql += " AND d.organism = ?"
            params.append(organism)
        if theme:
            sql += " AND d.theme = ?"
            params.append(theme)

        async with connect(self.db_path) as conn:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()

        # Agregar por document_id (sumando -bm25 = mayor mejor).
        agg: dict[int, dict[str, Any]] = {}
        for r in rows:
            doc_id = r["document_id"]
            score = -r["bm25_raw"]
            entry = agg.setdefault(
                doc_id,
                {
                    "document_id": doc_id,
                    "title": r["title"],
                    "year": r["year"],
                    "organism": r["organism"],
                    "theme": r["theme"],
                    "file_path": r["file_path"],
                    "score": 0.0,
                    "n_matching_chunks": 0,
                },
            )
            entry["score"] += score
            entry["n_matching_chunks"] += 1

        ranked = sorted(agg.values(), key=lambda e: e["score"], reverse=True)
        return [
            CorpusDocumentHit(
                document_id=e["document_id"],
                title=e["title"],
                year=e["year"],
                organism=e["organism"],
                theme=e["theme"],
                file_path=e["file_path"],
                score=e["score"],
                n_matching_chunks=e["n_matching_chunks"],
            )
            for e in ranked[:k]
        ]
