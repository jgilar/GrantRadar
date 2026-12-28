"""Las fechas aproximadas se corrigen solas, y una confirmada por error se deshace.

El caso es el de la 950589: 20 días hábiles desde una publicación que aún no
había llegado, contados desde el alta en BDNS (22/12) y dados por buenos con un
«Sí» en el panel.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from grant_radar.api.app import build_app
from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import refresh, resolver
from grant_radar.deadline.rules import find_explicit_deadlines
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import (
    DeadlineFeedbackRepo,
    DOCMSumarioRepo,
    OpportunityRepo,
)

HOY = date(2026, 12, 28)
TITULO = (
    "Resolución de 16/12/2026, por la que se aprueba la convocatoria de subvenciones "
    "destinadas a la financiación de planes de formación para el diálogo social"
)
REGISTRO = {
    "codigo_bdns": "950589",
    "fecha_recepcion": "2026-12-22",
    "text_inicio": "Desde el día siguiente al de la publicación en el D.O.C.M.",
    "text_fin": "20 días desde el día siguiente al de la publicación de la resolución "
    "y su extracto en el D.O.C.M.",
}


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    s = Settings(
        db_path=tmp_path / "t.db", corpus_dir=tmp_path, starter_dir=tmp_path,
        log_file=tmp_path / "t.log", api_token="", dashboard_base_url="", smtp_user="",
    )
    await init_db(s.db_path)
    return s


@pytest.fixture
def registro(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Lo que contesta BDNS. Vacío es que no contesta."""
    actual = dict(REGISTRO)

    async def consulta(opps: list[Opportunity], **_) -> int:
        for opp in opps:
            opp.registry = dict(actual)
        return len(opps)

    async def documentos(*_, **__) -> list:
        return []

    monkeypatch.setattr(refresh, "refresh_registries", consulta)
    monkeypatch.setattr(resolver, "_document_text", documentos)
    return actual


async def _alta(settings: Settings, **extra) -> int:
    campos = dict(
        deadline=date(2027, 1, 22), deadline_origin="registro_texto",
        deadline_confidence=0.405, deadline_base_estimada=True,
    ) | extra
    opp_id, _ = await OpportunityRepo(settings.db_path).upsert(
        Opportunity(
            fingerprint="950589", source="bdns", title=TITULO,
            url="https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/950589",
            organism="Dirección General de Autónomos, Trabajo y Economía Social",
            detected_at=datetime(2026, 12, 23, tzinfo=UTC), matches_ong_profile=True,
            **campos,
        )
    )
    return opp_id


async def _plazo(settings: Settings, opp_id: int) -> tuple:
    o = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
    assert o is not None
    return o.deadline, o.deadline_origin, o.deadline_base_estimada


class TestLaRevisionDeCadaNoche:
    async def test_cuando_sale_en_el_docm_cuenta_desde_ahi(
        self, settings: Settings, registro: dict
    ) -> None:
        opp_id = await _alta(settings)
        await DOCMSumarioRepo(settings.db_path).save(
            fecha=date(2026, 12, 29), numero="248", url="https://docm.jccm.es/x",
            entries=[{
                "titulo": f"Ayudas y Subvenciones. {TITULO}.",
                "bdns": "950589",
                "url": "https://docm.jccm.es/docm/descargarArchivo.do?ruta=2026/12/29/pdf/2026_9999.pdf",
            }],
        )
        assert await refresh.refresh_approximate(settings, today=date(2026, 12, 30)) == 1
        assert await _plazo(settings, opp_id) == (date(2027, 1, 28), "registro_texto", False)

    async def test_cuando_el_registro_pone_la_fecha_manda_esa(
        self, settings: Settings, registro: dict
    ) -> None:
        opp_id = await _alta(settings)
        registro["fecha_fin"] = "2027-01-28"
        await refresh.refresh_approximate(settings, today=HOY)
        assert await _plazo(settings, opp_id) == (date(2027, 1, 28), "registro", False)

    async def test_sin_novedad_o_sin_respuesta_se_queda_como_estaba(
        self, settings: Settings, registro: dict
    ) -> None:
        opp_id = await _alta(settings)
        antes = await _plazo(settings, opp_id)
        await refresh.refresh_approximate(settings, today=HOY)
        assert await _plazo(settings, opp_id) == antes
        registro.clear()
        assert await refresh.refresh_approximate(settings, today=HOY) == 0
        assert await _plazo(settings, opp_id) == antes

    @pytest.mark.parametrize("origen", ["humano", "registro"])
    async def test_no_toca_lo_que_ya_es_firme(
        self, settings: Settings, registro: dict, origen: str
    ) -> None:
        opp_id = await _alta(settings, deadline_origin=origen, deadline_base_estimada=False)
        registro["fecha_fin"] = "2027-03-01"
        assert await refresh.refresh_approximate(settings, today=HOY) == 0
        assert (await _plazo(settings, opp_id))[0] == date(2027, 1, 22)


