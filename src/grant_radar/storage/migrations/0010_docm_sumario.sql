-- Archivo del sumario diario del DOCM (auditoría 13/08/2026, hallazgo 8).
--
-- Por qué existe
-- ==============
-- El crawler pedía el sumario con `sumario.do?fechaDocm=...`, un parámetro que
-- el servidor ignora: devolvía SIEMPRE el boletín del día. El fallo era mudo, y
-- mientras duró no hubo backfill ni fecha de publicación fiable.
--
-- El endpoint bueno (`cambiarBoletin.do?fecha=YYYYMMDD`) sí permite reconstruir
-- hacia atrás, así que este archivo no es la única red de seguridad que queda.
-- Sigue mereciendo la pena por dos motivos medidos:
--
--  1) La fecha de publicación en el DOCM es el dato que le falta a `deadline`
--     para los plazos contados «desde su publicación en el DOCM». Hoy se busca
--     con LLM + Tavily (`deadline/publication.py`); aquí está guardado, es
--     determinista y sale gratis. El caso de control de la auditoría —la
--     convocatoria de la Fundación Asistencial de CLM, PDF 2026_5123— consta
--     en el sumario del 28/07/2026 con su fecha en la propia ruta.
--  2) Un scraping depende de que JCCM no cambie ni la URL ni el HTML. Lo ya
--     recogido sobrevive a que cambien cualquiera de las dos.
--
-- Qué se guarda
-- =============
-- El índice completo del boletín, NO solo las disposiciones que hoy matchean
-- las keywords de subvenciones. Guardar el filtro en vez del boletín obligaría
-- a re-descargarlo entero cada vez que cambien las keywords, y deja fuera justo
-- las preguntas que aún no nos hacemos.
--
-- El HTML crudo no se guarda: ~70 KB por día para un dato que cabe en 6 KB
-- parseado, y el PDF oficial sigue estando en docm.jccm.es si hace falta el
-- original. `url` deja anotado de dónde salió cada fila.

CREATE TABLE IF NOT EXISTS docm_sumario (
    -- Día del boletín en ISO (YYYY-MM-DD). Es la clave natural: hay como mucho
    -- un boletín ordinario por día, y así una re-descarga del mismo día
    -- actualiza en vez de duplicar.
    fecha TEXT PRIMARY KEY,
    numero TEXT,                       -- «154» (del PDF docm_154.pdf)
    url TEXT NOT NULL,                 -- de dónde se descargó
    n_disposiciones INTEGER NOT NULL,
    -- [{"url":…,"titulo":…,"organismo":…}, …] — el índice del día.
    disposiciones TEXT NOT NULL,
    fetched_at TEXT NOT NULL           -- ISO datetime UTC
);

-- La consulta que justifica la tabla es «¿qué se publicó entre estas dos
-- fechas?» (resolver un plazo, o rellenar un hueco tras días caído). El
-- PRIMARY KEY sobre `fecha` ya la sirve; el índice explícito es para el purgado
-- por antigüedad, que barre por rango.
CREATE INDEX IF NOT EXISTS idx_docm_sumario_fecha ON docm_sumario(fecha);

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0010_docm_sumario', datetime('now'));
