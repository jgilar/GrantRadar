"""La 943981 de la Diputación de Albacete salía «cierra el 31/12»: era el periodo
de los proyectos. El plazo eran 10 días hábiles desde el BOP."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.resolver import resolve_offline
from grant_radar.deadline.rules import (
    extract_deadline_from_text,
    find_explicit_deadlines,
    is_bare_amount,
)

HOY = date(2026, 11, 24)


@pytest.mark.parametrize("nexo", ["al", "y el", "hasta el"])
def test_un_ano_entero_no_es_un_plazo_aunque_el_inicio_no_diga_el_ano(nexo: str) -> None:
    texto = (
        "gastos corrientes establecidos por la entidad durante el periodo comprendido "
        f"entre el 1 de enero {nexo} 31 de diciembre de 2026."
    )
    assert find_explicit_deadlines(texto, today=HOY) == []


def test_un_rango_corto_a_caballo_de_dos_anos_si_es_un_plazo() -> None:
    texto = "Las solicitudes se presentarán desde el 15 de diciembre hasta el 20 de enero de 2027."
    assert {c.fecha for c in find_explicit_deadlines(texto, today=HOY)} == {date(2027, 1, 20)}


def test_el_plazo_para_recurrir_no_es_el_de_solicitud() -> None:
    texto = (
        "recurso contencioso-administrativo ante el Juzgado de lo Conten- cioso "
        "Administrativo del Tribunal Superior de Justicia de Castilla-La Mancha, en el "
        "plazo de dos meses siguientes a la publicación de esta convocatoria en el BOP."
    )
    assert not extract_deadline_from_text(texto, today=HOY, base_date=HOY).is_known


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("10 días hábiles", True), ("QUINCE DÍAS NATURALES.", True), ("1 mes", True),
        ("Sin plazo de solicitud", False), ("17/09/2026", False),
        ("15 días hábiles desde la publicación en el DOCM", False),
        ("Hasta agotar el crédito", False),
    ],
)
def test_duracion_a_secas(texto: str, esperado: bool) -> None:
    assert is_bare_amount(texto) is esperado


def _opp(fin: str, inicio: str) -> Opportunity:
    return Opportunity(
        title="Convocatoria", url="https://example.org/943981", source="bdns", fingerprint="f",
        detected_at=datetime(2026, 11, 24, tzinfo=UTC),
        registry={
            "fecha_recepcion": "2026-11-23", "text_fin": fin, "text_inicio": inicio,
        },
    )


@pytest.mark.parametrize(
    "inicio",
    [
        "Desde el día siguiente a la publicación en el BOP",
        "Al día siguiente de su publicación en el DOCM",
        "Al días siguiente de su publicación en el DOCM",
        "A partir del día siguiente al de la publicación en el DOCM",
        "El día siguiente a su publicación",
    ],
)
def test_el_plazo_repartido_entre_las_dos_casillas_se_lee_entero(inicio: str) -> None:
    r = resolve_offline(_opp("10 días hábiles", inicio), today=HOY)
    assert (r.fecha, r.origen, r.es_suelo) == (date(2026, 12, 7), "registro_texto", True)


@pytest.mark.parametrize(
    ("fin", "inicio"),
    [
        ("10 días hábiles", ""),
        ("Hasta agotar el crédito", "A los 10 días hábiles de la publicación en el BOP"),
    ],
)
def test_si_no_dice_desde_cuando_no_se_inventa(fin: str, inicio: str) -> None:
    assert not resolve_offline(_opp(fin, inicio), today=HOY).is_known