class TestLoQueVieneDelDiario:
    """La 950629 y sus hermanas: salen del DOCM y su texto cita el código BDNS."""

    async def _del_docm(self, settings: Settings, **extra) -> int:
        await DOCMSumarioRepo(settings.db_path).save(
            fecha=date(2026, 12, 24), numero="246", url="https://docm.jccm.es/x",
            entries=[{
                "titulo": f"Ayudas y Subvenciones. {TITULO}.", "bdns": "950629",
                "url": "https://docm.jccm.es/docm/descargarArchivo.do?ruta=2026/12/24/pdf/2026_9094.pdf",
            }],
        )
        opp_id, _ = await OpportunityRepo(settings.db_path).upsert(
            Opportunity(**(dict(
                fingerprint="docm", source="docm", title=TITULO,
                url="https://docm.jccm.es/docm/descargarArchivo.do?ruta=2026/12/24/pdf/2026_9094.pdf",
                raw_text=f"{TITULO}. Extracto BDNS (Identif.): 950629. [NID 2026/9094]",
                detected_at=datetime(2026, 12, 24, tzinfo=UTC), matches_ong_profile=True,
            ) | extra))
        )
        return opp_id

    @pytest.fixture(autouse=True)
    def _su_registro(self, registro: dict) -> None:
        registro.update(
            codigo_bdns="950629", text_fin="15 días hábiles",
            text_inicio="Al día siguiente de su publicación en el DOCM",
        )

    @pytest.mark.parametrize(
        "guardado",
        [
            {},
            dict(deadline=date(2027, 1, 31), deadline_origin="texto", deadline_confidence=0.85),
        ],
        ids=["sin-fecha", "con-la-de-la-memoria"],
    )
    async def test_se_corrige_con_el_registro(self, settings: Settings, guardado: dict) -> None:
        opp_id = await self._del_docm(settings, **guardado)
        assert await refresh.refresh_approximate(settings, today=HOY) == 1
        assert await _plazo(settings, opp_id) == (date(2027, 1, 19), "registro_texto", False)

    async def test_una_fecha_firme_no_se_cambia_por_una_aproximada(
        self, settings: Settings
    ) -> None:
        opp_id = await self._del_docm(
            settings, deadline=date(2027, 1, 19), deadline_origin="derivado",
            deadline_confidence=0.75,
        )
        await DOCMSumarioRepo(settings.db_path).save(
            fecha=date(2026, 12, 24), numero="246", url="https://docm.jccm.es/x", entries=[]
        )
        o = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        aproximada = resolver.ResolvedDeadline(
            fecha=date(2027, 1, 15), origen="registro_texto", confianza=0.5, base_estimada=True
        )
        assert o is not None and not refresh._improves(o, aproximada)

    def test_el_plazo_de_la_memoria_no_es_el_de_solicitud(self) -> None:
        texto = (
            "Esta memoria se presentará firmada digitalmente por la persona "
            "representante legal de la entidad hasta el 31 de enero del año siguiente."
        )
        assert find_explicit_deadlines(texto, today=HOY) == []


class _Modelo:
    name, model = "stub", "m"

    def __init__(self, respuesta: str) -> None:
        self.respuesta, self.preguntas = respuesta, 0

    async def complete(self, **_) -> str:
        self.preguntas += 1
        return self.respuesta


