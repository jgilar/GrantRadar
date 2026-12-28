"""Panel, correo y proceso: lo que ve la única persona que usa esto.

Entra casi siempre desde el móvil, pinchando el enlace del aviso diario. Un
arreglo de plazos que ella no puede accionar con el pulgar vale menos que uno
que sí.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from grant_radar.api.routes.opportunities import safe_redirect_target
from grant_radar.notifier.ordering import group_opportunities, subject_for
from grant_radar.notifier.templates import (
    render_new_opportunities_html,
    render_new_opportunities_text,
)

TODAY = date(2026, 8, 11)
_TEMPLATES = Path(__file__).resolve().parents[2] / "src/grant_radar/api/templates"


def _item(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "title": "Ayudas a entidades sociales",
        "url": "https://example.org/convocatoria",
        "source": "bdns",
        "deadline": None,
        "encaje_valor": 0.7,
    }
    base.update(kwargs)
    return base


class TestC4RedireccionAbierta:
    """El panel está publicado en internet por Tailscale Funnel.

    `redirect_to.startswith("/")` dejaba pasar `//evil.example`, que es una URL
    protocolo-relativa perfectamente válida.
    """

    @pytest.mark.parametrize(
        "hostil",
        [
            "//evil.example",
            "//evil.example/phishing",
            "/\\evil.example",
            "https://evil.example",
            "http://evil.example",
            "javascript:alert(1)",
            "",
        ],
    )
    def test_lo_que_sale_del_panel_se_rechaza(self, hostil: str) -> None:
        assert safe_redirect_target(hostil, fallback="/opportunities/7") == (
            "/opportunities/7"
        )

    @pytest.mark.parametrize(
        "legitimo",
        ["/", "/?filter=pending", "/opportunities/12", "/opportunities/12?x=1"],
    )
    def test_las_rutas_del_propio_panel_se_respetan(self, legitimo: str) -> None:
        assert safe_redirect_target(legitimo, fallback="/opportunities/7") == legitimo


class TestC6ElAsuntoCuadra:
    """`total` incluye las vencidas, así que nombrar solo dos grupos no sumaba.

    Salía «19 nueva(s): 2 con plazo, 16 sin confirmar» — 2 + 16 ≠ 19.
    """

    def test_con_vencidas_se_nombran_los_tres_grupos(self) -> None:
        items = (
            [_item(deadline="2026-11-30")] * 2
            + [_item()] * 16
            + [_item(deadline="2026-07-01")]
        )
        groups = group_opportunities(items, today=TODAY)
        asunto = subject_for(groups)
        assert "2 con plazo" in asunto
        assert "16 sin confirmar" in asunto
        assert "1 vencida(s)" in asunto
        assert f"{groups.total} nueva(s)" in asunto
        assert groups.total == 19

    def test_sin_vencidas_el_asunto_de_siempre(self) -> None:
        items = [_item(deadline="2026-11-30")] * 2 + [_item()] * 3
        asunto = subject_for(group_opportunities(items, today=TODAY))
        assert asunto.endswith("5 nueva(s): 2 con plazo, 3 sin confirmar")

    def test_lo_urgente_sigue_mandando_en_el_asunto(self) -> None:
        """`urgency` lo rellena `smtp.opportunity_to_dict` antes de agrupar."""
        items = [_item(deadline="2026-08-12", urgency="urgente", days_left=1)]
        items += [_item()] * 3
        assert "⏰" in subject_for(group_opportunities(items, today=TODAY))


class TestC5LaCabeceraNoPrometeConfirmacion:
    """Al bloque «con plazo» caen también `derivado` y `llm`.

    Su propia tarjeta dice «Estimada a partir del plazo publicado — verifica en
    las bases», así que una cabecera que promete confirmación la desmiente tres
    líneas más abajo.
    """

    def _item_deducido(self) -> dict[str, Any]:
        return _item(
            deadline="2026-09-30",
            deadline_origin="derivado",
            deadline_is_deduced=True,
            deadline_evidence="quince días hábiles desde la publicación",
            deadline_label="Estimada a partir del plazo publicado",
        )

    def test_el_html_no_dice_confirmado(self) -> None:
        html = render_new_opportunities_html([self._item_deducido()], today=TODAY)
        assert "plazo confirmado" not in html.lower()
        assert "Con fecha de cierre" in html

    def test_el_texto_plano_tampoco(self) -> None:
        texto = render_new_opportunities_text([self._item_deducido()], today=TODAY)
        assert "CON PLAZO CONFIRMADO" not in texto
        assert "CON FECHA DE CIERRE" in texto

    def test_la_cita_y_su_enlace_siguen_saliendo(self) -> None:
        """Es lo que permite juzgar de dónde salió la fecha."""
        item = self._item_deducido()
        item["deadline_source_url"] = "https://docm.jccm.es/x.pdf"
        html = render_new_opportunities_html([item], today=TODAY)
        assert "quince días hábiles desde la publicación" in html
        assert 'href="https://docm.jccm.es/x.pdf"' in html


class TestC3ElMenuDeDescarteEnMovil:
    """El panel colgaba `absolute; right: 0` del último <td> de ocho columnas.

    En una pantalla estrecha ese <td> está fuera del viewport, así que el menú
    se abría donde no se ve. Descartar es EL gesto del panel.
    """

    def _base_css(self) -> str:
        return (_TEMPLATES / "base.html").read_text(encoding="utf-8")

    def test_hay_un_contenedor_con_scroll_para_la_tabla(self) -> None:
        assert ".table-wrap" in self._base_css()
        assert "overflow-x: auto" in self._base_css()
        listado = (_TEMPLATES / "opportunities_list.html").read_text(encoding="utf-8")
        assert '<div class="table-wrap">' in listado

    def test_en_pantalla_estrecha_el_menu_se_ancla_al_viewport(self) -> None:
        css = self._base_css()
        movil = css[css.index("@media (max-width: 640px)"):]
        assert "position: fixed" in movil

    def test_las_columnas_prescindibles_se_esconden(self) -> None:
        css = self._base_css()
        movil = css[css.index("@media (max-width: 640px)"):]
        assert ".col-secondary { display: none; }" in movil
        listado = (_TEMPLATES / "opportunities_list.html").read_text(encoding="utf-8")
        assert listado.count("col-secondary") >= 6

    def test_el_listado_usa_toda_la_pantalla_y_lo_largo_se_parte(self) -> None:
        """Con 980 px y los títulos en una línea había que deslizar para llegar
        al botón de descartar, con media pantalla vacía a los lados."""
        assert "body.wide { max-width: none; }" in self._base_css()
        listado = (_TEMPLATES / "opportunities_list.html").read_text(encoding="utf-8")
        assert "{% block body_class %}wide{% endblock %}" in listado
        assert "truncate col-secondary" not in listado
        assert 'class="truncate"' not in listado
        for celda in ("opp.title", "opp.organism"):
            fila = next(x for x in listado.splitlines() if "<td" in x and celda in x)
            assert "wrap" in fila and "nowrap" not in fila

    def test_el_boton_de_descartar_no_se_esconde(self) -> None:
        """Puede caerse el organismo o el encaje; el gesto, no."""
        listado = (_TEMPLATES / "opportunities_list.html").read_text(encoding="utf-8")
        menu = listado[listado.index('<details class="reason-menu">'):]
        assert "col-secondary" not in menu[: menu.index("</details>")]


class TestC7SubresourceIntegrity:
    def test_htmx_va_con_integrity_y_crossorigin(self) -> None:
        base = (_TEMPLATES / "base.html").read_text(encoding="utf-8")
        script = base[base.index("htmx.org") - 200 :]
        script = script[: script.index("</script>")]
        assert "integrity=" in script
        assert "sha384-" in script
        assert 'crossorigin="anonymous"' in script


class TestC2ElSchedulerNoSeSolapa:
    """`max_instances=1` es por job, no global."""

    def test_hay_una_hora_entre_jobs_consecutivos(self) -> None:
        from grant_radar.config.settings import Settings
        from grant_radar.scheduler.jobs import build_scheduler

        jobs = {
            j.id: j for j in build_scheduler(Settings(db_path=Path("x.db"), api_token="")).get_jobs()
        }
        horas = {}
        for job_id in ("discovery_daily", "tracker_check", "backup_daily"):
            campos = {f.name: str(f) for f in jobs[job_id].trigger.fields}
            horas[job_id] = (int(campos["hour"]), int(campos["minute"]))

        assert horas["discovery_daily"] == (2, 30)
        assert horas["tracker_check"][0] - horas["discovery_daily"][0] >= 1
        assert horas["backup_daily"][0] - horas["tracker_check"][0] >= 1

    def test_el_docstring_no_afirma_lo_que_no_garantiza(self) -> None:
        from grant_radar.scheduler import jobs

        assert jobs.__doc__ is not None
        assert "max_instances=1` es por job, no global" in jobs.__doc__


class TestD1LaAuditoriaNoFallaEnSilencio:
    """El estado y el historial van en dos transacciones distintas.

    El orden es el correcto —la decisión de ella no se puede perder por un fallo
    de telemetría—, pero si la segunda revienta hay que gritarlo.
    """

    async def test_un_fallo_registrando_no_le_rompe_la_pagina(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from grant_radar.crawler.base import Opportunity
        from grant_radar.storage.db import init_db
        from grant_radar.storage.repos import OpportunityRepo, TriageDecisionRepo
        from grant_radar.triage import service

        db = tmp_path / "db.sqlite"
        await init_db(db)
        repo = OpportunityRepo(db)
        from datetime import UTC, datetime

        opp = Opportunity(
            fingerprint="fp1",
            source="bdns",
            url="https://example.org/x",
            title="Ayudas",
            detected_at=datetime(2026, 8, 10, tzinfo=UTC),
        )
        opp_id, _ = await repo.upsert(opp)

        async def _revienta(*_: object, **__: object) -> None:
            raise RuntimeError("disco lleno")

        monkeypatch.setattr(TriageDecisionRepo, "record", _revienta)

        registrado: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            service.log,
            "error",
            lambda evento, **kw: registrado.append((evento, kw)),
        )

        await service.apply_triage(
            db, opportunity_id=opp_id, status="ignored", reason="fuera_de_perfil"
        )

        # El cambio de estado, que es lo que ella pidió, se ha guardado.
        actualizada = await repo.get_by_id(opp_id)
        assert actualizada is not None and actualizada.triaging_status == "ignored"
        # Y el hueco en el historial no ha pasado inadvertido.
        assert registrado and registrado[0][0] == "triage.decision.no_registrada"
