-- Re-descubrimiento de watchers: la URL del YAML es una semilla, no una
-- garantía. Las convocatorias cambian de URL entre ediciones, así que el
-- estado guarda la URL que funciona de verdad y cuántas veces seguidas falló.

ALTER TABLE watcher_state ADD COLUMN resolved_url TEXT;
ALTER TABLE watcher_state ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE watcher_state ADD COLUMN last_rediscovery_at TEXT;

INSERT OR IGNORE INTO schema_migrations(version, applied_at)
VALUES ('0007_watcher_rediscovery', datetime('now'));
