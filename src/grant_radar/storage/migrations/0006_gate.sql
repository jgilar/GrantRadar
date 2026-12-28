-- Fase 2: veredictos del gate único y estado de los watchers privados.

-- Un veredicto por opportunity (el último gana: el gate es idempotente y se
-- puede re-ejecutar sobre lo ya sembrado con `reevaluate`).
CREATE TABLE IF NOT EXISTS gate_verdicts (
    opportunity_id INTEGER PRIMARY KEY,
    tipo_pagina TEXT NOT NULL,
    elegible INTEGER NOT NULL,            -- bool: entidades sin ánimo de lucro
    territorio_aplica INTEGER NOT NULL,   -- bool
    plazo_vigente INTEGER NOT NULL,       -- bool
    encaje_perfil REAL NOT NULL,          -- 0..1
    titulo_limpio TEXT,
    deadline_iso TEXT,
    resumen_1_linea TEXT,
    origen TEXT NOT NULL DEFAULT 'llm',   -- 'llm' | 'determinista'
    modelo TEXT,
    evaluated_at TEXT NOT NULL,
    raw_json TEXT,
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_gate_verdicts_tipo
    ON gate_verdicts(tipo_pagina);

-- Estado de los watchers de financiadores privados: hash del contenido para
-- disparar la extracción LLM solo cuando la página cambia.
CREATE TABLE IF NOT EXISTS watcher_state (
    key TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    content_hash TEXT,
    last_checked_at TEXT,
    last_changed_at TEXT,
    http_status INTEGER,
    error TEXT
);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0006_gate', datetime('now'));
