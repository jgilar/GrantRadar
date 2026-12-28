-- Migración 0009: procedencia del plazo y telemetría de su acierto.
--
-- Hasta ahora `opportunities.deadline` solo lo escribía BDNS desde
-- `fechaFinSolicitud`, así que un valor no nulo era implícitamente registral.
-- Al empezar a deducir fechas del texto de las bases y del LLM, esa suposición
-- deja de sostenerse sola: sin marca de origen, el panel y el correo no pueden
-- distinguir "consta en el registro" de "lo hemos calculado", y una fecha
-- deducida presentada como firme es peor que no tener fecha. La escala de
-- precedencia vive en src/grant_radar/deadline/model.py.

-- (1) Procedencia del plazo vigente.
ALTER TABLE opportunities ADD COLUMN deadline_origin TEXT NOT NULL DEFAULT 'desconocido';
ALTER TABLE opportunities ADD COLUMN deadline_confidence REAL;
ALTER TABLE opportunities ADD COLUMN deadline_evidence TEXT;
ALTER TABLE opportunities ADD COLUMN deadline_source_url TEXT;
ALTER TABLE opportunities ADD COLUMN deadline_resolved_at TEXT;

-- Backfill seguro: ningún crawler distinto de BDNS ha escrito nunca `deadline`,
-- así que todo lo que ya tiene fecha viene del registro.
UPDATE opportunities
   SET deadline_origin = 'registro', deadline_confidence = 1.0
 WHERE deadline IS NOT NULL AND deadline_origin = 'desconocido';

-- El correo y el panel ordenan por urgencia: sin índice, cada listado es un
-- scan completo de la tabla.
CREATE INDEX IF NOT EXISTS idx_opportunities_deadline ON opportunities(deadline);

-- (2) Telemetría del botón «¿estaba bien el plazo?» del panel.
--
-- El plazo y su procedencia se COPIAN en el momento del juicio en vez de
-- mirarse por JOIN: una resolución posterior puede reescribir
-- `opportunities.deadline`, y entonces la medición estaría atribuyendo el
-- acierto a un origen que la persona no llegó a ver. Es el mismo motivo por el
-- que triage_decisions (0008) congela el veredicto del gate.
--
-- Y por la misma razón, ON DELETE SET NULL y no CASCADE: la tabla existe para
-- sobrevivir a la fila que la originó. Cada registro lleva su propio snapshot,
-- así que una huérfana sigue contando en los agregados.
CREATE TABLE IF NOT EXISTS deadline_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER,
    veredicto TEXT NOT NULL,              -- 'correcto' | 'incorrecto' | 'corregido'
    deadline_juzgado TEXT,                -- lo que mostraba el panel (NULL = "sin plazo")
    origen_juzgado TEXT NOT NULL,
    confianza_juzgada REAL,
    fecha_real TEXT,                      -- solo con veredicto='corregido'
    created_at TEXT NOT NULL,             -- ISO datetime UTC
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_deadline_feedback_origen
    ON deadline_feedback(origen_juzgado);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0009_deadline_provenance', datetime('now'));
