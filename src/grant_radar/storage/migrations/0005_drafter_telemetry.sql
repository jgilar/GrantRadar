-- Migración 0005: telemetría completa del drafter para dataset DSPy-ready.
--
-- Añade ratio continuo en draft_section_proposals + prompt_version en draft_runs.
-- Crea draft_telemetry (1:1 con proposals) que persiste textos íntegros del LLM
-- cuando GRANT_DRAFTER_TELEMETRY=true. Permite optimización retroactiva de prompts
-- sin necesitar nuevos schemas más adelante.

-- (1) Métrica continua principal en proposals
ALTER TABLE draft_section_proposals ADD COLUMN text_similarity_ratio REAL;

-- (2) Versión del prompt usada en cada run — bumpear manualmente en
-- section_editor.py cuando se edite el system prompt.
ALTER TABLE draft_runs ADD COLUMN prompt_version TEXT DEFAULT 'v1';

-- (3) Índices para queries de agregación rápidas
CREATE INDEX IF NOT EXISTS idx_proposals_section_ratio
    ON draft_section_proposals(section_label, text_similarity_ratio);
CREATE INDEX IF NOT EXISTS idx_proposals_outcome
    ON draft_section_proposals(outcome);

-- (4) Telemetría pesada (textos completos). 1:1 con draft_section_proposals.
-- Solo se rellena si GRANT_DRAFTER_TELEMETRY=true.
CREATE TABLE IF NOT EXISTS draft_telemetry (
    proposal_id INTEGER PRIMARY KEY REFERENCES draft_section_proposals(id) ON DELETE CASCADE,
    -- Inputs (lo que vio el LLM)
    original_section_text TEXT NOT NULL,
    convo_diff_snapshot TEXT,
    user_prompt TEXT,
    system_prompt_version TEXT,
    -- Outputs (lo que devolvió el LLM)
    raw_llm_output TEXT,
    proposed_text TEXT,
    -- Ground truth (lo que sobrevivió tras edición humana)
    finalized_section_text TEXT,
    -- Metadatos LLM
    model TEXT,
    eval_count INTEGER,
    prompt_eval_count INTEGER,
    latency_seconds REAL,
    captured_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_telemetry_version
    ON draft_telemetry(system_prompt_version);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0005_drafter_telemetry', datetime('now'));
