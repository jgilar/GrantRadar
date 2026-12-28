-- Migración 0012: si el plazo se contó desde un ancla ESTIMADA.
--
-- Por qué existe
-- ==============
-- `deadline.resolver.base_date_for` ya distinguía el ancla firme de la estimada
-- (`BaseDate.estimada`), y lo hacía por el motivo correcto: cuando no consta la
-- publicación en el diario oficial, el plazo se cuenta desde el ALTA EN EL
-- REGISTRO BDNS, y el art. 20.8 de la Ley 38/2003 obliga a registrar ANTES de
-- publicar. Luego el ancla real va SIEMPRE por detrás de la estimada, y la
-- fecha que sale de contar desde ahí es un SUELO: la convocatoria cierra como
-- pronto ese día, no ese día.
--
-- Esa distinción no viajaba. Se usaba para penalizar la confianza (×0,6) y para
-- escribir «estimado,» en la evidencia, y ahí se quedaba: al persistir se
-- perdía, así que quien decide la vigencia —la consulta de abiertas del correo—
-- veía un `deadline` idéntico al de una fecha firme y cerraba sobre un suelo.
--
-- El 17/08/2026 había 16 convocatorias en producción dadas por cerradas así,
-- las 16 todavía en `pending`: nadie las descartó, las retiró el sistema. Cuatro
-- de ellas (opps 56, 58, 63 y 64) habían «cerrado» el 10 y el 11 de agosto sobre
-- suelos contados desde altas del 20 y el 21 de julio.
--
-- Por qué columna y no derivarlo
-- ==============================
-- No se puede leer de lo que ya hay:
--
--   * `deadline_origin` no lo sabe. `registro_texto` llega tanto con la fecha
--     escrita entera en `textFin` («17/09/2026», y entonces no hay ancla que
--     valga) como calculada desde el alta. Es el mismo origen y son dos cosas
--     distintas.
--   * `deadline_confidence` tampoco. La penalización de 0,6 es una consecuencia
--     del hecho, no el hecho, y reconstruirlo hacia atrás desde un 0,45 es
--     adivinar: hay confianzas bajas por otros motivos.
--   * `deadline_evidence` lo dice, pero en prosa. Decidir la vigencia de una
--     convocatoria por un LIKE sobre un texto libre que redacta otra capa es
--     exactamente el tipo de acoplamiento que se rompe callado.
--
-- El backfill sí usa la evidencia, y solo puede: es la única huella que quedó de
-- lo ya resuelto. `deadline.rules.extract_deadline_from_text` antepone
-- «estimado, » a la evidencia cuando y solo cuando la base era estimada, y
-- `resolver.registry_text_deadline` la envuelve dejando el marcador en medio
-- («plazo del registro BDNS: «…» — estimado, …»). Los dos casos se cubren aquí.
-- Contrastado sobre la base de producción del 17/08/2026: el marcador y la
-- etiqueta del ancla («contado desde el alta en el registro BDNS») marcan
-- EXACTAMENTE las mismas 23 filas, sin una sola discrepancia en ningún sentido.
-- A partir de esta migración el dato se escribe, y la evidencia vuelve a ser
-- solo lo que debe ser: algo que leer, no algo de lo que deducir.

ALTER TABLE opportunities
    ADD COLUMN deadline_base_estimada INTEGER NOT NULL DEFAULT 0;

UPDATE opportunities
   SET deadline_base_estimada = 1
 WHERE deadline IS NOT NULL
   AND deadline <> ''
   AND (deadline_evidence LIKE 'estimado,%' OR deadline_evidence LIKE '%— estimado,%');

-- Sin índice propio, por lo mismo que 0011: la consulta de abiertas ya está
-- acotada por `idx_opportunities_deadline` y por `triaging_status` antes de
-- llegar a esta columna, que además reparte casi todo a un solo valor.

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0012_deadline_base_estimada', datetime('now'));
