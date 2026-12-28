"""El vocabulario de motivos es un contrato: la BD guarda los slugs."""

from grant_radar.triage.reasons import (
    DISCARD_REASONS,
    REASON_LABELS,
    REASON_SLUGS,
    reason_by_slug,
)


def test_slugs_unicos() -> None:
    slugs = [r.slug for r in DISCARD_REASONS]
    assert len(slugs) == len(set(slugs))
    assert REASON_SLUGS == set(slugs)


def test_toda_entrada_tiene_etiqueta_y_pista() -> None:
    """La pista se imprime en `triage-stats`; una vacía sería una fila muda."""
    for reason in DISCARD_REASONS:
        assert reason.etiqueta.strip()
        assert reason.pista.strip()


def test_los_cinco_motivos_pactados_siguen_ahi() -> None:
    esperados = {
        "tematica_incorrecta",
        "importe_bajo",
        "plazo_inviable",
        "plazo_vencido",
        "requisitos_no_cumplidos",
        "ya_conocida",
    }
    assert esperados <= REASON_SLUGS


def test_hay_escotilla_otro() -> None:
    assert "otro" in REASON_SLUGS


def test_reason_by_slug_no_lanza_con_slug_retirado() -> None:
    """Se leen slugs que ya están en la BD: recortar el vocabulario no debe romper
    la lectura de lo guardado con el de antes."""
    assert reason_by_slug("un_motivo_que_ya_no_existe") is None
    assert reason_by_slug(None) is None


def test_labels_cubre_todos_los_slugs() -> None:
    assert set(REASON_LABELS) == REASON_SLUGS
