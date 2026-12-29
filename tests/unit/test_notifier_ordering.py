"""Agrupación, orden y asunto del correo.

El test que de verdad importa es `TestIncidente20260810`: reproduce el aviso que
motivó todo esto y comprueba que ahora la convocatoria que vencía al día
siguiente abre el correo en vez de ir en la posición 17.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from grant_radar.notifier.ordering import (
    group_opportunities,
    subject_for,
    urgency_label,
)

TODAY = date(2026, 8, 11)


def _item(
    title: str,
    deadline: str | None,
    *,
    encaje: float = 0.5,
    origin: str = "registro",
) -> dict[str, Any]:
    return {
        "title": title,
        "deadline": deadline,
        "deadline_origin": origin,
        "encaje_valor": encaje,
        "urgency": None,
        "days_left": None,
    }


def _with_urgency(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rellena lo que en producción calcula `smtp._opportunity_to_dict`."""
    from grant_radar.deadline.model import days_left, urgency_of

    for item in items:
        parsed = date.fromisoformat(item["deadline"]) if item["deadline"] else None
        item["urgency"] = urgency_of(parsed, today=TODAY)
        item["days_left"] = days_left(parsed, today=TODAY)
        item["urgency_label"] = urgency_label(parsed, today=TODAY)
    return items


class TestAgrupacion:
    def test_reparte_en_tres_bloques(self) -> None:
        items = _with_urgency([
            _item("viva", "2026-09-30"),
            _item("sin fecha", None),
            _item("vencida", "2026-07-01"),
        ])
        groups = group_opportunities(items, today=TODAY)
        assert [o["title"] for o in groups.con_plazo] == ["viva"]
        assert [o["title"] for o in groups.sin_plazo] == ["sin fecha"]
        assert [o["title"] for o in groups.vencidas] == ["vencida"]
        assert groups.total == 3

    def test_no_pierde_ninguna(self) -> None:
        items = _with_urgency(
            [_item(f"c{i}", None if i % 3 else "2026-09-01") for i in range(30)]
        )
        groups = group_opportunities(items, today=TODAY)
        assert groups.total == 30

    def test_con_plazo_ordenado_por_urgencia(self) -> None:
        items = _with_urgency([
            _item("lejana", "2026-12-01"),
            _item("manana", "2026-08-12"),
            _item("media", "2026-09-15"),
        ])
        groups = group_opportunities(items, today=TODAY)
        assert [o["title"] for o in groups.con_plazo] == ["manana", "media", "lejana"]

    def test_sin_plazo_ordenado_por_encaje(self) -> None:
        items = _with_urgency([
            _item("floja", None, encaje=0.3),
            _item("buena", None, encaje=0.9),
        ])
        groups = group_opportunities(items, today=TODAY)
        assert [o["title"] for o in groups.sin_plazo] == ["buena", "floja"]

    def test_hoy_cuenta_como_viva_no_como_vencida(self) -> None:
        groups = group_opportunities(
            _with_urgency([_item("hoy", TODAY.isoformat())]), today=TODAY
        )
        assert len(groups.con_plazo) == 1
        assert not groups.vencidas


class TestUrgencyLabel:
    def test_cierra_hoy(self) -> None:
        assert "CIERRA HOY" in urgency_label(TODAY, today=TODAY)

    def test_un_dia_en_singular(self) -> None:
        assert "Quedan 1 día " in urgency_label(date(2026, 8, 12), today=TODAY)

    def test_sin_fecha_lo_dice(self) -> None:
        assert "sin confirmar" in urgency_label(None, today=TODAY)

    def test_vencida_lo_dice(self) -> None:
        assert "vencido" in urgency_label(date(2026, 7, 1), today=TODAY)


class TestSubject:
    def test_urgente_manda(self) -> None:
        groups = group_opportunities(
            _with_urgency([_item("a", "2026-08-12"), _item("b", None)]), today=TODAY
        )
        subject = subject_for(groups)
        assert "⏰" in subject
        assert "1 día" in subject

    def test_cuenta_solo_las_del_primer_dia(self) -> None:
        fechas = ["2026-08-12", "2026-08-12", "2026-08-13", "2026-08-18", "2026-12-01"]
        groups = group_opportunities(
            _with_urgency([_item(f, f) for f in fechas]), today=TODAY
        )
        assert subject_for(groups) == (
            "[GrantRadar] ⏰ 2 cierra(n) en 1 día y 2 más esta semana — "
            "5 convocatoria(s) nueva(s)"
        )

    def test_una_aproximada_ya_pasada_no_pone_los_dias(self) -> None:
        """Se ordena la primera, y el asunto decía «cierra(n) en -3 días»."""
        items = _with_urgency([_item("pasada", "2026-08-08"), _item("firme", "2026-08-13")])
        items[0]["deadline_es_suelo"] = True
        subject = subject_for(group_opportunities(items, today=TODAY))
        assert "⏰ 1 cierra(n) en 2 días — 2 convocatoria(s)" in subject

    def test_mezcla_sin_urgencia(self) -> None:
        groups = group_opportunities(
            _with_urgency([_item("a", "2026-12-01"), _item("b", None)]), today=TODAY
        )
        subject = subject_for(groups)
        assert "1 con plazo" in subject
        assert "1 sin confirmar" in subject

    def test_todas_con_plazo_holgado(self) -> None:
        groups = group_opportunities(
            _with_urgency([_item("a", "2026-12-01")]), today=TODAY
        )
        assert subject_for(groups) == (
            "[GrantRadar] 1 nueva(s) convocatoria(s) detectada(s)"
        )


class TestIncidente20260810:
    """28 convocatorias, 24 sin fecha, una venciendo al día siguiente."""

    def _items(self) -> list[dict[str, Any]]:
        items = [_item(f"sin-plazo-{i}", None, encaje=0.4) for i in range(24)]
        items += [
            _item("lejana-a", "2026-11-30"),
            _item("lejana-b", "2026-12-15"),
            _item("media", "2026-09-20"),
            _item("VENCE MAÑANA", "2026-08-12"),
        ]
        return _with_urgency(items)

    def test_la_urgente_abre_el_correo(self) -> None:
        groups = group_opportunities(self._items(), today=TODAY)
        assert groups.con_plazo[0]["title"] == "VENCE MAÑANA"
        assert len(groups.inminentes) == 1

    def test_el_asunto_lo_avisa(self) -> None:
        subject = subject_for(group_opportunities(self._items(), today=TODAY))
        assert subject == (
            "[GrantRadar] ⏰ 1 cierra(n) en 1 día — 28 convocatoria(s) nueva(s)"
        )

    def test_las_24_sin_fecha_siguen_en_el_correo(self) -> None:
        groups = group_opportunities(self._items(), today=TODAY)
        assert len(groups.sin_plazo) == 24
        assert groups.total == 28
