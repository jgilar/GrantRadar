"""Agregación de triaje: la aritmética, sin BD."""

import pytest

from grant_radar.triage.stats import (
    MIN_MUESTRAS_AUC,
    TriageRecord,
    compute_stats,
    discrimination_auc,
    median,
    records_from_rows,
)


def _rec(
    opp_id: int,
    status: str,
    encaje: float | None = None,
    reason: str | None = None,
    *,
    es_snapshot: bool = True,
) -> TriageRecord:
    return TriageRecord(
        opportunity_id=opp_id,
        title=f"Convocatoria {opp_id}",
        status=status,
        reason=reason,
        encaje=encaje,
        es_snapshot=es_snapshot,
    )


class TestAuc:
    def test_separacion_perfecta(self) -> None:
        aceptadas = [0.8, 0.85, 0.9, 0.95, 1.0]
        descartadas = [0.0, 0.1, 0.2, 0.3, 0.4]
        assert discrimination_auc(aceptadas, descartadas) == 1.0

    def test_separacion_invertida(self) -> None:
        """El gate puntúa alto justo lo que ella tira: peor que no predecir nada."""
        aceptadas = [0.0, 0.1, 0.2, 0.3, 0.4]
        descartadas = [0.8, 0.85, 0.9, 0.95, 1.0]
        assert discrimination_auc(aceptadas, descartadas) == 0.0

    def test_todo_empatado_es_medio(self) -> None:
        assert discrimination_auc([0.5] * 6, [0.5] * 6) == 0.5

    def test_solapamiento_parcial(self) -> None:
        aceptadas = [0.4, 0.5, 0.6, 0.7, 0.8]
        descartadas = [0.3, 0.45, 0.55, 0.65, 0.9]
        auc = discrimination_auc(aceptadas, descartadas)
        assert auc is not None
        assert 0.5 < auc < 1.0

    def test_muestras_insuficientes_devuelve_none(self) -> None:
        """Un AUC sobre tres casos no es una medida; mejor no publicarlo."""
        pocas = [0.1] * (MIN_MUESTRAS_AUC - 1)
        muchas = [0.9] * MIN_MUESTRAS_AUC
        assert discrimination_auc(pocas, muchas) is None
        assert discrimination_auc(muchas, pocas) is None
        assert discrimination_auc([], []) is None


class TestMedian:
    def test_impar_y_par(self) -> None:
        assert median([0.1, 0.5, 0.9]) == 0.5
        assert median([0.2, 0.4]) == pytest.approx(0.3)

    def test_vacia(self) -> None:
        assert median([]) is None


class TestTramos:
    def test_reparto_por_tramo(self) -> None:
        records = [
            _rec(1, "preparing", 0.9),
            _rec(2, "presented", 0.85),
            _rec(3, "ignored", 0.1, "tematica_incorrecta"),
            _rec(4, "pending", 0.5),
        ]
        stats = compute_stats(records)

        por_tramo = {b.etiqueta: b for b in stats.buckets}
        assert por_tramo["80%-100%"].aceptadas == 2
        assert por_tramo["0%-20%"].descartadas == 1
        assert por_tramo["40%-60%"].sin_decidir == 1

    def test_encaje_1_cae_en_el_tramo_alto(self) -> None:
        stats = compute_stats([_rec(1, "preparing", 1.0)])
        por_tramo = {b.etiqueta: b for b in stats.buckets}
        assert por_tramo["80%-100%"].aceptadas == 1

    def test_tramo_sin_decisiones_no_reporta_tasa(self) -> None:
        """0% de aceptación y «nada que medir» son cosas distintas."""
        stats = compute_stats([_rec(1, "pending", 0.9)])
        por_tramo = {b.etiqueta: b for b in stats.buckets}
        assert por_tramo["80%-100%"].tasa_aceptacion is None
        assert por_tramo["0%-20%"].tasa_aceptacion is None

    def test_tasa_de_aceptacion(self) -> None:
        stats = compute_stats(
            [
                _rec(1, "preparing", 0.9),
                _rec(2, "presented", 0.95),
                _rec(3, "ignored", 0.85, "importe_bajo"),
            ]
        )
        por_tramo = {b.etiqueta: b for b in stats.buckets}
        assert por_tramo["80%-100%"].tasa_aceptacion == 2 / 3


class TestMotivos:
    def test_cruce_motivo_por_encaje_alto(self) -> None:
        records = [
            _rec(1, "ignored", 0.9, "importe_bajo"),
            _rec(2, "ignored", 0.8, "importe_bajo"),
            _rec(3, "ignored", 0.1, "importe_bajo"),
            _rec(4, "ignored", 0.05, "tematica_incorrecta"),
        ]
        stats = compute_stats(records, min_encaje=0.6)

        por_slug = {r.slug: r for r in stats.reasons}
        assert por_slug["importe_bajo"].total == 3
        assert por_slug["importe_bajo"].en_encaje_alto == 2
        assert por_slug["tematica_incorrecta"].en_encaje_alto == 0

    def test_el_motivo_accionable_va_primero(self) -> None:
        """Ordenar por descartes con encaje alto es lo que hace útil la tabla."""
        records = [
            _rec(1, "ignored", 0.05, "tematica_incorrecta"),
            _rec(2, "ignored", 0.05, "tematica_incorrecta"),
            _rec(3, "ignored", 0.05, "tematica_incorrecta"),
            _rec(4, "ignored", 0.9, "importe_bajo"),
        ]
        stats = compute_stats(records, min_encaje=0.6)
        assert stats.reasons[0].slug == "importe_bajo"

    def test_motivos_sin_uso_no_aparecen(self) -> None:
        stats = compute_stats([_rec(1, "ignored", 0.5, "ya_conocida")])
        assert [r.slug for r in stats.reasons] == ["ya_conocida"]

    def test_pista_viaja_con_el_motivo(self) -> None:
        stats = compute_stats([_rec(1, "ignored", 0.9, "importe_bajo")], min_encaje=0.6)
        assert "amount_eur" in stats.reasons[0].pista


