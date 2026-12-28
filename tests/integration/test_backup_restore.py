"""Tests de backup y restore de la DB."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.scheduler.jobs import backup_db_now
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo


async def _seed(db_path: Path, n: int = 3) -> list[str]:
    """Inserta N opportunities y devuelve sus fingerprints."""
    repo = OpportunityRepo(db_path)
    fps = []
    for i in range(n):
        fp = f"fp-restore-{i}"
        await repo.upsert(
            Opportunity(
                fingerprint=fp,
                source="boe",
                url=f"https://boe.es/{i}",
                title=f"Convocatoria {i}",
                organism="Org",
                raw_text="texto",
                detected_at=datetime.now(UTC),
                matches_ong_profile=True,
            )
        )
        fps.append(fp)
    return fps


async def _count_opps(db_path: Path) -> int:
    async with aiosqlite.connect(db_path) as conn:
        cursor = await conn.execute("SELECT COUNT(*) FROM opportunities")
        row = await cursor.fetchone()
        return row[0]


@pytest.mark.asyncio
async def test_backup_restore_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "store.db"
    await init_db(db)
    fps = await _seed(db, n=5)

    backup_root = tmp_path / "backup"
    backup_path = backup_db_now(db, backup_root)
    assert backup_path is not None and backup_path.exists()

    # Simula corrupción borrando la DB original
    db.unlink()
    assert not db.exists()

    # Restore: copia el backup encima
    shutil.copy2(backup_path, db)
    assert db.exists()

    # Los datos siguen ahí
    count = await _count_opps(db)
    assert count == len(fps)


@pytest.mark.asyncio
async def test_backup_is_readable_sqlite(tmp_path: Path) -> None:
    db = tmp_path / "store.db"
    await init_db(db)
    await _seed(db, n=2)

    backup_root = tmp_path / "backup"
    backup_path = backup_db_now(db, backup_root)
    assert backup_path is not None

    # El backup debe ser un SQLite válido directamente (sin descomprimir)
    count = await _count_opps(backup_path)
    assert count == 2
