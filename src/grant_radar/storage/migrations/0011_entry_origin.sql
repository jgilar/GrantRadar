-- Migración 0011: quién dio de alta la convocatoria.
--
-- La sección «abiertas y sin decidir» hace entrar lo que no tiene veredicto del
-- gate. Esa regla es correcta en intención —las altas a mano no pasan por el
-- gate, y exigir veredicto es el agujero exacto por el que se perdió ACCEDEMOS
-- (opp 170)— pero mete en el mismo saco dos ausencias que no significan lo
-- mismo:
--
--   a) una persona la metió a mano  → está aprobada, y el gate no va a opinar
--      nunca porque una alta a mano no entra en el flujo de descubrimiento;
--   b) la trajo un crawler y todavía no se ha evaluado → está PENDIENTE, y
--      pendiente no es aprobado.
--
-- Distinguirlas necesita una señal de «esto lo metió una persona». No la había:
-- `source = 'manual'` es una convención de la única alta a mano que existe (la
-- 170, insertada a mano el 13/08/2026), sin ninguna pieza de código que la
-- escriba ni que la garantice — `source` lo rellena cada crawler con el texto
-- que quiere. Y `deadline_origin = 'humano'` tampoco sirve: habla del PLAZO, no
-- del alta, así que una convocatoria metida a mano SIN fecha se quedaría fuera,
-- y una fecha corregida a mano en el panel sobre una convocatoria del crawler
-- la marcaría como si la hubiera dado de alta una persona.
--
-- Por eso la columna es nueva y explícita. Solo tiene dos valores y el que se
-- presume es el seguro: todo lo que no diga expresamente que lo metió una
-- persona es material del crawler.
ALTER TABLE opportunities ADD COLUMN entry_origin TEXT NOT NULL DEFAULT 'crawler';

-- Backfill desde la convención que había. Es exactamente una fila (la 170), y
-- se migra por `source` porque es la marca que dejó quien la insertó.
UPDATE opportunities SET entry_origin = 'humano' WHERE source = 'manual';

-- La consulta de la sección filtra por vigencia y por estado, y luego decide
-- fila a fila por esta columna. No lleva índice propio: el volumen de altas a
-- mano es de unidades, y `idx_opportunities_deadline` (0009) ya acota el
-- listado antes de llegar aquí.

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0011_entry_origin', datetime('now'));
