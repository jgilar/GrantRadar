-- Migración 0008: por qué se descarta cada convocatoria.
--
-- Hasta ahora se guardaba la decisión (`triaging_status`) pero no el motivo, así
-- que afinar el perfil de la ONG y el prompt del gate se hacía a ojo. El
-- vocabulario cerrado vive en src/grant_radar/triage/reasons.py.

-- (1) Motivo vigente de cada opportunity. Sin CHECK, igual que `triaging_status`:
-- en SQLite ampliar el vocabulario después obligaría a recrear la tabla entera, y
-- la validación ya la hace Python contra REASON_SLUGS.
ALTER TABLE opportunities ADD COLUMN triaging_reason TEXT;
ALTER TABLE opportunities ADD COLUMN triaging_note TEXT;

-- (2) Registro append-only de cada decisión, con el veredicto del gate CONGELADO.
--
-- El snapshot es el punto de todo esto: `reevaluate` sobreescribe gate_verdicts por
-- UPSERT, así que un JOIN a posteriori compara el gate de hoy contra decisiones de
-- ayer. Sin congelar, el día que se cambie el prompt para mejorarlo se pierde la
-- medida de si mejoró — el mismo motivo por el que draft_telemetry guarda el texto
-- que vio el LLM en vez de recalcularlo.
--
-- ON DELETE SET NULL y no CASCADE: esta tabla existe para sobrevivir, y cascadear
-- el borrado destruiría justo el archivo que se quiere conservar. Se sigue el
-- precedente de `notifications` (0001_init), que también es un registro de lo que
-- pasó. Cada fila lleva su propio snapshot, así que una huérfana sigue contando en
-- los agregados.
CREATE TABLE IF NOT EXISTS triage_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER,
    status TEXT NOT NULL,                      -- estado al que se pasó
    reason TEXT,                               -- solo con status='ignored'
    note TEXT,                                 -- comentario libre opcional
    decided_at TEXT NOT NULL,                  -- ISO datetime UTC
    -- Veredicto del gate tal y como estaba al decidir (NULL si no lo había evaluado)
    gate_encaje_perfil REAL,
    gate_tipo_pagina TEXT,
    gate_elegible INTEGER,
    gate_territorio_aplica INTEGER,
    gate_plazo_vigente INTEGER,
    gate_modelo TEXT,
    gate_evaluated_at TEXT,
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_triage_decisions_opp
    ON triage_decisions(opportunity_id);
CREATE INDEX IF NOT EXISTS idx_triage_decisions_reason
    ON triage_decisions(reason, decided_at);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0008_triage_reason', datetime('now'));
