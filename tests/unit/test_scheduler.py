"""Tests del scheduler."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from grant_radar.config.settings import Settings
from grant_radar.orchestrator import PENDING_RETRY_AT
from grant_radar.scheduler.jobs import backup_db_now, build_scheduler, prune_old_backups
from grant_radar.storage.db import init_db


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "test.db"
    await init_db(p)
    return p


def test_backup_db_now_creates_dated_copy(db_path: Path, tmp_path: Path) -> None:
    backup_root = tmp_path / "backup"
    out = backup_db_now(db_path, backup_root)
    assert out is not None
    assert out.exists()
    # Estructura: backup/YYYYMMDD/test.db
    assert out.name == db_path.name
    assert out.parent.parent == backup_root


def test_backup_db_now_missing_returns_none(tmp_path: Path) -> None:
    out = backup_db_now(tmp_path / "nope.db", tmp_path / "backup")
    assert out is None


def test_build_scheduler_registers_jobs(tmp_path: Path) -> None:
    s = Settings(
        smtp_user="", notify_to="",
        db_path=tmp_path / "test.db",
        corpus_dir=tmp_path / "corpus",
        starter_dir=tmp_path / "starters",
        log_file=tmp_path / "test.log",
    )
    scheduler = build_scheduler(s)
    job_ids = {j.id for j in scheduler.get_jobs()}
    assert "discovery_daily" in job_ids
    assert "tracker_check" in job_ids
    assert "backup_daily" in job_ids


def _make_backup_dir(backup_root: Path, days_ago: int) -> Path:
    day = (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y%m%d")
    d = backup_root / day
    d.mkdir(parents=True, exist_ok=True)
    (d / "store.db").write_bytes(b"fake")
    return d


def test_prune_old_backups_removes_old(tmp_path: Path) -> None:
    backup_root = tmp_path / "backup"
    old = _make_backup_dir(backup_root, days_ago=31)
    recent = _make_backup_dir(backup_root, days_ago=5)
    pruned = prune_old_backups(backup_root, keep_days=30)
    assert pruned == 1
    assert not old.exists()
    assert recent.exists()


def test_prune_old_backups_keeps_all_recent(tmp_path: Path) -> None:
    backup_root = tmp_path / "backup"
    for days_ago in (1, 10, 29):
        _make_backup_dir(backup_root, days_ago=days_ago)
    pruned = prune_old_backups(backup_root, keep_days=30)
    assert pruned == 0


def test_prune_old_backups_nonexistent_root(tmp_path: Path) -> None:
    pruned = prune_old_backups(tmp_path / "no_existe", keep_days=30)
    assert pruned == 0


def test_prune_old_backups_ignores_non_date_dirs(tmp_path: Path) -> None:
    backup_root = tmp_path / "backup"
    backup_root.mkdir()
    (backup_root / "misc").mkdir()
    (backup_root / "20991301").mkdir()  # fecha inválida
    pruned = prune_old_backups(backup_root, keep_days=30)
    assert pruned == 0


def test_los_triggers_llevan_la_zona_horaria_de_madrid(tmp_path: Path) -> None:
    """El `timezone` del scheduler NO lo heredan los triggers que se le pasan ya
    construidos: cogían el huso del proceso, que en el contenedor es UTC. El
    síntoma era «next run at 02:30 UTC», o sea las 04:30 en España.
    """
    s = Settings(
        smtp_user="", notify_to="",
        db_path=tmp_path / "test.db",
        corpus_dir=tmp_path / "corpus",
        starter_dir=tmp_path / "starters",
        log_file=tmp_path / "test.log",
    )
    scheduler = build_scheduler(s)
    for job in scheduler.get_jobs():
        assert str(job.trigger.timezone) == "Europe/Madrid", job.id


def test_el_discovery_corre_a_las_dos_y_media_hora_local(tmp_path: Path) -> None:
    s = Settings(
        smtp_user="", notify_to="",
        db_path=tmp_path / "test.db",
        corpus_dir=tmp_path / "corpus",
        starter_dir=tmp_path / "starters",
        log_file=tmp_path / "test.log",
    )
    job = next(j for j in build_scheduler(s).get_jobs() if j.id == "discovery_daily")
    campos = {f.name: str(f) for f in job.trigger.fields}
    assert campos["hour"] == "2"
    assert campos["minute"] == "30"


def test_el_reintento_corre_a_las_siete_hora_local(tmp_path: Path) -> None:
    """La misma hora que promete el correo de la noche, porque sale de ahí."""
    s = Settings(smtp_user="", notify_to="", db_path=tmp_path / "test.db")
    job = next(j for j in build_scheduler(s).get_jobs() if j.id == "pending_retry")
    campos = {f.name: str(f) for f in job.trigger.fields}
    assert (campos["hour"], campos["minute"]) == ("7", "0")
    assert f"{PENDING_RETRY_AT:%H:%M}" == "07:00"
