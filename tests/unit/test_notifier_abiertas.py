"""Sección recurrente de abiertas y sin decidir: reparto, escalado y render.

Cubre el hallazgo 10 de la auditoría del 12-13/08/2026 por el lado del correo.
El test que de verdad importa es `TestEscalado`: sin escalado la sección vuelve
a ser una lista de renglones iguales, que es exactamente lo que hacía ilegible
el aviso del 2026-08-10 y lo que esta sección no puede repetir a mayor escala.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from grant_radar.deadline.model import (
    MARGEN_SUELO_DIAS,
    days_left,
    urgency_of,
)
from grant_radar.notifier.ordering import (
    ABIERTAS_SIN_FECHA_TITLE,
    group_open,
    subject_for_open_only,
    urgency_label,
)
from grant_radar.notifier.templates import (
    render_new_opportunities_html,
    render_new_opportunities_text,
)

TODAY = date(2026, 8, 16)


def _item(
    title: str,
    deadline: str | None,
    *,
    encaje: float = 0.5,
    organism: str = "Organismo de prueba",
    es_suelo: bool = False,
) -> dict[str, Any]:
    """Réplica de lo que produce `smtp._opportunity_to_dict`."""
    parsed = date.fromisoformat(deadline) if deadline else None
    return {
        "title": title,
        "deadline": deadline,
        "deadline_origin": "registro" if deadline else "desconocido",
        "deadline_label": "Fecha del registro BDNS" if deadline else "No consta plazo",
        "deadline_es_suelo": es_suelo,
        "encaje_valor": encaje,
        "encaje": f"{encaje:.0%}",
        "organism": organism,
        "source": "bdns",
        "url": f"https://example.test/{title}",
        "dashboard_url": None,
        "urgency": urgency_of(parsed, today=TODAY),
        "urgency_label": urgency_label(parsed, today=TODAY, es_suelo=es_suelo),
        "days_left": days_left(parsed, today=TODAY),
    }


class TestReparto:
    def test_cada_tramo_a_su_bloque(self) -> None:
        groups = group_open(
            [
                _item("cierra en 3", "2026-08-19"),
                _item("cierra en 15", "2026-08-31"),
                _item("cierra en 60", "2026-10-15"),
                _item("sin fecha", None),
            ],
            today=TODAY,
        )
        assert [o["title"] for o in groups.inminentes] == ["cierra en 3"]
        assert [o["title"] for o in groups.proximas] == ["cierra en 15"]
        assert [o["title"] for o in groups.holgadas] == ["cierra en 60"]
        assert [o["title"] for o in groups.sin_fecha] == ["sin fecha"]
        assert groups.total == 4
        assert groups.con_fecha == 3

    def test_lo_vencido_no_es_una_abierta(self) -> None:
        """La sección responde a «qué sigue abierto»: una vencida no lo está.

        Quien filtra de verdad es `list_open_undecided`; esto solo comprueba
        que un descuido aguas arriba no cuela una vencida como si estuviera
        viva.
        """
        groups = group_open(
            [_item("cerró ayer", "2026-08-15"), _item("viva", "2026-08-20")],
            today=TODAY,
        )
        assert groups.total == 1
        assert [o["title"] for o in groups.inminentes] == ["viva"]

    def test_dentro_del_tramo_manda_la_fecha(self) -> None:
        """Dentro de un tramo ordena el plazo; el encaje solo desempata."""
        groups = group_open(
            [
                _item("tarde pero encaja", "2026-08-22", encaje=0.9),
                _item("pronto y encaja poco", "2026-08-18", encaje=0.1),
            ],
            today=TODAY,
        )
        assert [o["title"] for o in groups.inminentes] == [
            "pronto y encaja poco",
            "tarde pero encaja",
        ]

    def test_el_encaje_desempata_a_igualdad_de_fecha(self) -> None:
        groups = group_open(
            [
                _item("misma fecha, encaja poco", "2026-08-18", encaje=0.2),
                _item("misma fecha, encaja mucho", "2026-08-18", encaje=0.9),
            ],
            today=TODAY,
        )
        assert [o["title"] for o in groups.inminentes] == [
            "misma fecha, encaja mucho",
            "misma fecha, encaja poco",
        ]

    def test_sin_fecha_se_ordena_por_encaje(self) -> None:
        """Sin plazo no hay urgencia con la que priorizar: queda el encaje."""
        groups = group_open(
            [
                _item("floja", None, encaje=0.3),
                _item("buena", None, encaje=0.9),
                _item("media", None, encaje=0.6),
            ],
            today=TODAY,
        )
        assert [o["title"] for o in groups.sin_fecha] == ["buena", "media", "floja"]


class TestEscalado:
    """Lo que vence pasado mañana no puede ocupar el mismo renglón que lo que
    vence en dos meses."""

    def _html(self) -> str:
        abiertas = [
            _item("APRIETA cierra en 2", "2026-08-18"),
            _item("HOLGADA cierra en 90", "2026-11-14"),
        ]
        return render_new_opportunities_html([], open_items=abiertas, today=TODAY)

    def test_lo_inminente_va_en_tarjeta_y_lo_holgado_en_renglon(self) -> None:
        html = self._html()
        # La tarjeta lleva el borde de color; el renglón es un <li>.
        assert "APRIETA cierra en 2" in html
        assert "HOLGADA cierra en 90" in html
        tarjeta_inicio = html.index("APRIETA cierra en 2")
        renglon_inicio = html.index("HOLGADA cierra en 90")
        # Lo que aprieta va antes, y en un <h3> propio que lo nombra.
        assert tarjeta_inicio < renglon_inicio
        assert "Cierran esta semana (1)" in html
        assert "Con plazo holgado (1)" in html

    def test_treinta_abiertas_no_son_treinta_tarjetas(self) -> None:
        """El caso de legibilidad: con muchas abiertas holgadas, la sección no
        puede pintar treinta tarjetas iguales."""
        abiertas = [_item(f"holgada {i}", "2026-11-14") for i in range(30)]
        html = render_new_opportunities_html([], open_items=abiertas, today=TODAY)
        # Ninguna llega a tarjeta: todas caen al bloque de renglones.
        assert "Con plazo holgado (30)" in html
        assert "Cierran esta semana" not in html
        assert html.count("<li") == 30


class TestBloqueSinFecha:
    def test_se_dice_con_esas_palabras(self) -> None:
        """No es un eufemismo: lo que no sabemos fechar se dice que no lo
        sabemos, porque es lo que más ojo humano necesita."""
        assert ABIERTAS_SIN_FECHA_TITLE == "No sabemos cuándo cierra"
        abiertas = [_item("sin fecha", None)]
        html = render_new_opportunities_html([], open_items=abiertas, today=TODAY)
        text = render_new_opportunities_text([], open_items=abiertas, today=TODAY)
        assert "No sabemos cuándo cierra (1)" in html
        assert "NO SABEMOS CUÁNDO CIERRA (1)" in text

    def test_no_se_esconden_aunque_sean_muchas(self) -> None:
        abiertas = [_item(f"sin fecha {i}", None) for i in range(40)]
        text = render_new_opportunities_text([], open_items=abiertas, today=TODAY)
        assert "NO SABEMOS CUÁNDO CIERRA (40)" in text
        for i in range(40):
            assert f"sin fecha {i}" in text


class TestAsunto:
    def test_sin_novedades_el_asunto_lo_dice(self) -> None:
        groups = group_open([_item("holgada", "2026-11-14")], today=TODAY)
        assert subject_for_open_only(groups) == (
            "[GrantRadar] Sin novedades — 1 abierta(s) sin decidir"
        )

    def test_si_algo_cierra_ya_manda_el_plazo(self) -> None:
        groups = group_open([_item("aprieta", "2026-08-18")], today=TODAY)
        assert subject_for_open_only(groups) == (
            "[GrantRadar] ⏰ 1 abierta(s) cierra(n) en 2 días — sin novedades hoy"
        )

    def test_cuenta_solo_las_del_primer_dia(self) -> None:
        """El correo del 29/12/2026: decía «6 abiertas cierran en 1 día» y eran dos."""
        fechas = ["2026-08-17", "2026-08-17", "2026-08-18", "2026-08-19", "2026-08-22", "2026-08-23"]
        groups = group_open([_item(f"{i}", f) for i, f in enumerate(fechas)], today=TODAY)
        assert subject_for_open_only(groups) == (
            "[GrantRadar] ⏰ 2 abierta(s) cierra(n) en 1 día y 4 más esta semana — "
            "sin novedades hoy"
        )

    def test_lo_que_cierra_hoy_se_lee_bien(self) -> None:
        groups = group_open([_item("hoy", "2026-08-16")], today=TODAY)
        assert "1 abierta(s) cierra(n) hoy — " in subject_for_open_only(groups)


class TestNoRompeElCorreoDeNovedades:
    def test_sin_abiertas_el_correo_sale_igual_que_antes(self) -> None:
        """La sección es aditiva: sin `open_items` el render no cambia."""
        novedad = [_item("una nueva", "2026-08-20")]
        html = render_new_opportunities_html(novedad, today=TODAY)
        assert "Abiertas y sin decidir" not in html
        assert "Con fecha de cierre (1)" in html

    def test_las_dos_secciones_conviven(self) -> None:
        novedad = [_item("una nueva", "2026-08-20")]
        abiertas = [_item("una vieja abierta", "2026-09-30")]
        html = render_new_opportunities_html(novedad, open_items=abiertas, today=TODAY)
        assert "Abiertas y sin decidir (1)" in html
        assert "Con fecha de cierre (1)" in html
        # Lo abierto va arriba: si fuera detrás de las novedades volvería a
        # quedar enterrado, que es el fallo que esto arregla.
        assert html.index("una vieja abierta") < html.index("una nueva")


class TestBloqueSuelo:
    """Un suelo rebasado tiene bloque propio, y no es el de vencidas.

    El `continue` de `group_open` era el último sitio donde se perdían: aunque
    la consulta las trajera, aquí se caían igual porque `urgency_of` mira la
    fecha y la fecha ya pasó. Ver `tests/integration/test_open_section_suelo.py`
    para el lado de la base.
    """

    def test_un_suelo_rebasado_no_se_cae_de_la_seccion(self) -> None:
        groups = group_open(
            [
                _item("suelo del 15", "2026-08-15", es_suelo=True),
                _item("firme del 15", "2026-08-15"),
            ],
            today=TODAY,
        )
        assert [o["title"] for o in groups.suelo_rebasado] == ["suelo del 15"]
        # La firme sí se cae: esa cerró de verdad.
        assert groups.total == 1

    def test_pasado_el_margen_el_suelo_tambien_se_cae(self) -> None:
        viejo = (TODAY - timedelta(days=MARGEN_SUELO_DIAS + 1)).isoformat()
        groups = group_open([_item("de hace un mes", viejo, es_suelo=True)], today=TODAY)
        assert groups.total == 0

    def test_el_suelo_futuro_se_queda_en_su_tramo(self) -> None:
        """No cambia de bloque, cambia lo que dice. Un suelo del 18 sigue
        apretando como el 18: solo que puede apretar más tarde, nunca antes."""
        groups = group_open(
            [_item("suelo del 18", "2026-08-18", es_suelo=True)], today=TODAY
        )
        assert [o["title"] for o in groups.inminentes] == ["suelo del 18"]

    def test_lo_firme_va_por_delante_a_igualdad_de_fecha(self) -> None:
        """Lo que cierra seguro merece el sitio de arriba: se pierde si no se
        mira hoy, y del suelo no se sabe."""
        groups = group_open(
            [
                _item("suelo del 18", "2026-08-18", es_suelo=True),
                _item("firme del 18", "2026-08-18"),
            ],
            today=TODAY,
        )
        assert [o["title"] for o in groups.inminentes] == [
            "firme del 18",
            "suelo del 18",
        ]

    def test_el_html_lo_dice_con_esas_palabras(self) -> None:
        html = render_new_opportunities_html(
            [],
            open_items=[_item("suelo rebasado", "2026-08-15", es_suelo=True)],
            today=TODAY,
        )
        assert "Puede que sigan abiertas (1)" in html
        assert "Cierra a partir del 15/08/2026 — sin confirmar" in html
        assert "Plazo aparentemente vencido" not in html

    def test_el_texto_plano_tambien(self) -> None:
        texto = render_new_opportunities_text(
            [],
            open_items=[_item("suelo rebasado", "2026-08-15", es_suelo=True)],
            today=TODAY,
        )
        assert "PUEDE QUE SIGAN ABIERTAS (1)" in texto
        assert "Cierra a partir del 15/08/2026 — sin confirmar" in texto


class TestUnSueloNoEsUnaVencida:
    """El bloque de novedades tiene su propio reparto, y también se equivocaba."""

    def test_no_cae_al_bloque_de_vencidas(self) -> None:
        html = render_new_opportunities_html(
            [_item("suelo recién descubierto", "2026-08-15", es_suelo=True)],
            today=TODAY,
        )
        assert "Plazo aparentemente vencido" not in html
        assert "Con fecha de cierre (1)" in html
        assert "Cierra a partir del 15/08/2026 — sin confirmar" in html

    def test_una_vencida_de_verdad_sigue_yendo_a_vencidas(self) -> None:
        html = render_new_opportunities_html(
            [_item("cerró de verdad", "2026-08-15")], today=TODAY
        )
        assert "Plazo aparentemente vencido (1)" in html
