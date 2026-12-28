-- Migración 0004: drafter (M8) — base memoria sugerida/seleccionada por opp,
-- registros de runs del LLM y propuestas por sección, vinculación corpus↔opp.

-- (1) Campos en opportunities para mostrar la memoria base elegida en el
-- dashboard sin esperar a que se genere el borrador con LLM.
--
-- - `suggested_base_doc_id`: la elige el sistema con BM25 + previous_year_match_id.
-- - `suggested_base_confidence`: "high" | "medium" | "low" | "none".
-- - `selected_base_doc_id`: override manual del usuario desde el modal del
--   selector. Si está NULL se usa la sugerida.
ALTER TABLE opportunities ADD COLUMN suggested_base_doc_id INTEGER
    REFERENCES corpus_documents(id) ON DELETE SET NULL;
ALTER TABLE opportunities ADD COLUMN suggested_base_confidence TEXT;
ALTER TABLE opportunities ADD COLUMN selected_base_doc_id INTEGER
    REFERENCES corpus_documents(id) ON DELETE SET NULL;

-- (2) draft_runs: cada vez que se ejecuta el drafter (LLM) sobre una opp.
CREATE TABLE IF NOT EXISTS draft_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    base_doc_id INTEGER REFERENCES corpus_documents(id) ON DELETE SET NULL,
    base_doc_confidence TEXT,                  -- "high"|"medium"|"low"|"none"
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,                      -- "running"|"ok"|"error"
    error TEXT,
    n_sections_total INTEGER,
    n_sections_proposed INTEGER,
    n_sections_kept INTEGER,
    latency_seconds REAL,
    model TEXT,
    output_path TEXT
);

CREATE INDEX IF NOT EXISTS idx_draft_runs_opp ON draft_runs(opp_id);
CREATE INDEX IF NOT EXISTS idx_draft_runs_status ON draft_runs(status);

-- (3) Propuestas individuales por sección dentro de un run.
-- `outcome` se rellena al reingestar el borrador finalizado.
CREATE TABLE IF NOT EXISTS draft_section_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES draft_runs(id) ON DELETE CASCADE,
    section_label TEXT NOT NULL,
    action TEXT NOT NULL,                      -- "keep"|"replace"|"augment"
    reason TEXT,
    original_chars INTEGER,
    proposed_chars INTEGER,
    outcome TEXT,                              -- "accepted"|"rejected"|"modified"
    outcome_detected_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_proposals_run ON draft_section_proposals(run_id);

-- (4) Vinculación explícita corpus_document ↔ opportunity. Una memoria
-- finalizada queda asociada a la opp para que `base_finder` la prefiera el
-- año siguiente.
CREATE TABLE IF NOT EXISTS corpus_to_opp (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    corpus_doc_id INTEGER NOT NULL REFERENCES corpus_documents(id) ON DELETE CASCADE,
    opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                        -- "finalized_draft"|"manual_link"
    linked_at TEXT NOT NULL,
    UNIQUE(corpus_doc_id, opp_id, kind)
);

CREATE INDEX IF NOT EXISTS idx_corpus_to_opp_corpus ON corpus_to_opp(corpus_doc_id);
CREATE INDEX IF NOT EXISTS idx_corpus_to_opp_opp ON corpus_to_opp(opp_id);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0004_drafter', datetime('now'));
