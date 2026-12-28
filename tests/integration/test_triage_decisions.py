"""Registro append-only de decisiones de triaje.

El test que importa aquí es `test_el_snapshot_no_cambia_al_reevaluar`: es la razón
de existir de la tabla, y sin él nada impide que alguien la sustituya por un JOIN.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.gate.schema import GateVerdict
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import (
    GateVerdictRepo,
    OpportunityRepo,
    TriageDecisionRepo,
)
from grant_radar.triage.service import apply_triage


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    db = tmp_path / "test.db"
    await init_db(db)
    return Settings(
        smtp_user="",
        notify_to="",
        api_token="",
        db_path=db,
        corpus_dir=tmp_path / "corpus",
        starter_dir=tmp_path / "starters",
        log_file=tmp_path / "test.log",
    )


def _verdict(encaje: float, modelo: str = "gemini-test") -> GateVerdict:
    return GateVerdict(
        item_id="1",
        tipo_pagina="convocatoria_abierta",
        elegible_entidades_sin_animo_lucro=True,
        territorio_aplica=True,
        plazo_vigente=True,
        encaje_perfil=encaje,
        titulo_limpio="Convocatoria de prueba",
        deadline_iso="2026-12-31",
        resumen_1_linea="Prueba",
        origen="llm",
        modelo=modelo,
    )


async def _seed(settings: Settings, *, encaje: float | None = None) -> int:
    repo = OpportunityRepo(settings.db_path)
    opp_id, _ = await repo.upsert(
        Opportunity(
            fingerprint="opp-triage",
            source="boe",
            url="https://boe.es/test",
            title="Convocatoria de atención a la discapacidad",
            detected_at=datetime.now(UTC),
            matches_ong_profile=True,
        )
    )
    if encaje is not None:
        await GateVerdictRepo(settings.db_path).upsert(opp_id, _verdict(encaje))
    return opp_id


class TestSnapshot:
    async def test_el_snapshot_no_cambia_al_reevaluar(self, settings: Settings) -> None:
        """`reevaluate` sobreescribe gate_verdicts; el historial no se toca.

        Sin esto, cambiar el prompt del gate para mejorarlo borraría la medida de si
        mejoró: las decisiones de ayer quedarían emparejadas con el gate de hoy.
        """
        opp_id = await _seed(settings, encaje=0.42)
        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status="ignored",
            reason="importe_bajo",
        )

        # Un reevaluate posterior con otro veredicto.
        await GateVerdictRepo(settings.db_path).upsert(opp_id, _verdict(0.99, "otro-modelo"))

        decisions = await TriageDecisionRepo(settings.db_path).list_by_opportunity(opp_id)
        assert len(decisions) == 1
        assert decisions[0]["gate_encaje_perfil"] == 0.42
        assert decisions[0]["gate_modelo"] == "gemini-test"

    async def test_sin_veredicto_el_snapshot_queda_a_null(self, settings: Settings) -> None:
        """Si el gate se cayó, la decisión se registra igual."""
        opp_id = await _seed(settings)
        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status="ignored",
            reason="ya_conocida",
        )

        decision = (await TriageDecisionRepo(settings.db_path).list_by_opportunity(opp_id))[0]
        assert decision["gate_encaje_perfil"] is None
        assert decision["reason"] == "ya_conocida"

    async def test_guarda_evaluated_at_del_gate(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.5)
        await apply_triage(settings.db_path, opportunity_id=opp_id, status="preparing")

        decision = (await TriageDecisionRepo(settings.db_path).list_by_opportunity(opp_id))[0]
        assert decision["gate_evaluated_at"] is not None


class TestHistorial:
    async def test_una_fila_por_decision(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.7)
        await apply_triage(
            settings.db_path, opportunity_id=opp_id, status="ignored", reason="plazo_inviable"
        )
        await apply_triage(settings.db_path, opportunity_id=opp_id, status="pending")
        await apply_triage(settings.db_path, opportunity_id=opp_id, status="preparing")

        decisions = await TriageDecisionRepo(settings.db_path).list_by_opportunity(opp_id)
        assert [d["status"] for d in decisions] == ["ignored", "pending", "preparing"]
        assert decisions[0]["reason"] == "plazo_inviable"
        # Cambiar de opinión no reescribe lo que se decidió antes.
        assert decisions[1]["reason"] is None

    async def test_restaurar_limpia_el_motivo_vigente(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.7)
        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status="ignored",
            reason="importe_bajo",
            note="Solo 500 euros",
        )
        await apply_triage(settings.db_path, opportunity_id=opp_id, status="pending")

        opp = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert opp is not None
        assert opp.triaging_status == "pending"
        assert opp.triaging_reason is None
        assert opp.triaging_note is None


class TestNormalizacion:
    async def test_slug_desconocido_no_tumba_la_decision(self, settings: Settings) -> None:
        """Fail-open: el motivo es telemetría y no debe romper el gesto."""
        opp_id = await _seed(settings, encaje=0.7)
        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status="ignored",
            reason="inventado_por_un_cliente_roto",
        )

        opp = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert opp is not None
        assert opp.triaging_status == "ignored"
        assert opp.triaging_reason is None

    async def test_motivo_con_estado_que_no_es_ignored_se_descarta(
        self, settings: Settings
    ) -> None:
        opp_id = await _seed(settings, encaje=0.7)
        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status="preparing",
            reason="importe_bajo",
        )

        opp = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert opp is not None
        assert opp.triaging_status == "preparing"
        assert opp.triaging_reason is None

    async def test_comentario_se_recorta(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.7)
        await apply_triage(
            settings.db_path,
            opportunity_id=opp_id,
            status="ignored",
            reason="otro",
            note="  " + "x" * 600 + "  ",
        )

        opp = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert opp is not None
        assert opp.triaging_note is not None
        assert len(opp.triaging_note) == 500


class TestListForStats:
    async def test_devuelve_snapshot_y_vigente_por_separado(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.42)
        await apply_triage(
            settings.db_path, opportunity_id=opp_id, status="ignored", reason="importe_bajo"
        )
        await GateVerdictRepo(settings.db_path).upsert(opp_id, _verdict(0.99))

        rows = await TriageDecisionRepo(settings.db_path).list_for_stats()
        row = next(r for r in rows if r["opportunity_id"] == opp_id)
        assert row["snapshot_encaje"] == 0.42
        assert row["current_encaje"] == 0.99
        assert row["current_reason"] == "importe_bajo"

    async def test_toma_la_ultima_decision(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.5)
        await apply_triage(
            settings.db_path, opportunity_id=opp_id, status="ignored", reason="ya_conocida"
        )
        await apply_triage(settings.db_path, opportunity_id=opp_id, status="preparing")

        rows = await TriageDecisionRepo(settings.db_path).list_for_stats()
        row = next(r for r in rows if r["opportunity_id"] == opp_id)
        assert row["status"] == "preparing"
        assert row["snapshot_reason"] is None

    async def test_las_pendientes_fuera_de_perfil_no_engordan_el_denominador(
        self, settings: Settings
    ) -> None:
        """La usuaria no llegó a verlas; contarlas como «sin decidir» sería ruido."""
        repo = OpportunityRepo(settings.db_path)
        await repo.upsert(
            Opportunity(
                fingerprint="fuera-de-perfil",
                source="boe",
                url="https://boe.es/deporte",
                title="Subvenciones para deporte profesional",
                detected_at=datetime.now(UTC),
                matches_ong_profile=False,
            )
        )
        rows = await TriageDecisionRepo(settings.db_path).list_for_stats()
        assert rows == []

    async def test_since_deja_fuera_lo_decidido_antes(self, settings: Settings) -> None:
        opp_id = await _seed(settings, encaje=0.5)
        await apply_triage(
            settings.db_path, opportunity_id=opp_id, status="ignored", reason="ya_conocida"
        )

        futuro = datetime(2099, 1, 1, tzinfo=UTC)
        assert await TriageDecisionRepo(settings.db_path).list_for_stats(since=futuro) == []

        pasado = datetime(2000, 1, 1, tzinfo=UTC)
        rows = await TriageDecisionRepo(settings.db_path).list_for_stats(since=pasado)
        assert len(rows) == 1
