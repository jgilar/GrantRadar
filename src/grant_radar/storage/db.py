"""Conexión y migraciones SQLite con WAL.

Diseño: la app abre conexiones cortas (asynccontextmanager) por operación,
no un pool. Cabe en este uso (CLI + scheduler con baja concurrencia).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path

import aiosqlite

from grant_radar.observability.logging import get_logger

log = get_logger(__name__)

MIGRATIONS_PACKAGE = "grant_radar.storage.migrations"

# Cuánto espera un escritor a que el otro suelte la base antes de rendirse.
# WAL deja pasar las LECTURAS, así que el panel nunca se queda esperando por
# el crawler; entre dos ESCRITORES sigue habiendo lock, y el default de
# `sqlite3` son 5 segundos — suficiente para que un clic de la usuaria acabe en
# «database is locked» mientras el job de madrugada persiste un lote.
BUSY_TIMEOUT_MS = 15_000


@asynccontextmanager
async def connect(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Abre una conexión con WAL + foreign keys + row_factory dict."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("PRAGMA synchronous = NORMAL")
        await conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        await conn.execute("PRAGMA foreign_keys = ON")
        yield conn


async def init_db(db_path: Path) -> None:
    """Aplica todas las migraciones pendientes en orden lexicográfico."""
    db_path.parent.mkdir(parents=True, exist_ok=True)

    async with connect(db_path) as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        await conn.commit()

        cursor = await conn.execute("SELECT version FROM schema_migrations")
        applied = {row["version"] for row in await cursor.fetchall()}

        migrations_root = resources.files(MIGRATIONS_PACKAGE)
        sql_files = sorted(
            f for f in migrations_root.iterdir() if f.name.endswith(".sql")
        )

        for migration in sql_files:
            version = migration.name.removesuffix(".sql")
            if version in applied:
                continue
            sql = migration.read_text(encoding="utf-8")
            log.info("db.migration.apply", version=version)
            await conn.executescript(sql)
            await conn.commit()

        log.info("db.init.done", path=str(db_path), applied_count=len(sql_files))
