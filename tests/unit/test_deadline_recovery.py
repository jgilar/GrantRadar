"""Lo que impedía que la fase 4.5 llegara a escribir un plazo.

En la última pasada real (11-ago-2026) salieron 19 plazos: 3 del registro y 16
desconocidos. Las vías `texto`, `derivado` y `llm` no habían escrito nunca ni una
fila en toda la historia de la base. Cada clase de aquí protege una de las
razones por las que eso pasaba.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import llm, resolver
from grant_radar.deadline.model import UNKNOWN, ResolvedDeadline
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo

TODAY = date(2026, 8, 11)

# Redacción mayoritaria de lo autonómico, y la familia por la que existe el
# módulo entero.
EVIDENCIA_RELATIVA = (
    "El plazo de presentación de solicitudes será de quince días hábiles a "
    "contar desde el día siguiente al de la publicación del extracto en el DOCM."
)


def _opp(**kwargs: object) -> Opportunity:
    base: dict[str, object] = {
        "fingerprint": "fp1",
        "source": "bdns",
        "url": "https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/999",
        "title": "Ayudas a entidades sociales",
        "detected_at": datetime(2026, 8, 10, tzinfo=UTC),
    }
    base.update(kwargs)
    return Opportunity(**base)  # type: ignore[arg-type]


def _respuesta(evidencia: str, *, fecha_limite: str | None = None) -> str:
    """Respuesta del modelo tal y como la manda: cita + su propia fecha.

    Esa `fecha_limite` se descarta SIEMPRE — es la garantía que sostiene el
    módulo — y se pide solo para poder medir su acierto en los logs.
    """
    fecha = f'"{fecha_limite}"' if fecha_limite else "null"
    return (
        f'{{"modo": "relativa", "evidencia": "{evidencia}", '
        f'"fecha_limite": {fecha}, '
        '"plazo_relativo": {"cantidad": 15, "unidad": "dias_habiles"}}'
    )


class _FakeProvider:
    model = "fake"


class _FakeCascade:
    """Devuelve una cita literal del texto, que es todo lo que se le pide."""

    def __init__(self, evidencia: str) -> None:
        self._evidencia = evidencia
        self.calls = 0

    async def complete(self, **_: Any) -> tuple[str, _FakeProvider]:
        self.calls += 1
        return _respuesta(self._evidencia), _FakeProvider()


class TestB2LaBaseEstimadaLlegaAlModelo:
    """`fecha_base=... if not base.estimada else None` desactivaba la vía entera.

    Ese `None` llega a `llm.parse_response` como `base`, y la guarda G2 re-deriva
    la cita con `rules`, que para un plazo relativo devuelve UNKNOWN
    incondicionalmente sin fecha base. Es decir: todo plazo relativo que el
    modelo localizara BIEN se tiraba. Explica las 8 llamadas → 0 resultados.
    """

    def test_sin_base_un_relativo_bien_localizado_se_tira(self) -> None:
        """El comportamiento de antes, para que se vea qué se estaba perdiendo."""
        resuelto = llm.parse_response(
            _respuesta(EVIDENCIA_RELATIVA),
            excerpt=EVIDENCIA_RELATIVA,
            base=None,
            today=TODAY,
        )
        assert resuelto is UNKNOWN

    def test_con_base_estimada_si_resuelve_y_baja_la_confianza(self) -> None:
        resuelto = llm.parse_response(
            _respuesta(EVIDENCIA_RELATIVA),
            excerpt=EVIDENCIA_RELATIVA,
            base=date(2026, 8, 12),
            today=TODAY,
            base_estimada=True,
        )
        assert resuelto.fecha == date(2026, 9, 2)
        assert resuelto.origen == "llm"
        # La penalización por base estimada (0.6) ya existía y está pensada
        # justo para esto: la fecha sale, pero abajo del todo de la escala.
        assert resuelto.confianza < 0.5

    def test_la_fecha_del_modelo_se_sigue_descartando(self) -> None:
        """La garantía que sostiene el módulo: el modelo localiza, no afirma.

        Manda `fecha_limite` en 2026-01-01 y la respuesta sale con la que
        calcula `rules` sobre la cita.
        """
        resuelto = llm.parse_response(
            _respuesta(EVIDENCIA_RELATIVA, fecha_limite="2026-01-01"),
            excerpt=EVIDENCIA_RELATIVA,
            base=date(2026, 8, 12),
            today=TODAY,
            base_estimada=True,
        )
        assert resuelto.fecha == date(2026, 9, 2)

    async def test_resolve_online_pasa_la_base_aunque_sea_estimada(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """De punta a punta con el ancla estimada: el alta en el registro BDNS.

        El ancla es el alta y no la detección a propósito. El alta es una fecha
        REAL —y por el art. 20.8 de la Ley 38/2003, un suelo de la publicación—;
        la detección es el día en que lo vimos nosotros, y desde la auditoría de
        agosto de 2026 ya no ancla nada (ver `TestSinAnclaNoHayPlazoRelativo`).
        Lo que protege esta clase no cambia: estimada NO significa ausente, y
        una base estimada tiene que seguir llegando al modelo.
        """
        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")
        texto = "Bases de la convocatoria. " * 20 + EVIDENCIA_RELATIVA

        async def _texto(*_: object, **__: object) -> list[tuple[str, str | None]]:
            return [(texto, "https://docm.jccm.es/x.pdf")]

        monkeypatch.setattr(resolver, "_document_text", _texto)
        cascade = _FakeCascade(EVIDENCIA_RELATIVA)

        resuelto = await resolver.resolve_online(
            _opp(id=1, source="tavily:x", registry={"fecha_recepcion": "2026-08-10"}),
            today=TODAY,
            client=None,  # type: ignore[arg-type]
            db_path=settings.db_path,
            convocatorias_dir=settings.convocatorias_dir,
            cascade=cascade,  # type: ignore[arg-type]
        )
        # El catálogo determinista lo resuelve él solo sobre el texto completo,
        # que es lo ideal; el modelo es el respaldo. Lo que NO puede pasar es
        # que se quede en desconocido teniendo el plazo delante, que es lo que
        # pasaba: quince hábiles desde el alta (10-ago) son el 31-ago.
        assert resuelto.is_known
        assert resuelto.fecha == date(2026, 8, 31)
        assert resuelto.origen == "derivado"
        assert "estimado" in resuelto.evidencia
        # Y la fuente que se guarda es una URL, no una ruta del contenedor.
        assert resuelto.fuente_url == "https://docm.jccm.es/x.pdf"


class TestSinAnclaNoHayPlazoRelativo:
    """Hallazgo 7 de la auditoría del 12-13 de agosto de 2026.

    `base_date_for` caía a `detected_at` cuando no había ni `fecha_inicio`, ni
    anuncio, ni cabecera, ni `fecha_recepcion` — el caso de toda fuente que no
    sea BDNS. Un «20 días naturales desde la publicación» se convertía en «hoy +
    20», que es una fecha que no ha fijado nadie, presentada en el correo al
    lado de fechas oficiales. Afectó a cuatro convocatorias del barrido, tres de
    ellas ya enviadas, y dos venían de cláusulas de documentos de 2012 y 2024
    que llevaban años cerradas.

    ESTO BAJA LA COBERTURA DE PLAZOS y es lo correcto: una fecha inventada es
    peor que ninguna fecha, porque la usuaria se fía.
    """

    RELATIVO = (
        "Las solicitudes se presentarán en el plazo de 20 días naturales a "
        "partir de la publicación del extracto en el BOE."
    )

    def test_un_relativo_sin_ancla_se_queda_en_desconocido(self) -> None:
        opp = _opp(source="tavily:x", raw_text=self.RELATIVO)
        assert resolver.resolve_offline(opp, today=TODAY) is UNKNOWN

    def test_una_fecha_explicita_no_necesita_ancla_y_no_se_toca(self) -> None:
        """La regresión que hay que vigilar: esto no usa base, no puede caer."""
        opp = _opp(
            source="tavily:x",
            raw_text="El plazo de presentación finaliza el 30 de septiembre de 2026.",
        )
        resuelto = resolver.resolve_offline(opp, today=TODAY)
        assert resuelto.fecha == date(2026, 9, 30)
        assert resuelto.origen == "texto"

    def test_el_alta_en_bdns_sigue_anclando(self) -> None:
        """Solo se ha quitado la detección: una fecha real, aunque sea un suelo
        aproximado, sigue sirviendo de ancla."""
        opp = _opp(
            registry={"fecha_recepcion": "2026-08-10"}, raw_text=self.RELATIVO
        )
        resuelto = resolver.resolve_offline(opp, today=TODAY)
        # Ancla el 10-ago (día 1 el 11), 20 naturales caen en domingo 30 y el
        # art. 30.5 de la Ley 39/2015 los corre al lunes siguiente.
        assert resuelto.fecha == date(2026, 8, 31)
        assert resuelto.origen == "derivado"


class TestB3LaCacheCaduca:
    """Bastaba UNA fila para devolver el mismo documento para siempre.

    En producción dejó siete convocatorias congeladas con las BASES
    REGULADORAS —que por diseño remiten a la convocatoria para el plazo—, así
    que los arreglos de `urljoin` y de los magic bytes no las desatascaban:
    nunca se volvía a bajar nada.
    """

    AYER = datetime(2026, 8, 10, tzinfo=UTC)
    HACE_MUCHO = datetime(2026, 8, 10, tzinfo=UTC) - timedelta(days=60)

    def test_un_documento_que_dio_plazo_no_se_reintenta(self) -> None:
        opp = _opp(deadline=date(2026, 9, 1), deadline_origin="texto")
        assert not resolver._cache_is_exhausted(
            opp, self.HACE_MUCHO, now=datetime(2026, 8, 11, tzinfo=UTC)
        )

    def test_un_documento_viejo_que_no_dio_nada_se_reintenta(self) -> None:
        opp = _opp(deadline_origin="desconocido")
        assert resolver._cache_is_exhausted(
            opp, self.HACE_MUCHO, now=datetime(2026, 8, 11, tzinfo=UTC)
        )

    def test_un_documento_reciente_que_no_dio_nada_espera(self) -> None:
        """No se machaca a la sede en cada pasada por una que quizá no tiene
        plazo publicado todavía."""
        opp = _opp(deadline_origin="desconocido")
        assert not resolver._cache_is_exhausted(
            opp, self.AYER, now=datetime(2026, 8, 11, tzinfo=UTC)
        )

    def test_un_plazo_solo_del_modelo_cuenta_como_no_resuelto(self) -> None:
        """`llm` es el rango más bajo: merece la pena buscar algo mejor."""
        opp = _opp(deadline=date(2026, 9, 1), deadline_origin="llm")
        assert resolver._cache_is_exhausted(
            opp, self.HACE_MUCHO, now=datetime(2026, 8, 11, tzinfo=UTC)
        )

    def test_sin_fecha_de_descarga_se_reintenta(self) -> None:
        opp = _opp(deadline_origin="desconocido")
        assert resolver._cache_is_exhausted(
            opp, None, now=datetime(2026, 8, 11, tzinfo=UTC)
        )

    async def test_al_reintentar_se_salta_la_url_ya_probada(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reintentar con la misma URL sería repetir la descarga, no un reintento."""
        from grant_radar.crawler import extractor as extractor_mod

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")
        await init_db(settings.db_path)
        opp = _opp(
            id=1,
            deadline_origin="desconocido",
            registry={
                "documentos": [{"url": "https://sede.example/convocatoria.pdf"}],
                "bases_url": "https://sede.example/bases-2023.pdf",
            },
        )

        vieja = "https://sede.example/bases-2023.pdf"
        capturado: dict[str, Any] = {}

        class _CachedDoc:
            pdf_id = 1
            file_path = Path("/data/convocatorias/abc.pdf")
            text = "x" * 5000
            source_url = vieja
            downloaded_at = self.HACE_MUCHO

        async def _cached(*_: object, **__: object) -> list[object]:
            return [_CachedDoc()]

        async def _extract(*_: object, **kwargs: object) -> object:
            capturado.update(kwargs)
            return extractor_mod.ExtractionResult(
                pdf_id=2,
                pdf_path=Path("/data/convocatorias/def.pdf"),
                extracted_text="y" * 5000,
                deadline=None,
                amount_eur=None,
                eligible_lines=[],
                source_url="https://sede.example/convocatoria.pdf",
            )

        monkeypatch.setattr(extractor_mod, "get_convocatoria_documents", _cached)
        monkeypatch.setattr(extractor_mod, "extract_convocatoria_pdf", _extract)

        documentos = await resolver._document_text(
            opp,
            db_path=settings.db_path,
            convocatorias_dir=settings.convocatorias_dir,
            client=None,  # type: ignore[arg-type]
            stats=resolver.DeadlineStats(),
            now=datetime(2026, 8, 11, tzinfo=UTC),
        )
        assert capturado["skip_if_already_downloaded"] is False
        assert capturado["skip_urls"] == [vieja]
        # El recién bajado va primero, pero el cacheado NO se pierde: un
        # reintento solo puede sumar.
        assert documentos[0] == ("y" * 5000, "https://sede.example/convocatoria.pdf")
        assert ("x" * 5000, vieja) in documentos


