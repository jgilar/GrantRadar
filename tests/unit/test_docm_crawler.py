"""Tests del crawler DOCM (parser HTML + crawler con httpx mockeado)."""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from grant_radar.crawler.docm import (
    DOCM_BOLETIN_URL,
    MAX_FALLOS_SEGUIDOS,
    DOCMCrawler,
    DOCMDateMismatchError,
    backfill_sumarios,
    bdns_identificador,
    parse_sumario_html,
    sin_edicion,
    sumario_date,
    sumario_entries,
    sumario_numero,
)

KEYWORDS = ["subvención", "subvenciones", "ayudas", "convocatoria"]


# Reproduce la estructura real del sumario: el boletín completo va en un
# <form action=...docm_NNN.pdf>, y cada disposición en un <a> con
# ruta=YYYY/MM/DD/pdf/YYYY_NNNN.pdf. Verificado contra docm.jccm.es el
# 13/08/2026 (Núm. 142 del 28/07/2026 y Núm. 154 del 13/08/2026).
SAMPLE_HTML = """
<html><body>
  <form action="descargarArchivo.do?ruta=2026/04/29/pdf/docm_083.pdf&tipo=rutaDocm" method="post">
    <input type="image" src="./images/pdf-completo.gif" alt="pdf &gt;" />
  </form>
  <h2>CONSEJERÍA DE BIENESTAR SOCIAL</h2>
  <li>
    <a href="./descargarArchivo.do?ruta=2026/04/29/pdf/2026_4567.pdf&tipo=rutaDocm">Ayudas y Subvenciones. Orden 89/2026</a>,
    de 25 de abril, por la que se convocan subvenciones para programas de
    discapacidad en Castilla-La Mancha.
  </li>
  <li>
    <a href="./descargarArchivo.do?ruta=2026/04/29/pdf/2026_4568.pdf&tipo=rutaDocm">Personal. Resolución</a>,
    nombramiento personal de la Junta de Comunidades.
  </li>
  <h2>CONSEJERÍA DE EDUCACIÓN</h2>
  <li>
    <a href="./descargarArchivo.do?ruta=2026/04/29/pdf/2026_4569.pdf&tipo=rutaDocm">Ayudas y Subvenciones. Orden 90/2026</a>,
    convocatoria de ayudas al estudio para 2026/2027.
    Extracto BDNS (Identif.): 918314. [NID 2026/4569]
  </li>
</body></html>
"""

# Un día sin edición (sábado, domingo, festivo): 200, sin rutas, con el aviso.
SIN_EDICION_HTML = """
<html><body>
  <div class="contenido">
    Fecha: 20260809
    Este Diario Oficial no está disponible temporalmente. Por favor, vuelva a
    intentarlo más adelante.
  </div>
</body></html>
"""


class TestParseSumarioHtml:
    def test_filters_by_keyword(self) -> None:
        opps = parse_sumario_html(SAMPLE_HTML, keywords=KEYWORDS)
        # 2 disposiciones de "Ayudas y Subvenciones" matchean,
        # la de personal no (no contiene keyword).
        assert len(opps) == 2
        titles = " ".join(o.title for o in opps)
        assert "discapacidad" in titles
        assert "estudio" in titles

    def test_extracts_organism_from_previous_heading(self) -> None:
        opps = parse_sumario_html(SAMPLE_HTML, keywords=KEYWORDS)
        social = next(o for o in opps if "discapacidad" in o.title.lower())
        assert "BIENESTAR SOCIAL" in (social.organism or "")

    def test_url_absolute(self) -> None:
        opps = parse_sumario_html(SAMPLE_HTML, keywords=KEYWORDS)
        for o in opps:
            assert o.url.startswith("https://docm.jccm.es/")

    def test_source_is_docm(self) -> None:
        opps = parse_sumario_html(SAMPLE_HTML, keywords=KEYWORDS)
        assert all(o.source == "docm" for o in opps)

    def test_empty_html_returns_empty(self) -> None:
        assert parse_sumario_html("<html></html>", keywords=KEYWORDS) == []

    def test_fingerprints_unique(self) -> None:
        opps = parse_sumario_html(SAMPLE_HTML, keywords=KEYWORDS)
        fps = {o.fingerprint for o in opps}
        assert len(fps) == len(opps)

    def test_la_fecha_de_publicacion_se_recupera_de_la_url(self) -> None:
        """En el DOCM la fecha de publicación no hay que deducirla: va en la
        ruta del PDF de cada disposición. Y ahí se queda.

        Estuvo además copiada en `registry["fecha_publicacion"]`, que no leía
        nadie. Quien la necesita es `deadline`, y la saca de la URL con
        `archive.fecha_en_url_docm`. El aserto cruza las dos mitades a
        propósito: si alguien cambia el formato del enlace o el host, `deadline`
        se queda sin la fecha, y eso tiene que fallar aquí en vez de degradarse
        en silencio a «sin plazo».
        """
        from grant_radar.deadline.archive import fecha_en_url_docm

        opps = parse_sumario_html(SAMPLE_HTML, keywords=KEYWORDS)
        assert opps
        assert all(fecha_en_url_docm(o.url) == date(2026, 4, 29) for o in opps)
        assert all("fecha_publicacion" not in o.registry for o in opps)