class TestLoQueLasReglasNoEntienden:
    RARO = "15 dias hábiles, a contar a partir el siguiente a su publicacion"
    BIEN = '{"cantidad": 15, "unidad": "dias_habiles", "desde_publicacion": true}'

    async def _revisa(self, settings: Settings, respuesta: str) -> _Modelo:
        modelo = _Modelo(respuesta)
        await refresh.refresh_approximate(
            settings, today=HOY, cascade=CascadeEnricher([modelo])  # type: ignore[list-item]
        )
        return modelo

    async def _sin_fecha(self, settings: Settings) -> int:
        return await _alta(
            settings, deadline=None, deadline_origin="desconocido",
            deadline_confidence=None, deadline_base_estimada=False,
        )

    async def test_lo_interpreta_un_modelo_y_sale_sin_confirmar(
        self, settings: Settings, registro: dict
    ) -> None:
        registro.update(text_fin=self.RARO, text_inicio="")
        opp_id = await self._sin_fecha(settings)
        assert (await self._revisa(settings, self.BIEN)).preguntas == 1
        assert await _plazo(settings, opp_id) == (date(2027, 1, 15), "llm", True)

    @pytest.mark.parametrize(
        "respuesta",
        [
            '{"cantidad": 20, "unidad": "dias_habiles", "desde_publicacion": true}',
            '{"cantidad": 15, "unidad": "dias_naturales", "desde_publicacion": true}',
            '{"cantidad": 15, "unidad": "dias_habiles", "desde_publicacion": false}',
            '{"cantidad": null}', "no lo sé",
        ],
        ids=["otra-cantidad", "otra-unidad", "no-desde-publicacion", "sin-plazo", "sin-json"],
    )
    async def test_no_puede_inventarse_nada(
        self, settings: Settings, registro: dict, respuesta: str
    ) -> None:
        registro.update(text_fin=self.RARO, text_inicio="")
        opp_id = await self._sin_fecha(settings)
        await self._revisa(settings, respuesta)
        assert (await _plazo(settings, opp_id))[0] is None

    @pytest.mark.parametrize("fin", [REGISTRO["text_fin"], "Hasta agotar el crédito", ""])
    async def test_no_se_pregunta_si_no_hace_falta(
        self, settings: Settings, registro: dict, fin: str
    ) -> None:
        registro.update(text_fin=fin)
        await self._sin_fecha(settings)
        assert (await self._revisa(settings, self.BIEN)).preguntas == 0


class TestElBoton:
    BOTON = "Dejar como aproximada"

    async def test_deshace_un_si_dado_por_error(
        self, settings: Settings, registro: dict
    ) -> None:
        opp_id = await _alta(settings)
        client = TestClient(build_app(settings))
        ficha = f"/opportunities/{opp_id}"
        assert self.BOTON not in client.get(ficha).text
        client.post(f"{ficha}/deadline-feedback", data={"veredicto": "correcto"})
        assert (await _plazo(settings, opp_id))[1] == "humano"
        assert self.BOTON in client.get(ficha).text

        r = client.post(f"{ficha}/deadline-release", follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, ficha)
        assert await _plazo(settings, opp_id) == (date(2027, 1, 22), "registro_texto", True)
        assert await DeadlineFeedbackRepo(settings.db_path).list_for_opportunity(opp_id) == []
        assert self.BOTON not in client.get(ficha).text

    async def test_si_no_puede_calcularla_ahora_queda_sin_confirmar(
        self, settings: Settings, registro: dict
    ) -> None:
        opp_id = await _alta(settings, deadline_origin="humano", deadline_base_estimada=False)
        registro.clear()
        client = TestClient(build_app(settings))
        client.post(f"/opportunities/{opp_id}/deadline-release")
        assert await _plazo(settings, opp_id) == (None, "desconocido", False)

        registro.update(REGISTRO)
        await refresh.refresh_approximate(settings, today=HOY)
        assert await _plazo(settings, opp_id) == (date(2027, 1, 22), "registro_texto", True)

    async def test_no_borra_la_fecha_de_un_alta_a_mano(
        self, settings: Settings, registro: dict
    ) -> None:
        opp_id = await _alta(
            settings, deadline_origin="humano", deadline_base_estimada=False,
            entry_origin="humano",
        )
        client = TestClient(build_app(settings))
        assert self.BOTON not in client.get(f"/opportunities/{opp_id}").text
        assert client.post(f"/opportunities/{opp_id}/deadline-release").status_code == 400
        assert (await _plazo(settings, opp_id))[0] == date(2027, 1, 22)