class TestA6LaFuenteEsUnaUrl:
    """`str(result.pdf_path)` es `/data/convocatorias/<sha256>.pdf`.

    Viajaba hasta `opp.deadline_source_url` y el correo lo pintaba como enlace
    «documento de origen», justo debajo de la cita que justifica la fecha — es
    decir, exactamente donde ella iría a comprobarla.
    """

    async def test_de_la_descarga_sale_la_url_publica(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from grant_radar.crawler import extractor as extractor_mod

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")

        async def _sin_cache(*_: object, **__: object) -> list[object]:
            return []

        async def _extract(*_: object, **__: object) -> object:
            return extractor_mod.ExtractionResult(
                pdf_id=1,
                pdf_path=Path("/data/convocatorias/abc.pdf"),
                extracted_text="z" * 5000,
                deadline=None,
                amount_eur=None,
                eligible_lines=[],
                source_url="https://docm.jccm.es/docm/descargarArchivo.do?ruta=x.pdf",
            )

        monkeypatch.setattr(extractor_mod, "get_convocatoria_documents", _sin_cache)
        monkeypatch.setattr(extractor_mod, "extract_convocatoria_pdf", _extract)

        documentos = await resolver._document_text(
            _opp(id=1, registry={"bases_url": "https://x/y.pdf"}),
            db_path=settings.db_path,
            convocatorias_dir=settings.convocatorias_dir,
            client=None,  # type: ignore[arg-type]
            stats=resolver.DeadlineStats(),
        )
        url = documentos[0][1]
        assert url is not None
        assert url.startswith("https://")
        assert "/data/convocatorias" not in url

    async def test_de_la_cache_tambien_sale_la_url_publica(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """En la rama de caché se devolvía `opp.deadline_source_url`, que es None
        justo en el caso que interesa: el de la que todavía no tiene plazo."""
        from grant_radar.crawler import extractor as extractor_mod

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")

        class _CachedDoc:
            pdf_id = 1
            file_path = Path("/data/convocatorias/abc.pdf")
            text = "z" * 5000
            source_url = "https://www.boe.es/boe/dias/2026/08/05/x.pdf"
            downloaded_at = datetime(2026, 8, 11, tzinfo=UTC)

        async def _cached(*_: object, **__: object) -> list[object]:
            return [_CachedDoc()]

        monkeypatch.setattr(extractor_mod, "get_convocatoria_documents", _cached)

        documentos = await resolver._document_text(
            _opp(id=1, deadline_source_url=None, deadline_origin="desconocido"),
            db_path=settings.db_path,
            convocatorias_dir=settings.convocatorias_dir,
            client=None,  # type: ignore[arg-type]
            stats=resolver.DeadlineStats(),
            now=datetime(2026, 8, 11, tzinfo=UTC),
        )
        assert documentos[0][1] == "https://www.boe.es/boe/dias/2026/08/05/x.pdf"


class TestB4ElTimeoutNoTiraLoYaResuelto:
    """`resolve_deadlines` acumulaba en una local y solo devolvía al final.

    Al saltar el `asyncio.timeout` de 120 s, el `except` devolvía estadísticas
    vacías y se perdía el plazo de TODO el lote, incluidas las convocatorias que
    ya estaban resueltas.
    """

    async def test_lo_resuelto_antes_del_corte_sobrevive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")

        async def _lento(opp: Opportunity, **kwargs: object) -> ResolvedDeadline:
            if opp.fingerprint == "lenta":
                await asyncio.sleep(30)
            return ResolvedDeadline(date(2026, 9, 1), "registro", 1.0)

        monkeypatch.setattr(resolver, "resolve_online", _lento)

        resueltos: dict[str, ResolvedDeadline] = {}
        stats = resolver.DeadlineStats()
        opps = [
            _opp(fingerprint="rapida1"),
            _opp(fingerprint="rapida2"),
            _opp(fingerprint="lenta"),
            _opp(fingerprint="nunca"),
        ]
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                await resolver.resolve_deadlines(
                    opps,
                    settings=settings,
                    today=TODAY,
                    cascade=None,
                    sink=resueltos,
                    stats=stats,
                )

        assert set(resueltos) == {"rapida1", "rapida2"}
        assert stats.total == 2

    async def test_el_orchestrator_persiste_lo_parcial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """El arreglo no vale de nada si el orquestador sigue tirándolo."""
        from grant_radar import orchestrator

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")
        await init_db(settings.db_path)
        repo = OpportunityRepo(settings.db_path)

        resuelta = _opp(fingerprint="resuelta", source="tavily:x")
        colgada = _opp(fingerprint="colgada", source="tavily:x")
        for opp in (resuelta, colgada):
            opp.id, _ = await repo.upsert(opp)

        async def _resolver_lento(
            opportunities: Any, **kwargs: Any
        ) -> tuple[dict[str, ResolvedDeadline], Any]:
            sink = kwargs["sink"]
            sink["resuelta"] = ResolvedDeadline(date(2026, 9, 1), "registro", 1.0)
            kwargs["stats"].count(sink["resuelta"])
            await asyncio.sleep(30)
            return sink, kwargs["stats"]

        monkeypatch.setattr(orchestrator, "resolve_deadlines", _resolver_lento)
        monkeypatch.setattr(orchestrator, "PHASE_TIMEOUT_SECONDS", 0.2)

        stats = await orchestrator._resolve_deadlines(
            settings,
            [resuelta, colgada],
            verdicts={},
            today=TODAY,
            repo=repo,
            persist=True,
        )

        assert resuelta.deadline == date(2026, 9, 1)
        assert colgada.deadline is None
        assert stats.total == 1
        persistida = await repo.get_by_id(resuelta.id)  # type: ignore[arg-type]
        assert persistida is not None and persistida.deadline == date(2026, 9, 1)


class TestB5ElEspaciadoSoloAntesDeLlamar:
    """Bastaba una llamada al modelo para que los items siguientes durmieran.

    Con 19 items y 4 segundos, hasta 72 de los 120 del presupuesto de fase se
    iban en sleeps puros, sin volver a llamar a nadie.
    """

    async def test_el_pacer_no_espera_la_primera_vez(self) -> None:
        pacer = resolver._Pacer(10.0)
        async with asyncio.timeout(1.0):
            await pacer.wait()

    async def test_el_pacer_espacia_la_segunda(self) -> None:
        pacer = resolver._Pacer(5.0)
        await pacer.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                await pacer.wait()

    async def test_hosts_distintos_no_se_esperan_entre_si(self) -> None:
        """La cortesía es por sede, no una cola global."""
        pacer = resolver._Pacer(5.0)
        async with asyncio.timeout(1.0):
            await pacer.wait_for_url("https://docm.jccm.es/a.pdf")
            await pacer.wait_for_url("https://www.boe.es/b.pdf")
            await pacer.wait_for_url("https://sede.dipucr.es/c.pdf")

    async def test_un_lote_sin_llamadas_al_modelo_no_duerme(
        self, tmp_path: Path
    ) -> None:
        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")
        opps = [
            _opp(fingerprint=f"fp{i}", registry={"fecha_fin": "2026-09-01"})
            for i in range(6)
        ]
        async with asyncio.timeout(2.0):
            _, stats = await resolver.resolve_deadlines(
                opps, settings=settings, today=TODAY, cascade=None
            )
        assert stats.total == 6
        assert stats.llm_requests == 0


class TestUnDocumentoPeorNoTapaAlBueno:
    """El reintento insertaba una fila nueva y `ORDER BY id DESC LIMIT 1` hacía
    que el documento nuevo tapase al viejo PARA SIEMPRE.

    Pasó en producción: una pasada de `--force` bajó documentos distintos para
    cuatro convocatorias, el catálogo no encontró el plazo en los nuevos, y las
    cuatro se quedaron sin fecha teniendo cacheado el documento que la decía.
    """

    async def test_se_prueban_todos_los_cacheados(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from grant_radar.crawler import extractor as extractor_mod

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")

        class _Nuevo:
            """El que bajó el reintento: largo pero sin plazo."""

            pdf_id = 2
            file_path = Path("/data/convocatorias/nuevo.pdf")
            text = "Anexo de tablas presupuestarias. " * 200
            source_url = "https://sede.example/anexo.pdf"
            downloaded_at = datetime(2026, 8, 11, tzinfo=UTC)

        class _Viejo:
            """El bueno: el que sí trae la fecha."""

            pdf_id = 1
            file_path = Path("/data/convocatorias/viejo.pdf")
            text = (
                "Convocatoria. " * 50
                + "El plazo de presentación de solicitudes finalizará "
                "el 30 de septiembre de 2026."
            )
            source_url = "https://sede.example/convocatoria.pdf"
            downloaded_at = datetime(2026, 8, 11, tzinfo=UTC)

        async def _cacheados(*_: object, **__: object) -> list[object]:
            # Orden real de la consulta: el más nuevo primero.
            return [_Nuevo(), _Viejo()]

        monkeypatch.setattr(extractor_mod, "get_convocatoria_documents", _cacheados)

        resuelto = await resolver.resolve_online(
            _opp(id=1, deadline_origin="registro"),
            today=TODAY,
            client=None,  # type: ignore[arg-type]
            db_path=settings.db_path,
            convocatorias_dir=settings.convocatorias_dir,
        )
        assert resuelto.fecha == date(2026, 9, 30)
        assert resuelto.fuente_url == "https://sede.example/convocatoria.pdf"

    async def test_un_reintento_fallido_no_borra_lo_que_ya_habia(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Si la sede no responde, los cacheados siguen valiendo."""
        from grant_radar.crawler import extractor as extractor_mod

        settings = Settings(db_path=tmp_path / "db.sqlite", api_token="x")

        class _Cacheado:
            pdf_id = 1
            file_path = Path("/data/convocatorias/abc.pdf")
            text = "z" * 5000
            source_url = "https://sede.example/convocatoria.pdf"
            downloaded_at = datetime(2020, 1, 1, tzinfo=UTC)  # caducado

        async def _cacheados(*_: object, **__: object) -> list[object]:
            return [_Cacheado()]

        async def _extract_falla(*_: object, **__: object) -> object:
            return extractor_mod.ExtractionResult(
                pdf_id=None, pdf_path=None, extracted_text="",
                deadline=None, amount_eur=None, eligible_lines=[],
                error="fallo descarga PDF: timeout",
            )

        monkeypatch.setattr(extractor_mod, "get_convocatoria_documents", _cacheados)
        monkeypatch.setattr(extractor_mod, "extract_convocatoria_pdf", _extract_falla)

        documentos = await resolver._document_text(
            _opp(id=1, deadline_origin="desconocido"),
            db_path=settings.db_path,
            convocatorias_dir=settings.convocatorias_dir,
            client=None,  # type: ignore[arg-type]
            stats=resolver.DeadlineStats(),
            now=datetime(2026, 8, 11, tzinfo=UTC),
        )
        assert documentos == [("z" * 5000, "https://sede.example/convocatoria.pdf")]