class TestRecuentos:
    def test_sin_veredicto_y_sin_motivo(self) -> None:
        records = [
            _rec(1, "ignored", None, "importe_bajo"),  # descartada sin veredicto
            _rec(2, "ignored", 0.5, None),  # descartada sin motivo (fail-open)
            _rec(3, "preparing", 0.7),
        ]
        stats = compute_stats(records)

        assert stats.total == 3
        assert stats.descartadas == 2
        assert stats.aceptadas == 1
        assert stats.sin_veredicto == 1
        assert stats.sin_motivo == 1

    def test_sin_veredicto_no_entra_en_tramos(self) -> None:
        stats = compute_stats([_rec(1, "ignored", None, "importe_bajo")])
        assert sum(b.descartadas for b in stats.buckets) == 0
        assert stats.descartadas == 1

    def test_sin_snapshot_se_cuenta_aparte(self) -> None:
        records = [
            _rec(1, "ignored", 0.5, "importe_bajo", es_snapshot=False),
            _rec(2, "ignored", 0.5, "importe_bajo"),
        ]
        assert compute_stats(records).sin_snapshot == 1

    def test_las_pendientes_no_cuentan_como_sin_snapshot(self) -> None:
        """No hay decisión que congelar, así que avisar de ello sería alarma falsa."""
        records = [_rec(1, "pending", 0.5, es_snapshot=False)]
        assert compute_stats(records).sin_snapshot == 0

    def test_sin_registros(self) -> None:
        stats = compute_stats([])
        assert stats.total == 0
        assert stats.auc is None
        assert stats.reasons == []
        assert stats.descartes_encaje_alto == []


class TestTopDescartes:
    def test_ordenadas_por_encaje_y_recortadas(self) -> None:
        records = [_rec(i, "ignored", i / 10, "tematica_incorrecta") for i in range(1, 10)]
        stats = compute_stats(records, min_encaje=0.3, limit=3)

        assert len(stats.descartes_encaje_alto) == 3
        assert [r.encaje for r in stats.descartes_encaje_alto] == [0.9, 0.8, 0.7]

    def test_solo_las_de_encaje_alto(self) -> None:
        records = [
            _rec(1, "ignored", 0.9, "importe_bajo"),
            _rec(2, "ignored", 0.1, "importe_bajo"),
        ]
        stats = compute_stats(records, min_encaje=0.6)
        assert [r.opportunity_id for r in stats.descartes_encaje_alto] == [1]

    def test_las_aceptadas_no_entran(self) -> None:
        stats = compute_stats([_rec(1, "presented", 0.95)], min_encaje=0.6)
        assert stats.descartes_encaje_alto == []


class TestRecordsFromRows:
    def test_prefiere_el_encaje_congelado(self) -> None:
        """El snapshot es el que corresponde a la decisión; el vigente puede ser de
        un `reevaluate` posterior."""
        rows = [
            {
                "opportunity_id": 1,
                "title": "X",
                "status": "ignored",
                "current_reason": "importe_bajo",
                "current_decided_at": "2026-01-01T00:00:00+00:00",
                "snapshot_reason": "importe_bajo",
                "snapshot_decided_at": "2026-01-01T00:00:00+00:00",
                "snapshot_encaje": 0.42,
                "current_encaje": 0.99,
            }
        ]
        record = records_from_rows(rows)[0]
        assert record.encaje == 0.42
        assert record.es_snapshot is True

    def test_cae_al_vigente_si_no_hay_snapshot(self) -> None:
        rows = [
            {
                "opportunity_id": 2,
                "title": "Y",
                "status": "ignored",
                "current_reason": None,
                "current_decided_at": "2025-12-01T00:00:00+00:00",
                "snapshot_reason": None,
                "snapshot_decided_at": None,
                "snapshot_encaje": None,
                "current_encaje": 0.77,
            }
        ]
        record = records_from_rows(rows)[0]
        assert record.encaje == 0.77
        assert record.es_snapshot is False

    def test_sin_veredicto_ninguno(self) -> None:
        rows = [
            {
                "opportunity_id": 3,
                "title": "Z",
                "status": "pending",
                "current_reason": None,
                "current_decided_at": None,
                "snapshot_reason": None,
                "snapshot_decided_at": None,
                "snapshot_encaje": None,
                "current_encaje": None,
            }
        ]
        record = records_from_rows(rows)[0]
        assert record.encaje is None
        assert record.decided_at is None