class TestFechaServida:
    def test_sumario_date_de_la_ruta(self) -> None:
        assert sumario_date(SAMPLE_HTML) == date(2026, 4, 29)

    def test_sumario_numero(self) -> None:
        assert sumario_numero(SAMPLE_HTML) == "083"

    def test_sin_rutas_no_hay_fecha(self) -> None:
        assert sumario_date("<html><body>nada</body></html>") is None

    def test_sin_edicion_detectado(self) -> None:
        assert sin_edicion(SIN_EDICION_HTML) is True

    def test_un_boletin_normal_no_es_sin_edicion(self) -> None:
        assert sin_edicion(SAMPLE_HTML) is False


class TestSumarioEntries:
    def test_incluye_todas_las_disposiciones_sin_filtrar(self) -> None:
        """El archivo guarda el boletín, no el filtro de hoy: la de personal
        también entra aunque no matchee ninguna keyword."""
        entries = sumario_entries(SAMPLE_HTML)
        assert len(entries) == 3
        assert any("Personal" in e["titulo"] for e in entries)

    def test_excluye_el_pdf_del_boletin_completo(self) -> None:
        """`docm_083.pdf` es el diario entero, no una disposición."""
        entries = sumario_entries(SAMPLE_HTML)
        assert all("docm_083.pdf" not in e["url"] for e in entries)

    def test_guarda_el_codigo_bdns_del_extracto(self) -> None:
        """Es el único dato que une el boletín con el registro: BDNS no enlaza
        con el DOCM, pero el DOCM cita a BDNS con el número exacto."""
        entries = {e["url"].split("/")[-1]: e for e in sumario_entries(SAMPLE_HTML)}
        estudio = entries["2026_4569.pdf&tipo=rutaDocm"]
        assert estudio["bdns"] == "918314"

    def test_una_disposicion_sin_extracto_no_lo_inventa(self) -> None:
        entries = {e["url"].split("/")[-1]: e for e in sumario_entries(SAMPLE_HTML)}
        assert entries["2026_4568.pdf&tipo=rutaDocm"]["bdns"] == ""

    @pytest.mark.parametrize(
        "texto,esperado",
        [
            ("… para el ejercicio 2026. Extracto BDNS (Identif.): 900123. [NID 2026/5123]", "900123"),
            ("BDNS (Identif.):921057.", "921057"),
            ("Base de Datos Nacional de Subvenciones (BDNS) y el artículo 20.8", ""),
            ("", ""),
        ],
    )
    def test_identificador_bdns(self, texto: str, esperado: str) -> None:
        assert bdns_identificador(texto) == esperado


