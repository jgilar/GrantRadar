-- Migración 0003: tracking de convocatorias recurrentes + PDFs descargados.
--
-- (1) `convocatorias_pdfs`: PDFs de convocatorias descargados por el crawler
--     extractor. Vinculados a una opportunity. Reutilizables por el diff_engine
--     entre años.
-- (2) Index sobre opportunities para queries de matching/recurrencia (year+organism).
-- (3) `tracker_state`: estado del tracker recurrente (cuándo vimos por última
--     vez una convocatoria conocida, en qué edición).

CREATE TABLE IF NOT EXISTS convocatorias_pdfs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL,
    file_hash TEXT NOT NULL UNIQUE,           -- sha256 del PDF
    file_path TEXT NOT NULL,                  -- ruta absoluta en data/convocatorias/
    source_url TEXT NOT NULL,
    extracted_text TEXT NOT NULL DEFAULT '',  -- texto plano para diff_engine
    n_pages INTEGER,
    n_chars INTEGER NOT NULL DEFAULT 0,
    downloaded_at TEXT NOT NULL,
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_convocatorias_pdfs_opp ON convocatorias_pdfs(opportunity_id);

-- Estado del tracker. Una fila por entrada en tracker.yaml.
-- `tracker_key` es un slug estable (ej. "irpf-derechos-sociales") definido en YAML.
CREATE TABLE IF NOT EXISTS tracker_state (
    tracker_key TEXT PRIMARY KEY,
    last_seen_opportunity_id INTEGER,
    last_seen_at TEXT,
    last_known_year INTEGER,
    notes TEXT,
    FOREIGN KEY (last_seen_opportunity_id) REFERENCES opportunities(id) ON DELETE SET NULL
);

-- Para que el matcher recurrence/classifier pueda agrupar histórico
-- por organism + tema sin scan completo.
CREATE INDEX IF NOT EXISTS idx_opportunities_organism ON opportunities(organism);
-- Year virtual: extraído del título o detected_at; consultas usan strftime
-- sobre detected_at, no índice extra necesario.

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0003_recurrence', datetime('now'));
