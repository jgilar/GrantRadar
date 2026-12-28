"""Tests del crawler BDNS contra respuestas REALES del API.

Los fixtures de `tests/fixtures/` son capturas literales del API público
(2026-08-10), no inventadas: el bug de la fase 1 fue precisamente que el
crawler parseaba una forma de respuesta que el endpoint no devuelve.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from grant_radar.crawler.base import Opportunity
from grant_radar.crawler.bdns import (
    BDNS_DETAIL_BASE,
    BDNSCrawler,
    _parse_amount,
    _parse_date,
    detail_to_opportunity,
    document_url,
    is_competitive,
    is_eligible_beneficiary,
    is_open,
    normalize_registry_url,
)

FIXTURES = Path(__file__).parent.parent / "fixtures"


@pytest.fixture(scope="module")
def busqueda() -> dict[str, Any]:
    return json.loads((FIXTURES / "bdns_busqueda.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def detalles() -> dict[str, Any]:
    return json.loads((FIXTURES / "bdns_detalle.json").read_text(encoding="utf-8"))


class TestDetailToOpportunity:
    def test_maps_real_detail(self, detalles: dict[str, Any]) -> None:
        opp = detail_to_opportunity(detalles["924371"])
        assert opp is not None
        assert opp.source == "bdns"
        # El bug de la fase 1: `organo` es un dict anidado y el organismo
        # quedaba a None en TODAS las opportunities de BDNS.
        assert opp.organism == "DIPUTACIÓN PROVINCIAL DE SEVILLA"
        assert opp.deadline == date(2026, 9, 21)
        assert opp.amount_eur == 430600
        assert "924371" in opp.url
        assert opp.fingerprint

    def test_registry_fields_travel_to_gate(self, detalles: dict[str, Any]) -> None:
        opp = detail_to_opportunity(detalles["924371"])
        assert opp.registry["tipo_convocatoria"] == "Concurrencia competitiva - canónica"
        assert opp.registry["tipos_beneficiarios"] == [
            "PERSONAS JURÍDICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA"
        ]
        assert opp.registry["finalidad"]
        assert opp.registry["elegible_determinista"] is True

    def test_nominativa_keeps_its_type_for_the_gate(self, detalles: dict[str, Any]) -> None:
        """Las nominativas NO se descartan en el crawler: el tipo viaja al gate."""
        opp = detail_to_opportunity(detalles["924312"])
        assert "directa" in opp.registry["tipo_convocatoria"].lower()

    def test_missing_codigo_returns_none(self) -> None:
        assert detail_to_opportunity({"descripcion": "x"}) is None


class TestDeterministicFilters:
    def test_eligible_beneficiary(self) -> None:
        assert is_eligible_beneficiary(
            ["PERSONAS JURÍDICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA"]
        )

    def test_sin_informacion_passes(self) -> None:
        """La ausencia de dato no es una exclusión."""
        assert is_eligible_beneficiary(["SIN INFORMACION ESPECIFICA"])
        assert is_eligible_beneficiary([])

    def test_companies_and_individuals_excluded(self) -> None:
        assert not is_eligible_beneficiary(["GRAN EMPRESA"])
        assert not is_eligible_beneficiary(
            ["PYME Y PERSONAS FÍSICAS QUE DESARROLLAN ACTIVIDAD ECONÓMICA"]
        )
        assert not is_eligible_beneficiary(
            ["PERSONAS FÍSICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA"]
        )

    def test_deadline_wins_over_abierto_flag(self, detalles: dict[str, Any]) -> None:
        """Caso real: `abierto: false` con plazo aún por vencer.

        El flag refleja el estado en el momento de la consulta y llega a false
        en convocatorias cuyo plazo empieza más tarde. Manda la fecha de fin.
        """
        detail = detalles["924371"]
        assert detail["abierto"] is False
        assert is_open(detail, today=date(2026, 8, 10)) is True

    def test_closed_deadline_is_dropped(self, detalles: dict[str, Any]) -> None:
        assert is_open(detalles["924312"], today=date(2026, 8, 10)) is False

    def test_no_deadline_falls_back_to_flag(self) -> None:
        assert is_open({"abierto": True}, today=date(2026, 8, 10)) is True
        assert is_open({"abierto": False}, today=date(2026, 8, 10)) is False

    def test_recent_reception_survives_a_false_abierto(self) -> None:
        """Caso real anonimizado: BDNS 900123, Fundación Asistencial de CLM.

        Cuenta el plazo desde su publicación en el DOCM, así que se registra
        sin fechas de solicitud y el registro la marca cerrada. Estaba viva y
        era el mejor encaje del catálogo; con el criterio anterior se perdía.
        """
        detail = {
            "abierto": False,
            "fechaFinSolicitud": None,
            "fechaRecepcion": "2026-07-22",
        }
        assert is_open(detail, today=date(2026, 8, 10)) is True

    def test_old_reception_is_still_dropped(self) -> None:
        """El margen no debe resucitar el catálogo de años anteriores."""
        detail = {
            "abierto": False,
            "fechaFinSolicitud": None,
            "fechaRecepcion": "2026-01-15",
        }
        assert is_open(detail, today=date(2026, 8, 10)) is False

    def test_explicit_past_deadline_wins_over_recent_reception(self) -> None:
        """Con fecha de fin registrada manda ella: una recepción reciente no
        puede reabrir algo que consta cerrado."""
        detail = {
            "abierto": True,
            "fechaFinSolicitud": "2026-08-01",
            "fechaRecepcion": "2026-08-09",
        }
        assert is_open(detail, today=date(2026, 8, 10)) is False

    def test_concesion_directa_is_dropped(self) -> None:
        """Nominativas: ya tienen beneficiario, no hay nada que solicitar.
        Eran 42 de 46 de lo que devolvía el registro en la primera medición."""
        assert is_competitive({"tipoConvocatoria": "Concesión directa - instrumental"}) is False
        assert is_competitive({"tipoConvocatoria": "CONCESIÓN DIRECTA"}) is False
        # El campo es texto libre: no fiarse de la acentuación.
        assert is_competitive({"tipoConvocatoria": "Concesion directa"}) is False

    def test_concurrencia_competitiva_passes(self) -> None:
        assert is_competitive({"tipoConvocatoria": "Concurrencia competitiva - canónica"}) is True

    def test_missing_tipo_is_not_an_exclusion(self) -> None:
        assert is_competitive({}) is True
        assert is_competitive({"tipoConvocatoria": ""}) is True


class TestParseHelpers:
    def test_parse_date_iso(self) -> None:
        assert _parse_date("2026-04-29") == date(2026, 4, 29)

    def test_parse_date_dmy(self) -> None:
        assert _parse_date("29/04/2026") == date(2026, 4, 29)

    def test_parse_date_invalid(self) -> None:
        assert _parse_date("garbage") is None
        assert _parse_date(None) is None

    def test_parse_amount(self) -> None:
        assert _parse_amount(100000.75) == 100001
        assert _parse_amount("250000") == 250000
        assert _parse_amount("garbage") is None
        assert _parse_amount(None) is None


class _FakeAPI:
    """Sustituye a httpx.AsyncClient devolviendo los fixtures capturados."""

    def __init__(self, busqueda: dict[str, Any], detalles: dict[str, Any]) -> None:
        self.busqueda = busqueda
        self.detalles = detalles
        self.search_calls: list[dict[str, Any]] = []
        self.detail_calls: list[str] = []

    async def get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        params = params or {}
        request = httpx.Request("GET", url)
        if url.endswith("/convocatorias/busqueda"):
            self.search_calls.append(params)
            return httpx.Response(200, json=self.busqueda, request=request)

        code = str(params.get("numConv"))
        self.detail_calls.append(code)
        detail = self.detalles.get(code)
        if detail is None:
            # Los códigos del fixture de búsqueda para los que no capturamos
            # detalle: se responde algo válido, abierto y elegible.
            detail = {
                "codigoBDNS": code,
                "descripcion": f"Convocatoria {code}",
                "organo": {"nivel3": "ORGANISMO X"},
                "fechaFinSolicitud": "2026-12-31",
                "tiposBeneficiarios": [
                    {"descripcion": "PERSONAS JURÍDICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA"}
                ],
            }
        return httpx.Response(200, json=detail, request=request)

    async def aclose(self) -> None:  # pragma: no cover - interfaz
        return None


class TestBDNSCrawlerDiscover:
    async def test_two_server_side_queries(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        """Un barrido estatal y otro por regiones de CLM, no un volcado global."""
        api = _FakeAPI(busqueda, detalles)
        crawler = BDNSCrawler(client=api, max_pages=1, detail_delay_seconds=0)
        await crawler.discover()

        assert len(api.search_calls) == 2
        assert api.search_calls[0]["tipoAdministracion"] == "C"
        assert api.search_calls[1]["regiones"] == [39, 40, 41, 42, 43, 44]
        assert all("fechaDesde" in c and "fechaHasta" in c for c in api.search_calls)

    async def test_known_fingerprints_skip_detail_call(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        """Lo ya visto no gasta una llamada de detalle."""
        from grant_radar.crawler.bdns import BDNS_DETAIL_BASE
        from grant_radar.crawler.dedupe import fingerprint as make_fp

        first = busqueda["content"][0]
        known = {
            make_fp(
                f"{BDNS_DETAIL_BASE}/{first['numeroConvocatoria']}",
                first["descripcion"],
            )
        }
        api = _FakeAPI(busqueda, detalles)
        crawler = BDNSCrawler(
            client=api,
            max_pages=1,
            detail_delay_seconds=0,
            known_fingerprints=known,
        )
        await crawler.discover()
        assert first["numeroConvocatoria"] not in api.detail_calls

    async def test_drops_closed_and_ineligible(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        api = _FakeAPI(busqueda, detalles)
        crawler = BDNSCrawler(client=api, max_pages=1, detail_delay_seconds=0)
        results = await crawler.discover()

        # 924312 está en el fixture de búsqueda y su plazo cerró el 2026-07-30.
        assert "924312" in api.detail_calls
        assert all("924312" not in o.url for o in results)
        assert all(o.organism for o in results), "toda opp de BDNS lleva organismo"

    async def test_detail_failure_does_not_break_the_run(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        class _FlakyAPI(_FakeAPI):
            async def get(self, url: str, params: dict[str, Any] | None = None):
                if not url.endswith("/convocatorias/busqueda"):
                    raise httpx.ConnectError("boom")
                return await super().get(url, params)

        api = _FlakyAPI(busqueda, detalles)
        crawler = BDNSCrawler(client=api, max_pages=1, detail_delay_seconds=0)
        assert await crawler.discover() == []


class TestProcedenciaDelPlazo:
    def test_con_fecha_fin_nace_como_registral(self, detalles: dict[str, Any]) -> None:
        opp = detail_to_opportunity(detalles["924371"])
        assert opp is not None
        assert opp.deadline is not None
        assert opp.deadline_origin == "registro"
        assert opp.deadline_confidence == 1.0

    def test_sin_fecha_fin_nace_desconocida(self, detalles: dict[str, Any]) -> None:
        """Las que cuentan el plazo desde el DOCM entran sin fecha, y eso es
        un dato explícito, no un hueco: lo resuelve `deadline.resolver`."""
        detalle = dict(detalles["924371"])
        detalle["fechaFinSolicitud"] = None
        opp = detail_to_opportunity(detalle)
        assert opp is not None
        assert opp.deadline is None
        assert opp.deadline_origin == "desconocido"

    def test_fecha_ilegible_no_se_marca_como_registral(
        self, detalles: dict[str, Any]
    ) -> None:
        """La marca depende de la fecha parseada, no de que el campo venga."""
        detalle = dict(detalles["924371"])
        detalle["fechaFinSolicitud"] = "en breve"
        opp = detail_to_opportunity(detalle)
        assert opp is not None
        assert opp.deadline is None
        assert opp.deadline_origin == "desconocido"

    def test_guarda_fecha_recepcion_para_los_plazos_relativos(
        self, detalles: dict[str, Any]
    ) -> None:
        detalle = dict(detalles["924371"])
        detalle["fechaRecepcion"] = "2026-08-05"
        opp = detail_to_opportunity(detalle)
        assert opp is not None
        assert opp.registry["fecha_recepcion"] == "2026-08-05"


class TestNormalizeRegistryUrl:
    """`urlBasesReguladoras` no siempre es una URL.

    Valores reales del API (2026-08-11): «DOCM», «jccm.es», «www.dipualba.es».
    Los dos primeros grupos hay que tratarlos distinto, y ninguno con `urljoin`
    contra la ficha de BDNS: eso daría un 404 en el host equivocado.
    """

    @pytest.mark.parametrize(
        ("crudo", "esperado"),
        [
            ("https://docm.jccm.es/x.pdf", "https://docm.jccm.es/x.pdf"),
            ("http://ayto.es/bases", "http://ayto.es/bases"),
            # Hostname pelado: le falta el esquema, no es una ruta relativa.
            ("www.madridejos.es", "https://www.madridejos.es"),
            ("jccm.es", "https://jccm.es"),
            ("www.dipualba.es/ayudas?id=3", "https://www.dipualba.es/ayudas?id=3"),
            # El nombre del diario oficial no se arregla: se descarta.
            ("DOCM", None),
            ("BOE", None),
            ("No procede", None),
            ("", None),
            (None, None),
            ("una frase suelta sin dominio", None),
        ],
    )
    def test_casos_reales(self, crudo: str | None, esperado: str | None) -> None:
        assert normalize_registry_url(crudo) == esperado


class TestDocumentosDelDetalle:
    """El plazo está en el documento de la CONVOCATORIA, no en las bases."""

    def _detalle(self, documentos: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "codigoBDNS": "900123",
            "descripcion": "Convocatoria de prueba",
            "documentos": documentos,
        }

    def test_construye_la_url_de_descarga(self) -> None:
        assert document_url(1498372) == (
            "https://www.infosubvenciones.es/bdnstrans/api/convocatorias/"
            "documentos?idDocumento=1498372"
        )

    def test_pone_la_convocatoria_por_delante_de_los_anexos(self) -> None:
        opp = detail_to_opportunity(self._detalle([
            {"id": 1, "nombreFic": "Anexo_I_Solicitud.pdf", "descripcion": "Modelo"},
            {"id": 2, "nombreFic": "2026_ConvocatoriaFSCLM.pdf",
             "descripcion": "Documento de la convocatoria en español"},
        ]))
        assert opp is not None
        assert [d["id"] for d in opp.registry["documentos"]] == [2, 1]

    def test_descarta_entradas_sin_id(self) -> None:
        opp = detail_to_opportunity(self._detalle([{"nombreFic": "x.pdf"}]))
        assert opp is not None
        assert opp.registry["documentos"] == []


class TestPlazoRedactado:
    def test_guarda_textfin_y_lo_mete_en_raw_text(self) -> None:
        """`raw_text` alimenta al gate y a `resolve_offline`."""
        opp = detail_to_opportunity({
            "codigoBDNS": "900123",
            "descripcion": "Convocatoria de prueba",
            "textFin": "15 días hábiles desde el día siguiente a su publicación en el DOCM",
            "textInicio": "Al día siguiente de su publicación en el DOCM",
            "fechaRecepcion": "2026-07-22",
        })
        assert opp is not None
        assert opp.registry["text_fin"].startswith("15 días hábiles")
        assert opp.registry["text_inicio"]
        assert "15 días hábiles" in (opp.raw_text or "")

    def test_guarda_la_fecha_del_anuncio_en_el_diario(self) -> None:
        opp = detail_to_opportunity({
            "codigoBDNS": "1",
            "descripcion": "x",
            "anuncios": [{
                "titulo": "Extracto", "desDiarioOficial": "B.O.P. DE CIUDAD REAL",
                "datPublicacion": "2026-08-05",
                "url": "https://se1.dipucr.es/getDocument.do?doc=1",
            }],
        })
        assert opp is not None
        assert opp.registry["anuncios"][0]["fecha_publicacion"] == "2026-08-05"
        assert opp.registry["anuncios"][0]["diario"] == "B.O.P. DE CIUDAD REAL"


class TestRefreshRegistry:
    """`registry` no se persiste, así que lo leído de la BD llega sin
    `documentos[]`, sin `bases_url` y sin `textFin`.

    Sin repoblarlo, la única URL que le queda a `resolve-deadlines` es la ficha
    del registro, que no lleva enlace a PDF: la primera pasada de `--force`
    acabó con 0 documentos de 70 intentos por esto.
    """

    def test_codigo_de_la_url_de_la_ficha(self) -> None:
        from grant_radar.crawler.bdns import codigo_bdns_from_url

        assert codigo_bdns_from_url(f"{BDNS_DETAIL_BASE}/905291") == "905291"
        assert codigo_bdns_from_url("https://example.org/otra-cosa") is None
        assert codigo_bdns_from_url(None) is None

    async def test_repuebla_registry_y_raw_text(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        from grant_radar.crawler.bdns import refresh_registry

        api = _FakeAPI(busqueda, detalles)
        guardada = Opportunity(
            fingerprint="fp",
            source="bdns",
            url=f"{BDNS_DETAIL_BASE}/905291",
            title="Convocatoria guardada",
            detected_at=datetime(2026, 8, 11, tzinfo=UTC),
        )
        assert guardada.registry == {}

        assert await refresh_registry(guardada, client=api) is True
        assert guardada.registry != {}
        assert "codigo_bdns" in guardada.registry
        assert guardada.raw_text

    async def test_una_url_que_no_es_del_registro_no_pide_nada(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        from grant_radar.crawler.bdns import refresh_registry

        api = _FakeAPI(busqueda, detalles)
        ajena = Opportunity(
            fingerprint="fp",
            source="bdns",
            url="https://www.boe.es/algo",
            title="Sin código",
            detected_at=datetime(2026, 8, 11, tzinfo=UTC),
        )
        assert await refresh_registry(ajena, client=api) is False
        assert api.detail_calls == []

    async def test_no_toca_las_que_ya_traen_registry_ni_las_de_otra_fuente(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        from grant_radar.crawler.bdns import refresh_registries

        api = _FakeAPI(busqueda, detalles)
        con_registry = Opportunity(
            fingerprint="a", source="bdns", url=f"{BDNS_DETAIL_BASE}/1",
            title="ya poblada", detected_at=datetime(2026, 8, 11, tzinfo=UTC),
            registry={"codigo_bdns": "1"},
        )
        de_otra_fuente = Opportunity(
            fingerprint="b", source="docm", url="https://docm.jccm.es/x",
            title="docm", detected_at=datetime(2026, 8, 11, tzinfo=UTC),
        )
        assert await refresh_registries([con_registry, de_otra_fuente], client=api) == 0
        assert api.detail_calls == []

    async def test_un_fallo_del_registro_no_tumba_las_demas(
        self, busqueda: dict[str, Any], detalles: dict[str, Any]
    ) -> None:
        from grant_radar.crawler.bdns import refresh_registries

        class _ApiQueFalla(_FakeAPI):
            async def get(self, url: str, params: dict[str, Any] | None = None):
                code = str((params or {}).get("numConv"))
                if code == "905291":
                    raise httpx.ConnectError("caído")
                return await super().get(url, params)

        api = _ApiQueFalla(busqueda, detalles)
        opps = [
            Opportunity(
                fingerprint=f"fp{code}", source="bdns",
                url=f"{BDNS_DETAIL_BASE}/{code}", title=f"c{code}",
                detected_at=datetime(2026, 8, 11, tzinfo=UTC),
            )
            for code in ("905291", "905311")
        ]
        assert await refresh_registries(opps, client=api) == 1
        assert opps[0].registry == {}
        assert opps[1].registry != {}