@pytest.mark.asyncio
class TestDOCMCrawlerDiscover:
    async def test_pide_la_fecha_por_el_endpoint_que_la_respeta(self) -> None:
        """`sumario.do?fechaDocm=` ignora el parámetro y sirve siempre hoy
        (verificado contra el servidor el 13/08/2026). El que la respeta es
        `cambiarBoletin.do?fecha=YYYYMMDD`."""
        crawler = DOCMCrawler(keywords=KEYWORDS, target_date=date(2026, 4, 29))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SAMPLE_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            await crawler.discover()

        args, kwargs = mock_get.call_args
        assert args[0] == DOCM_BOLETIN_URL
        assert kwargs["params"] == {"fecha": "20260429"}

    async def test_404_returns_empty_list(self) -> None:
        crawler = DOCMCrawler(keywords=KEYWORDS, target_date=date(2026, 4, 26))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=404,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            assert await crawler.discover() == []

    async def test_parses_sumario_response(self) -> None:
        crawler = DOCMCrawler(keywords=KEYWORDS, target_date=date(2026, 4, 29))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SAMPLE_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            results = await crawler.discover()
        assert len(results) == 2
        assert all(o.source == "docm" for o in results)

    async def test_dia_sin_edicion_no_es_un_fallo(self) -> None:
        crawler = DOCMCrawler(keywords=KEYWORDS, target_date=date(2026, 8, 9))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SIN_EDICION_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            assert await crawler.discover() == []

    async def test_otro_dia_levanta_en_vez_de_callarse(self) -> None:
        """El fallo original: devolver el boletín de otro día sin decir nada.

        Se pide el 28/07 y el servidor contesta con el del 29/04. Antes esto
        pasaba inadvertido; ahora revienta y el orquestador lo registra.
        """
        crawler = DOCMCrawler(keywords=KEYWORDS, target_date=date(2026, 7, 28))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SAMPLE_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            with pytest.raises(DOCMDateMismatchError) as exc:
                await crawler.discover()

        assert exc.value.pedida == date(2026, 7, 28)
        assert exc.value.servida == date(2026, 4, 29)

    async def test_html_irreconocible_tambien_levanta(self) -> None:
        """Sin rutas y sin el aviso de «no disponible» no se puede afirmar que
        el día pedido sea el servido. Callar sería volver al fallo mudo."""
        crawler = DOCMCrawler(keywords=KEYWORDS, target_date=date(2026, 7, 28))
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text="<html><body>rediseño</body></html>",
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            with pytest.raises(DOCMDateMismatchError):
                await crawler.discover()

    async def test_archiva_el_sumario_completo(self) -> None:
        guardado: dict = {}

        class FakeArchive:
            async def save(self, *, fecha, numero, url, entries) -> None:  # type: ignore[no-untyped-def]
                guardado.update(
                    fecha=fecha, numero=numero, url=url, entries=entries
                )

        crawler = DOCMCrawler(
            keywords=KEYWORDS, target_date=date(2026, 4, 29), archive=FakeArchive()
        )
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SAMPLE_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            await crawler.discover()

        assert guardado["fecha"] == date(2026, 4, 29)
        assert guardado["numero"] == "083"
        # Las 3, no solo las 2 que matchean keyword.
        assert len(guardado["entries"]) == 3

    async def test_archiva_tambien_el_dia_sin_edicion(self) -> None:
        """«Ese día no hubo DOCM» es un hecho, y archivarlo es lo que distingue
        un tramo COMPLETO de uno con agujeros — y lo que evita que el backfill
        vuelva a pedir todos los sábados en cada pasada."""
        guardado: dict = {}

        class FakeArchive:
            async def save(self, *, fecha, numero, url, entries) -> None:  # type: ignore[no-untyped-def]
                guardado.update(fecha=fecha, numero=numero, url=url, entries=entries)

        crawler = DOCMCrawler(
            keywords=KEYWORDS, target_date=date(2026, 8, 9), archive=FakeArchive()
        )
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SIN_EDICION_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            assert await crawler.discover() == []

        assert guardado["fecha"] == date(2026, 8, 9)
        assert guardado["entries"] == []
        assert guardado["numero"] is None

    async def test_no_archiva_si_la_fecha_no_cuadra(self) -> None:
        """Archivar un boletín bajo la fecha equivocada envenenaría justo la
        consulta para la que existe el archivo."""
        llamadas: list = []

        class FakeArchive:
            async def save(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
                llamadas.append(kwargs)

        crawler = DOCMCrawler(
            keywords=KEYWORDS, target_date=date(2026, 7, 28), archive=FakeArchive()
        )
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = httpx.Response(
                status_code=200,
                text=SAMPLE_HTML,
                request=httpx.Request("GET", "https://docm.jccm.es/x"),
            )
            with pytest.raises(DOCMDateMismatchError):
                await crawler.discover()

        assert llamadas == []


class _FakeArchive:
    """Archivo en memoria. Guarda en el orden en que le llegan los días."""

    def __init__(self) -> None:
        self.guardados: list[tuple[date, int]] = []

    async def save(self, *, fecha, numero, url, entries) -> None:  # type: ignore[no-untyped-def]
        self.guardados.append((fecha, len(entries)))

    @property
    def fechas(self) -> list[date]:
        return [f for f, _ in self.guardados]


def _respuesta(texto: str) -> httpx.Response:
    return httpx.Response(
        status_code=200,
        text=texto,
        request=httpx.Request("GET", "https://docm.jccm.es/x"),
    )


def _html_del_dia(fecha: date) -> str:
    """Un sumario mínimo pero coherente: la ruta de sus PDF lleva su fecha, que
    es lo que la guarda del hallazgo 8 contrasta."""
    ruta = fecha.strftime("%Y/%m/%d")
    return f"""
    <html><body>
      <form action="descargarArchivo.do?ruta={ruta}/pdf/docm_001.pdf&tipo=rutaDocm"></form>
      <li><a href="./descargarArchivo.do?ruta={ruta}/pdf/2026_1.pdf&tipo=rutaDocm">Ayudas y Subvenciones. Orden</a>,
      convocatoria de subvenciones. Extracto BDNS (Identif.): 900001. [NID 2026/1]</li>
    </body></html>
    """


@pytest.mark.asyncio
class TestBackfill:
    """Rellenar el archivo hacia atrás: un GET por día, sin paralelizar."""

    async def _correr(self, **kwargs: Any) -> tuple[Any, _FakeArchive, list[Any]]:
        archivo = _FakeArchive()
        pedidas: list[Any] = []

        async def fake_get(self, url, **kw):  # type: ignore[no-untyped-def]
            fecha_param = kw["params"]["fecha"]
            pedidas.append(fecha_param)
            pedida = date(
                int(fecha_param[:4]), int(fecha_param[4:6]), int(fecha_param[6:])
            )
            if pedida.weekday() >= 5:
                return _respuesta(SIN_EDICION_HTML)
            return _respuesta(_html_del_dia(pedida))

        with patch("httpx.AsyncClient.get", new=fake_get):
            report = await backfill_sumarios(archivo, delay=0.0, **kwargs)
        return report, archivo, pedidas

    async def test_un_get_por_dia_del_tramo(self) -> None:
        report, _archivo, pedidas = await self._correr(
            desde=date(2026, 7, 27), hasta=date(2026, 7, 31)
        )
        assert report.pedidos == 5
        assert len(pedidas) == 5
        assert report.archivados == 5
        assert report.errores == []

    async def test_va_de_lo_mas_reciente_hacia_atras(self) -> None:
        """Si la pasada se corta a medias, lo que ha entrado ya es lo que
        sirve: los plazos que hay que arreglar cuentan desde publicaciones de
        las últimas semanas."""
        _, archivo, _ = await self._correr(
            desde=date(2026, 7, 27), hasta=date(2026, 7, 31)
        )
        assert archivo.fechas == sorted(archivo.fechas, reverse=True)
        assert archivo.fechas[0] == date(2026, 7, 31)

    async def test_los_dias_sin_edicion_cuentan_como_archivados(self) -> None:
        report, archivo, _ = await self._correr(
            desde=date(2026, 8, 8), hasta=date(2026, 8, 9)
        )
        assert report.sin_edicion == 2
        assert report.con_edicion == 0
        assert all(n == 0 for _, n in archivo.guardados)

    async def test_lo_ya_archivado_no_se_vuelve_a_pedir(self) -> None:
        """Repetir el comando no puede costar peticiones a una sede pública."""
        ya = [date(2026, 7, 29), date(2026, 7, 30)]
        report, _, pedidas = await self._correr(
            desde=date(2026, 7, 27), hasta=date(2026, 7, 31), ya_archivadas=ya
        )
        assert report.saltados == 2
        assert report.pedidos == 3
        assert "20260729" not in pedidas

    async def test_un_dia_que_falla_no_tumba_la_pasada(self) -> None:
        archivo = _FakeArchive()
        malos = {"20260729"}

        async def fake_get(self, url, **kw):  # type: ignore[no-untyped-def]
            if kw["params"]["fecha"] in malos:
                raise httpx.ConnectError("sin red")
            return _respuesta(
                _html_del_dia(
                    date(
                        int(kw["params"]["fecha"][:4]),
                        int(kw["params"]["fecha"][4:6]),
                        int(kw["params"]["fecha"][6:]),
                    )
                )
            )

        with patch("httpx.AsyncClient.get", new=fake_get):
            report = await backfill_sumarios(
                archivo, desde=date(2026, 7, 27), hasta=date(2026, 7, 31), delay=0.0
            )
        assert len(report.errores) == 1
        assert report.archivados == 4
        assert not report.abortado

    async def test_a_los_cinco_fallos_seguidos_se_para(self) -> None:
        """A esas alturas lo que falla no es el día, es la sede: seguir
        pidiendo es insistir contra algo que ya ha dicho que no."""
        archivo = _FakeArchive()

        async def fake_get(self, url, **kw):  # type: ignore[no-untyped-def]
            raise httpx.ConnectError("sin red")

        with patch("httpx.AsyncClient.get", new=fake_get):
            report = await backfill_sumarios(
                archivo,
                desde=date(2026, 1, 1),
                hasta=date(2026, 7, 31),
                delay=0.0,
            )
        assert report.abortado
        assert report.pedidos == MAX_FALLOS_SEGUIDOS

    async def test_un_dia_servido_con_otra_fecha_se_anota_y_no_se_archiva(
        self,
    ) -> None:
        """La guarda del hallazgo 8 sigue puesta en el camino del backfill."""
        archivo = _FakeArchive()

        async def fake_get(self, url, **kw):  # type: ignore[no-untyped-def]
            return _respuesta(_html_del_dia(date(2026, 4, 29)))

        with patch("httpx.AsyncClient.get", new=fake_get):
            report = await backfill_sumarios(
                archivo, desde=date(2026, 7, 30), hasta=date(2026, 7, 31), delay=0.0
            )
        assert archivo.guardados == []
        assert len(report.errores) == 2

    async def test_el_tramo_de_un_solo_dia_es_un_dia(self) -> None:
        report, _, _ = await self._correr(
            desde=date(2026, 7, 31), hasta=date(2026, 7, 31)
        )
        assert report.pedidos == 1

    async def test_mide_lo_que_ha_tardado(self) -> None:
        """«Di cuántos días has traído y cuánto tardó» es parte del resultado,
        no un extra: sin eso nadie sabe si el backfill se puede repetir."""
        report, _, _ = await self._correr(
            desde=date(2026, 7, 30), hasta=date(2026, 7, 31)
        )
        assert report.segundos >= 0.0
        assert report.pedidos == 2
        assert report.archivados == report.con_edicion + report.sin_edicion


@pytest.mark.asyncio
class TestBackfillYArchivoDeVerdad:
    async def test_lo_archivado_responde_por_su_codigo_bdns(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """De punta a punta: backfill → repo → `deadline.archive`. Es la cadena
        entera de la que depende que la 900123 deje de contarse desde el alta."""
        from grant_radar.deadline.archive import DOCMArchive
        from grant_radar.storage.db import init_db
        from grant_radar.storage.repos import DOCMSumarioRepo

        db = tmp_path / "store.db"
        await init_db(db)
        repo = DOCMSumarioRepo(db)

        async def fake_get(self, url, **kw):  # type: ignore[no-untyped-def]
            p = kw["params"]["fecha"]
            return _respuesta(
                _html_del_dia(date(int(p[:4]), int(p[4:6]), int(p[6:])))
            )

        with patch("httpx.AsyncClient.get", new=fake_get):
            await backfill_sumarios(
                repo, desde=date(2026, 7, 29), hasta=date(2026, 7, 31), delay=0.0
            )

        assert await repo.fechas_archivadas() == [
            date(2026, 7, 29), date(2026, 7, 30), date(2026, 7, 31)
        ]
        encontrada = await DOCMArchive(repo).lookup(
            titulo="da igual el título cuando hay código",
            organismo="da igual",
            today=date(2026, 8, 15),
            alta_bdns=date(2026, 7, 28),
            codigo_bdns="900001",
        )
        # La primera aparición, que es desde donde cuenta el plazo.
        assert encontrada is not None and encontrada.fecha == date(2026, 7, 29)

    async def test_la_segunda_pasada_no_pide_nada(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        from grant_radar.storage.db import init_db
        from grant_radar.storage.repos import DOCMSumarioRepo

        db = tmp_path / "store.db"
        await init_db(db)
        repo = DOCMSumarioRepo(db)
        tramo = dict(desde=date(2026, 7, 29), hasta=date(2026, 7, 31), delay=0.0)

        async def fake_get(self, url, **kw):  # type: ignore[no-untyped-def]
            p = kw["params"]["fecha"]
            return _respuesta(
                _html_del_dia(date(int(p[:4]), int(p[4:6]), int(p[6:])))
            )

        with patch("httpx.AsyncClient.get", new=fake_get):
            await backfill_sumarios(repo, **tramo)
            segunda = await backfill_sumarios(
                repo, ya_archivadas=await repo.fechas_archivadas(), **tramo
            )
        assert segunda.pedidos == 0
        assert segunda.saltados == 3
