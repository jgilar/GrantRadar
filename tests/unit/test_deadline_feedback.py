"""Persistencia del plazo con procedencia y telemetría del botón del panel."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import ResolvedDeadline
from grant_radar.storage.db import connect, init_db
from grant_radar.storage.repos import DeadlineFeedbackRepo, OpportunityRepo


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    await init_db(path)
    return path


def _opp(**kwargs: object) -> Opportunity:
    base: dict[str, object] = {
        "fingerprint": "fp1",
        "source": "bdns",
        "url": "https://example.org/conv/1",
        "title": "Ayudas a entidades sociales",
        "detected_at": datetime(2026, 8, 10, tzinfo=UTC),
    }
    base.update(kwargs)
    return Opportunity(**base)  # type: ignore[arg-type]


class TestUpdateDeadline:
    async def test_escribe_y_persiste_la_procedencia(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        opp_id, _ = await repo.upsert(_opp())

        wrote = await repo.update_deadline(
            opp_id,
            resolved=ResolvedDeadline(
                date(2026, 9, 30), "derivado", 0.6, "quince días hábiles", "http://x"
            ),
        )
        assert wrote

        stored = await repo.get_by_fingerprint("fp1")
        assert stored is not None
        assert stored.deadline == date(2026, 9, 30)
        assert stored.deadline_origin == "derivado"
        assert stored.deadline_confidence == 0.6
        assert stored.deadline_evidence == "quince días hábiles"
        assert stored.deadline_source_url == "http://x"

    async def test_no_degrada_un_registro(self, db_path: Path) -> None:
        """La guarda va en SQL: el orquestador y el panel escriben a la vez."""
        repo = OpportunityRepo(db_path)
        opp_id, _ = await repo.upsert(
            _opp(
                deadline=date(2026, 9, 1),
                deadline_origin="registro",
                deadline_confidence=1.0,
            )
        )
        wrote = await repo.update_deadline(
            opp_id, resolved=ResolvedDeadline(date(2026, 8, 20), "derivado", 0.7)
        )
        assert not wrote

        stored = await repo.get_by_fingerprint("fp1")
        assert stored is not None
        assert stored.deadline == date(2026, 9, 1)
        assert stored.deadline_origin == "registro"

    async def test_humano_si_pisa_un_registro(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        opp_id, _ = await repo.upsert(
            _opp(
                deadline=date(2026, 9, 1),
                deadline_origin="registro",
                deadline_confidence=1.0,
            )
        )
        assert await repo.update_deadline(
            opp_id, resolved=ResolvedDeadline(date(2026, 9, 10), "humano", 1.0)
        )
        stored = await repo.get_by_fingerprint("fp1")
        assert stored is not None
        assert stored.deadline_origin == "humano"

    async def test_sin_fecha_no_escribe(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        opp_id, _ = await repo.upsert(_opp())
        assert not await repo.update_deadline(
            opp_id, resolved=ResolvedDeadline(None, "desconocido", 0.0)
        )

    async def test_el_insert_ya_guarda_la_procedencia(self, db_path: Path) -> None:
        """Las de BDNS nacen con `registro`: no hace falta un update después."""
        repo = OpportunityRepo(db_path)
        await repo.upsert(
            _opp(
                deadline=date(2026, 9, 1),
                deadline_origin="registro",
                deadline_confidence=1.0,
            )
        )
        stored = await repo.get_by_fingerprint("fp1")
        assert stored is not None
        assert stored.deadline_origin == "registro"


class TestMigracion0009:
    async def test_marca_como_registral_lo_preexistente(self, tmp_path: Path) -> None:
        """Ningún crawler distinto de BDNS ha escrito nunca `deadline`, así que
        el backfill puede afirmarlo sin mirar el origen."""
        path = tmp_path / "vieja.db"
        await init_db(path)
        async with connect(path) as conn:
            await conn.execute(
                "INSERT INTO opportunities (fingerprint, source, url, title, "
                "deadline, raw_text, detected_at, matches_ong_profile, "
                "is_recurrent, triaging_status, deadline_origin) "
                "VALUES ('vieja', 'bdns', 'u', 't', '2026-09-01', '', "
                "'2026-08-01T00:00:00+00:00', 0, 0, 'pending', 'desconocido')"
            )
            await conn.commit()
            # Re-aplicar el UPDATE de la migración sobre la fila insertada.
            await conn.execute(
                "UPDATE opportunities SET deadline_origin = 'registro', "
                "deadline_confidence = 1.0 WHERE deadline IS NOT NULL "
                "AND deadline_origin = 'desconocido'"
            )
            await conn.commit()

        stored = await OpportunityRepo(path).get_by_fingerprint("vieja")
        assert stored is not None
        assert stored.deadline_origin == "registro"


class TestDeadlineFeedbackRepo:
    async def test_guarda_el_origen_juzgado_no_el_resultante(
        self, db_path: Path
    ) -> None:
        """El corazón de la telemetría.

        Si se guardara el resultado, un «sí, correcto» quedaría contabilizado
        como acierto del origen `humano` que él mismo acaba de crear, y la
        precisión de cada fuente saldría siempre del 100%.
        """
        repo = OpportunityRepo(db_path)
        feedback = DeadlineFeedbackRepo(db_path)
        opp_id, _ = await repo.upsert(
            _opp(
                deadline=date(2026, 9, 30),
                deadline_origin="derivado",
                deadline_confidence=0.6,
            )
        )

        await feedback.record(
            opp_id,
            veredicto="correcto",
            deadline_juzgado=date(2026, 9, 30),
            origen_juzgado="derivado",
            confianza_juzgada=0.6,
        )
        await repo.update_deadline(
            opp_id,
            resolved=ResolvedDeadline(date(2026, 9, 30), "humano", 1.0),
        )

        rows = await feedback.list_for_opportunity(opp_id)
        assert rows[0]["origen_juzgado"] == "derivado"
        assert rows[0]["deadline_juzgado"] == "2026-09-30"

    async def test_precision_por_origen(self, db_path: Path) -> None:
        repo = OpportunityRepo(db_path)
        feedback = DeadlineFeedbackRepo(db_path)
        opp_id, _ = await repo.upsert(_opp())

        for veredicto, origen in [
            ("correcto", "registro"),
            ("correcto", "registro"),
            ("correcto", "derivado"),
            ("incorrecto", "derivado"),
            ("corregido", "derivado"),
        ]:
            await feedback.record(
                opp_id,
                veredicto=veredicto,
                deadline_juzgado=date(2026, 9, 1),
                origen_juzgado=origen,  # type: ignore[arg-type]
                confianza_juzgada=0.9,
            )

        stats = {row["origen"]: row for row in await feedback.precision_by_origin()}
        assert stats["registro"]["juicios"] == 2
        assert stats["registro"]["acierto"] == 1.0
        assert stats["derivado"]["juicios"] == 3
        assert stats["derivado"]["acierto"] == pytest.approx(1 / 3)

    async def test_sobrevive_al_borrado_de_la_opportunity(
        self, db_path: Path
    ) -> None:
        """La tabla existe para sobrevivir: cascadear el borrado destruiría el
        archivo que se quiere conservar (mismo criterio que triage_decisions)."""
        repo = OpportunityRepo(db_path)
        feedback = DeadlineFeedbackRepo(db_path)
        opp_id, _ = await repo.upsert(_opp())
        await feedback.record(
            opp_id,
            veredicto="correcto",
            deadline_juzgado=date(2026, 9, 1),
            origen_juzgado="texto",
            confianza_juzgada=0.9,
        )

        async with connect(db_path) as conn:
            await conn.execute("DELETE FROM opportunities WHERE id = ?", (opp_id,))
            await conn.commit()

        stats = await feedback.precision_by_origin()
        assert sum(row["juicios"] for row in stats) == 1
