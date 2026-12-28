"""Tests del storage layer (SQLite + WAL + repos)."""

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import NotificationRepo, OpportunityRepo


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    await init_db(path)
    return path


def _make_opp(fp: str = "fp1", title: str = "Convocatoria X") -> Opportunity:
    return Opportunity(
        fingerprint=fp,
        source="boe",
        url="https://example.com/x",
        title=title,
        organism="Test Org",
        deadline=date(2026, 12, 31),
        amount_eur=10000,
        raw_text="texto crudo",
        detected_at=datetime.now(UTC),
        matches_ong_profile=True,
        profile_match_reason="match temas",
    )


class TestOpportunityRepo:
    async def test_upsert_inserts_new(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        opp_id, is_new = await repo.upsert(_make_opp())
        assert is_new is True
        assert opp_id > 0

    async def test_upsert_idempotent(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        opp_id1, is_new1 = await repo.upsert(_make_opp())
        opp_id2, is_new2 = await repo.upsert(_make_opp())
        assert is_new1 is True
        assert is_new2 is False
        assert opp_id1 == opp_id2

    async def test_get_by_fingerprint(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(_make_opp(fp="abc123"))
        retrieved = await repo.get_by_fingerprint("abc123")
        assert retrieved is not None
        assert retrieved.title == "Convocatoria X"
        assert retrieved.deadline == date(2026, 12, 31)
        assert retrieved.amount_eur == 10000

    async def test_get_by_fingerprint_missing_returns_none(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        assert await repo.get_by_fingerprint("nope") is None

    async def test_list_pending_only_matching(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        match = _make_opp(fp="match")
        no_match = _make_opp(fp="nomatch")
        no_match.matches_ong_profile = False
        await repo.upsert(match)
        await repo.upsert(no_match)
        pending = await repo.list_pending()
        fps = {p.fingerprint for p in pending}
        assert "match" in fps
        assert "nomatch" not in fps

    async def test_fingerprints_seen(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        await repo.upsert(_make_opp(fp="a"))
        await repo.upsert(_make_opp(fp="b"))
        assert await repo.fingerprints_seen() == {"a", "b"}


class TestNotificationRepo:
    async def test_record_and_count(self, db_path: Path) -> None:
        notif_repo = NotificationRepo(db_path)
        await notif_repo.record(
            opportunity_id=None,
            kind="test",
            channel="email",
            payload={"to": "x"},
            status="sent",
        )
        assert await notif_repo.count_today() == 1
        assert await notif_repo.count_today(kind="test") == 1
        assert await notif_repo.count_today(kind="other") == 0


async def test_every_migration_registers_itself(tmp_path) -> None:
    """Cada .sql debe acabar con su INSERT en schema_migrations.

    El runner de `init_db` no lo hace por su cuenta: sin esa línea la migración
    se re-ejecuta en cada arranque y solo sobrevive porque los CREATE llevan
    IF NOT EXISTS. La primera sentencia no idempotente rompería el arranque.
    """
    from importlib import resources

    from grant_radar.storage.db import MIGRATIONS_PACKAGE, connect, init_db

    db = tmp_path / "migraciones.db"
    await init_db(db)

    esperadas = {
        f.name.removesuffix(".sql")
        for f in resources.files(MIGRATIONS_PACKAGE).iterdir()
        if f.name.endswith(".sql")
    }
    async with connect(db) as conn:
        cursor = await conn.execute("SELECT version FROM schema_migrations")
        registradas = {row["version"] for row in await cursor.fetchall()}

    assert esperadas == registradas, f"sin registrar: {esperadas - registradas}"
