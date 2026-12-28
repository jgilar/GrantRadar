-- Migración inicial: opportunities + notifications + starter_docs.
-- WAL + synchronous=NORMAL para resistir múltiples writers concurrentes.

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

-- Tabla principal: cada convocatoria detectada (filtrada o no).
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,                      -- "boe" | "tavily" | "rss:..." | "tracker"
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    organism TEXT,
    deadline TEXT,                             -- ISO date
    amount_eur INTEGER,
    raw_text TEXT NOT NULL DEFAULT '',
    convocatoria_pdf_path TEXT,
    detected_at TEXT NOT NULL,                 -- ISO datetime UTC
    matches_ong_profile INTEGER NOT NULL DEFAULT 0,  -- bool
    profile_match_reason TEXT,                 -- explicación textual del filtro
    is_recurrent INTEGER NOT NULL DEFAULT 0,   -- bool, set en M3
    previous_year_match_id INTEGER,            -- FK a opportunities.id
    triaging_status TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'preparing' | 'ignored' | 'presented'
    triaging_decided_at TEXT,
    FOREIGN KEY (previous_year_match_id) REFERENCES opportunities(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_opportunities_detected_at ON opportunities(detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_opportunities_source ON opportunities(source);
CREATE INDEX IF NOT EXISTS idx_opportunities_triaging ON opportunities(triaging_status);
CREATE INDEX IF NOT EXISTS idx_opportunities_matches ON opportunities(matches_ong_profile);

-- Log de notificaciones enviadas (email/push). Idempotencia.
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER,
    kind TEXT NOT NULL,                        -- 'new_opportunity' | 'deadline_open' | 'starter_ready' | 'error' | 'test'
    channel TEXT NOT NULL,                     -- 'email' | 'ntfy'
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,                      -- 'sent' | 'failed'
    error_message TEXT,
    sent_at TEXT NOT NULL,                     -- ISO datetime UTC
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_notifications_sent_at ON notifications(sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_opportunity ON notifications(opportunity_id);

-- Starter docs generados (M4). Tabla creada ahora para evitar segunda migración.
CREATE TABLE IF NOT EXISTS starter_docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL,
    mode TEXT NOT NULL,                        -- 'from_previous_exact' | 'from_previous_analogous' | 'from_outline'
    base_document_id INTEGER,                  -- id de corpus_documents si modo previous_*
    docx_path TEXT NOT NULL,
    sections_to_modify_json TEXT NOT NULL DEFAULT '[]',
    references_used_json TEXT NOT NULL DEFAULT '[]',
    diff_summary_json TEXT,
    status TEXT NOT NULL DEFAULT 'ready',      -- 'pending' | 'building' | 'ready' | 'presented' | 'discarded'
    generated_at TEXT NOT NULL,
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_starter_docs_opportunity ON starter_docs(opportunity_id);
CREATE INDEX IF NOT EXISTS idx_starter_docs_status ON starter_docs(status);

-- Tabla de control de migraciones aplicadas.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0001_init', datetime('now'));
