-- Migración 0002: indexación del corpus con SQLite FTS5.
--
-- Diseño:
--   - corpus_documents: una fila por archivo del corpus (DOCX/PDF/ODT).
--     Metadatos editables a mano: año, organismo, tema, importe.
--   - corpus_chunks: chunks (secciones detectadas) de cada documento.
--   - corpus_chunks_fts: tabla virtual FTS5 con BM25 y tokenizer unicode61.
--
-- FTS5 config:
--   - tokenize='unicode61 remove_diacritics 2': matching insensible a acentos.
--   - prefix='2 3 4': permite búsquedas de prefijo (ej. "infan*").
--   - content='corpus_chunks' content_rowid='id': external content table,
--     evita duplicar el texto en disco.

CREATE TABLE IF NOT EXISTS corpus_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_hash TEXT NOT NULL UNIQUE,           -- sha256 del fichero
    file_path TEXT NOT NULL,                  -- ruta absoluta o relativa al corpus_dir
    file_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,                  -- 'pdf' | 'docx' | 'odt'
    -- Metadatos extraídos heurísticamente (editables manualmente por la usuaria
    -- en M5+ a través del API).
    year INTEGER,
    organism TEXT,
    theme TEXT,                               -- línea editable (infancia, cooperación...)
    convocatoria_id TEXT,                     -- ID de la convocatoria a la que respondió
    amount_eur INTEGER,
    title TEXT,                               -- título del documento (extraído o filename)
    n_chunks INTEGER NOT NULL DEFAULT 0,
    n_chars INTEGER NOT NULL DEFAULT 0,
    raw_text TEXT NOT NULL DEFAULT '',        -- texto plano completo (para diff_engine y eval)
    ingested_at TEXT NOT NULL,
    last_modified_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_corpus_documents_year ON corpus_documents(year);
CREATE INDEX IF NOT EXISTS idx_corpus_documents_organism ON corpus_documents(organism);
CREATE INDEX IF NOT EXISTS idx_corpus_documents_theme ON corpus_documents(theme);
CREATE INDEX IF NOT EXISTS idx_corpus_documents_convocatoria ON corpus_documents(convocatoria_id);

CREATE TABLE IF NOT EXISTS corpus_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL,
    section_label TEXT NOT NULL,              -- 'entidad' | 'mision' | 'proyecto' | 'justificacion' | 'presupuesto' | 'equipo' | 'impacto' | 'otros'
    section_title TEXT,                       -- heading literal del documento
    chunk_index INTEGER NOT NULL,             -- orden dentro del documento
    text TEXT NOT NULL,
    n_chars INTEGER NOT NULL,
    FOREIGN KEY (document_id) REFERENCES corpus_documents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_corpus_chunks_document ON corpus_chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_corpus_chunks_section ON corpus_chunks(section_label);

-- Tabla virtual FTS5. Usa external content para evitar duplicar el texto.
CREATE VIRTUAL TABLE IF NOT EXISTS corpus_chunks_fts USING fts5(
    text,
    section_label UNINDEXED,
    document_id UNINDEXED,
    content='corpus_chunks',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2',
    prefix='2 3 4'
);

-- Triggers para mantener FTS5 sincronizada con la tabla content.
CREATE TRIGGER IF NOT EXISTS corpus_chunks_ai AFTER INSERT ON corpus_chunks BEGIN
    INSERT INTO corpus_chunks_fts(rowid, text, section_label, document_id)
    VALUES (new.id, new.text, new.section_label, new.document_id);
END;

CREATE TRIGGER IF NOT EXISTS corpus_chunks_ad AFTER DELETE ON corpus_chunks BEGIN
    INSERT INTO corpus_chunks_fts(corpus_chunks_fts, rowid, text, section_label, document_id)
    VALUES ('delete', old.id, old.text, old.section_label, old.document_id);
END;

CREATE TRIGGER IF NOT EXISTS corpus_chunks_au AFTER UPDATE ON corpus_chunks BEGIN
    INSERT INTO corpus_chunks_fts(corpus_chunks_fts, rowid, text, section_label, document_id)
    VALUES ('delete', old.id, old.text, old.section_label, old.document_id);
    INSERT INTO corpus_chunks_fts(rowid, text, section_label, document_id)
    VALUES (new.id, new.text, new.section_label, new.document_id);
END;

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0002_corpus_fts', datetime('now'));
