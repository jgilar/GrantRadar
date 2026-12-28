"""Tests integración de la dashboard FastAPI."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from grant_radar.api.app import build_app
from grant_radar.config.settings import Settings
from grant_radar.corpus.ingest import ingest_corpus
from grant_radar.crawler.base import Opportunity
from grant_radar.gate.schema import GateVerdict
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import (
    GateVerdictRepo,
    OpportunityRepo,
    TriageDecisionRepo,
)


@pytest.fixture(autouse=True)
def _clean_discovery_state():
    """El tracker de discovery es un singleton de proceso: sin limpiarlo, un
    test que deja una búsqueda "en curso" haría fallar a los siguientes."""
    from grant_radar.discovery_status import discovery_tracker

    discovery_tracker().reset()
    yield
    discovery_tracker().reset()


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    db = tmp_path / "test.db"
    starter_dir = tmp_path / "starters"
    starter_dir.mkdir()
    await init_db(db)

    return Settings(
        smtp_user="",
        notify_to="",
        api_token="",  # sin auth en tests
        db_path=db,
        corpus_dir=tmp_path / "corpus",
        starter_dir=starter_dir,
        log_file=tmp_path / "test.log",
        # La generación de documentos se prueba con el flag encendido: las
        # guardas de "todavía no disponible" tienen sus propios tests.
        starter_enabled=True,
        drafter_enabled=True,
    )


@pytest.fixture
async def populated_db(
    settings: Settings,
    tmp_path: Path,
    memoria_docx: Path,
    memoria_docx_cooperacion: Path,
) -> Settings:
    """DB con corpus indexado + 2 opportunities (1 matching profile, 1 no)."""
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir(exist_ok=True)
    (corpus_dir / memoria_docx.name).write_bytes(memoria_docx.read_bytes())
    (corpus_dir / memoria_docx_cooperacion.name).write_bytes(
        memoria_docx_cooperacion.read_bytes()
    )
    await ingest_corpus(corpus_dir, settings.db_path)

    repo = OpportunityRepo(settings.db_path)
    await repo.upsert(
        Opportunity(
            fingerprint="opp-match",
            source="boe",
            url="https://boe.es/test1",
            title="Convocatoria IRPF 2026 programas de interés general",
            organism="MINISTERIO DE DERECHOS SOCIALES",
            raw_text="programas interés general",
            detected_at=datetime.now(UTC),
            matches_ong_profile=True,
            profile_match_reason="Temas: infancia",
        )
    )
    await repo.upsert(
        Opportunity(
            fingerprint="opp-no-match",
            source="boe",
            url="https://boe.es/test2",
            title="Subvenciones para deporte profesional",
            organism="MINISTERIO DEL DEPORTE",
            raw_text="deporte",
            detected_at=datetime.now(UTC),
            matches_ong_profile=False,
        )
    )
    return settings


@pytest.fixture
def client(settings: Settings) -> TestClient:
    app = build_app(settings, enable_scheduler=False)
    return TestClient(app)


class TestHealth:
    def test_health_ok(self, client: TestClient, settings: Settings) -> None:
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["db"] is True
        assert body["scheduler_running"] is False

    def test_health_includes_staleness_fields(self, client: TestClient) -> None:
        response = client.get("/health")
        body = response.json()
        assert "stale" in body
        assert "last_run_age_hours" in body

    def test_health_stale_when_last_run_old(self, client: TestClient) -> None:
        from grant_radar.observability.metrics import metrics

        stale_time = datetime.now(UTC) - timedelta(hours=26)
        snap = metrics().snapshot()
        with patch("grant_radar.api.app.metrics") as mock_metrics:
            mock_snap = mock_metrics.return_value.snapshot.return_value
            mock_snap.last_run_at = stale_time
            mock_snap.started_at = snap.started_at
            response = client.get("/health")

        body = response.json()
        assert body["stale"] is True
        assert body["status"] == "degraded"
        assert body["last_run_age_hours"] >= 26.0

    def test_health_not_stale_when_fresh(self, client: TestClient) -> None:
        from grant_radar.observability.metrics import metrics

        snap = metrics().snapshot()
        fresh_time = datetime.now(UTC) - timedelta(hours=2)
        with patch("grant_radar.api.app.metrics") as mock_metrics:
            mock_snap = mock_metrics.return_value.snapshot.return_value
            mock_snap.last_run_at = fresh_time
            mock_snap.started_at = snap.started_at
            response = client.get("/health")

        body = response.json()
        assert body["stale"] is False
        assert body["status"] == "ok"
        assert body["last_run_age_hours"] < 25.0

    def test_metrics_endpoint(self, client: TestClient) -> None:
        response = client.get("/metrics")
        assert response.status_code == 200
        body = response.json()
        assert "opportunities_discovered" in body


class TestAuth:
    def test_auth_blocks_when_token_set(self, settings: Settings, tmp_path: Path) -> None:
        s2 = Settings(
            smtp_user="", notify_to="", api_token="secret-token",
            db_path=settings.db_path,
            corpus_dir=settings.corpus_dir,
            starter_dir=settings.starter_dir,
            log_file=settings.log_file,
        )
        app = build_app(s2, enable_scheduler=False)

        # Cliente nuevo en cada caso: una sesión válida persiste en cookies y
        # enmascararía los casos negativos.
        assert TestClient(app).get("/health").status_code == 200
        assert TestClient(app).get("/").status_code == 401
        assert (
            TestClient(app).get("/", headers={"X-Grant-Token": "secret-token"}).status_code
            == 200
        )
        assert (
            TestClient(app).get("/", headers={"X-Grant-Token": "wrong"}).status_code == 401
        )

    def _settings(self, settings: Settings, **overrides) -> Settings:
        base = dict(
            smtp_user="", notify_to="", api_token="secret-token",
            db_path=settings.db_path, corpus_dir=settings.corpus_dir,
            starter_dir=settings.starter_dir, log_file=settings.log_file,
        )
        base.update(overrides)
        return Settings(**base)

    def test_query_token_is_exchanged_for_a_cookie(self, settings: Settings) -> None:
        """El secreto no puede quedarse en la barra de direcciones ni en el
        historial: se canjea por cookie y se limpia de la URL."""
        c = TestClient(build_app(self._settings(settings), enable_scheduler=False))

        response = c.get("/?token=secret-token")
        assert response.status_code == 200
        assert "token=" not in str(response.url)
        # La sesión persiste sin volver a presentar el secreto.
        assert c.get("/").status_code == 200

    def test_email_pass_opens_without_typing_anything(self, settings: Settings) -> None:
        """El enlace del correo entra de un toque; caducado o falsificado, no."""
        import time

        from grant_radar.api.auth import sign_access

        app = build_app(self._settings(settings), enable_scheduler=False)
        now = int(time.time())

        vigente = sign_access("secret-token", expires_at=now + 3600)
        assert TestClient(app).get(f"/?acceso={vigente}").status_code == 200

        caducado = sign_access("secret-token", expires_at=now - 1)
        assert TestClient(app).get(f"/?acceso={caducado}").status_code == 401

        falsificado = f"{now + 3600}.{'0' * 32}"
        assert TestClient(app).get(f"/?acceso={falsificado}").status_code == 401

    def test_browser_without_session_lands_on_the_login_form(
        self, settings: Settings
    ) -> None:
        """Entrar por fuera del correo (marcador, URL a mano) debe llevar al
        formulario, no a un 401 seco."""
        c = TestClient(build_app(self._settings(settings), enable_scheduler=False))

        response = c.get("/opportunities/1", headers={"Accept": "text/html"})
        assert response.status_code == 200
        assert "Contraseña" in response.text

        assert c.post("/login", data={"password": "nope", "next": "/"}).status_code == 401
        assert c.post("/login", data={"password": "secret-token", "next": "/"}).status_code == 200
        assert c.get("/").status_code == 200

    def test_login_does_not_redirect_offsite(self, settings: Settings) -> None:
        """`next` con destino externo convertiría el login en un redirector
        abierto para phishing."""
        c = TestClient(build_app(self._settings(settings), enable_scheduler=False))
        response = c.post(
            "/login",
            data={"password": "secret-token", "next": "https://malo.example/"},
            follow_redirects=False,
        )
        assert response.headers["location"] == "/"

    def test_published_without_password_is_refused(self, settings: Settings) -> None:
        """Publicar el panel sin contraseña es un descuido, no una elección."""
        c = TestClient(
            build_app(
                self._settings(
                    settings, api_token="", dashboard_base_url="https://panel.example"
                ),
                enable_scheduler=False,
            )
        )
        assert c.get("/").status_code == 503
        # El healthcheck sigue respondiendo para no romper el contenedor.
        assert c.get("/health").status_code == 200


class TestBaseSelector:
    """M8 — selector de memoria base en el detalle de la opp."""

    def test_detail_shows_no_base_when_corpus_empty(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        # populated_db tiene 2 corpus_documents pero las opps no han pasado por
        # el orchestrator que rellena suggested_base_doc_id. Igualmente la vista
        # debe renderizarse sin error.
        # Cogemos la opp que matchea perfil
        import asyncio

        from grant_radar.storage.repos import OpportunityRepo
        repo = OpportunityRepo(populated_db.db_path)
        opps = asyncio.run(repo.list_pending(limit=10))
        assert opps, "fixture debería haber dejado opps pending"
        opp_id = opps[0].id

        response = client.get(f"/opportunities/{opp_id}")
        assert response.status_code == 200
        assert "Memoria base para el borrador" in response.text
        assert "Cambiar memoria base" in response.text

    def test_select_base_modal_lists_corpus(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        import asyncio

        from grant_radar.storage.repos import OpportunityRepo
        opps = asyncio.run(OpportunityRepo(populated_db.db_path).list_pending(limit=10))
        opp_id = opps[0].id

        response = client.get(f"/opportunities/{opp_id}/select-base")
        assert response.status_code == 200
        # Renderiza tabla con las memorias del corpus
        assert "<table" in response.text
        assert "Aplicar selección" in response.text

    def test_set_base_persists_override(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        import asyncio

        from grant_radar.corpus.fts import CorpusRepo
        from grant_radar.storage.repos import OpportunityRepo

        repo = OpportunityRepo(populated_db.db_path)
        opps = asyncio.run(repo.list_pending(limit=10))
        opp_id = opps[0].id

        all_docs = asyncio.run(CorpusRepo(populated_db.db_path).list_documents())
        target_id = all_docs[0]["id"]

        response = client.post(
            f"/opportunities/{opp_id}/set-base",
            data={"base_doc_id": str(target_id)},
            follow_redirects=False,
        )
        assert response.status_code == 303

        opp_after = asyncio.run(repo.get_by_id(opp_id))
        assert opp_after.selected_base_doc_id == target_id

    def test_set_base_clears_override_when_empty(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        import asyncio

        from grant_radar.corpus.fts import CorpusRepo
        from grant_radar.storage.repos import OpportunityRepo

        repo = OpportunityRepo(populated_db.db_path)
        opps = asyncio.run(repo.list_pending(limit=10))
        opp_id = opps[0].id
        target_id = asyncio.run(CorpusRepo(populated_db.db_path).list_documents())[0]["id"]

        # Primero ponemos override
        client.post(f"/opportunities/{opp_id}/set-base", data={"base_doc_id": str(target_id)})
        # Luego lo quitamos
        response = client.post(
            f"/opportunities/{opp_id}/set-base",
            data={"base_doc_id": ""},
            follow_redirects=False,
        )
        assert response.status_code == 303

        opp_after = asyncio.run(repo.get_by_id(opp_id))
        assert opp_after.selected_base_doc_id is None


class TestOpportunitiesList:
    def test_list_default_pending(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        response = client.get("/")
        assert response.status_code == 200
        html = response.text
        # Solo aparece la matching (pending por default)
        assert "Convocatoria IRPF" in html
        assert "deporte profesional" not in html

    def test_list_all_includes_no_match(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        response = client.get("/?filter=all")
        assert response.status_code == 200
        html = response.text
        assert "Convocatoria IRPF" in html
        assert "deporte profesional" in html

    def test_list_summary_counts(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        response = client.get("/")
        html = response.text
        # 1 pending matching profile
        assert "1 pendiente" in html


class TestOrdenarPorPlazo:
    """La lista salía siempre por fecha de detección, y solo de las 200 últimas."""

    HOY = datetime.now(UTC).date()

    async def _alta(self, settings: Settings, fp: str, dias: int | None, **extra) -> int:
        detectada = datetime.now(UTC) - timedelta(days=extra.pop("hace", 0))
        opp_id, _ = await OpportunityRepo(settings.db_path).upsert(
            Opportunity(
                fingerprint=fp, source="bdns", url=f"https://example.org/{fp}",
                title=f"Ayuda {fp}", detected_at=detectada, matches_ong_profile=True,
                deadline=None if dias is None else self.HOY + timedelta(days=dias),
                deadline_origin="desconocido" if dias is None else "registro",
                **extra,
            )
        )
        return opp_id

    @staticmethod
    def _titulos(html: str) -> list[str]:
        return re.findall(r'title="Ayuda ([^"]+)"', html)

    async def test_lo_que_antes_cierra_va_primero_y_lo_vencido_al_final(
        self, settings: Settings, client: TestClient
    ) -> None:
        # En «Descartadas», que es donde aún conviven abiertas y vencidas.
        fuera = dict(triaging_status="ignored")
        await self._alta(settings, "vencida", -40, **fuera)
        await self._alta(settings, "sin-fecha", None, **fuera)
        await self._alta(settings, "en-un-mes", 30, **fuera)
        await self._alta(settings, "pasado-manana", 2, **fuera)
        await self._alta(
            settings, "como-pronto-ayer", -1, deadline_base_estimada=True, **fuera
        )

        assert self._titulos(client.get("/?filter=discarded&order=deadline").text) == [
            "como-pronto-ayer", "pasado-manana", "en-un-mes", "sin-fecha", "vencida",
        ]

    async def test_por_defecto_sigue_por_deteccion(
        self, settings: Settings, client: TestClient
    ) -> None:
        await self._alta(settings, "vieja-que-cierra-ya", 1, hace=9)
        await self._alta(settings, "nueva", 60)
        esperado = ["nueva", "vieja-que-cierra-ya"]

        assert self._titulos(client.get("/").text) == esperado
        assert self._titulos(client.get("/?order=cualquier-cosa").text) == esperado

    async def test_pendientes_no_se_queda_en_las_200_ultimas_detectadas(
        self, settings: Settings, client: TestClient
    ) -> None:
        """La 943981 cerraba en cuatro días y no salía."""
        await self._alta(settings, "cierra-ya", 4, hace=33)
        descartado = TestEncajeColumn._verdict("x", 0.0)
        for i in range(205):
            opp_id = await self._alta(settings, f"no-encaja-{i}", None)
            await GateVerdictRepo(settings.db_path).upsert(opp_id, descartado)

        for order in ("detected", "deadline"):
            assert self._titulos(client.get(f"/?order={order}").text) == ["cierra-ya"]

    async def test_la_columna_dice_cuanto_queda_y_no_da_por_firme_un_suelo(
        self, settings: Settings, client: TestClient
    ) -> None:
        await self._alta(settings, "firme", 4)
        await self._alta(settings, "suelo", 10, deadline_base_estimada=True)
        html = client.get("/").text

        assert '<span class="small plazo-urgente">quedan 4 días</span>' in html
        assert '<span class="small plazo-proximo">como pronto</span>' in html
        assert "quedan 10 días" not in html

    async def test_cambiar_de_filtro_o_descartar_no_pierde_el_orden(
        self, settings: Settings, client: TestClient
    ) -> None:
        await self._alta(settings, "una", 5)
        html = client.get("/?order=deadline").text

        assert 'href="/?filter=all&amp;order=deadline"' in html
        assert 'value="/?filter=pending&amp;order=deadline"' in html
        assert 'href="/?filter=pending&amp;order=-deadline"' in html, "otro clic lo invierte"

    async def test_se_ordena_por_cualquier_columna_y_al_reves(
        self, settings: Settings, client: TestClient
    ) -> None:
        """Lo que no tiene dato va al final en los dos sentidos."""
        fichas = {
            "Beta": dict(organism="Zamora", encaje=0.5, estado="presented"),
            "Álamo": dict(organism="ávila", encaje=0.9, estado="ignored", is_recurrent=True),
            "«Cedro»": dict(organism=None, encaje=None, estado="pending"),
        }
        repo = OpportunityRepo(settings.db_path)
        for i, (titulo, f) in enumerate(fichas.items()):
            encaje, estado = f.pop("encaje"), f.pop("estado")
            opp_id, _ = await repo.upsert(
                Opportunity(
                    fingerprint=titulo, source="bdns", url=f"https://example.org/{i}",
                    title=titulo, detected_at=datetime.now(UTC) - timedelta(days=i),
                    matches_ong_profile=True, triaging_status=estado, **f,
                )
            )
            if encaje is not None:
                await GateVerdictRepo(settings.db_path).upsert(
                    opp_id, TestEncajeColumn._verdict("x", encaje)
                )

        def orden(order: str) -> str:
            html = client.get(f"/?filter=all&order={order}").text
            filas = html[html.index("<tbody>"):]
            return "".join(re.findall(r'title="[«]?([ÁBC])[^"]*">[^<]*</a></td>', filas))

        assert orden("title") == "ÁBC" and orden("-title") == "CBÁ"
        assert orden("organism") == "ÁBC" and orden("-organism") == "BÁC"
        assert orden("fit") == "ÁBC" and orden("-fit") == "BÁC"
        assert orden("detected") == "BÁC" and orden("-detected") == "CÁB"
        assert orden("status") == "CBÁ" and orden("-status") == "ÁBC"
        assert orden("kind") == "ÁBC" and orden("-kind") == "BCÁ"

    async def test_plazo_al_reves_deja_al_final_lo_que_no_tiene_fecha(
        self, settings: Settings, client: TestClient
    ) -> None:
        for fp, dias in (("vencida", -40), ("sin-fecha", None), ("cerca", 2), ("lejos", 90)):
            await self._alta(settings, fp, dias, triaging_status="ignored")
        assert self._titulos(client.get("/?filter=discarded&order=-deadline").text) == [
            "lejos", "cerca", "sin-fecha", "vencida",
        ]

    async def test_todas_se_ordena_entera_antes_de_cortar_en_200(
        self, settings: Settings, client: TestClient
    ) -> None:
        await self._alta(settings, "cierra-ya", 1, hace=60)
        for i in range(204):
            await self._alta(settings, f"otra-{i}", None)
        html = client.get("/?filter=all&order=deadline").text

        assert self._titulos(html)[0] == "cierra-ya"
        assert "Son 205 y se ven las 200 primeras" in html

    async def test_la_cabecera_dice_por_donde_va_el_orden(
        self, settings: Settings, client: TestClient
    ) -> None:
        await self._alta(settings, "una", 5)
        for order, sentido in (("fit", "descending"), ("-fit", "ascending")):
            html = client.get(f"/?order={order}").text
            assert re.findall(r'aria-sort="(\w+)"', html) == [sentido]


class TestDescartarPorPlazoVencido:
    async def test_sale_en_el_menu_y_se_guarda(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        assert "Plazo ya vencido" in client.get("/").text
        [opp] = await OpportunityRepo(populated_db.db_path).list_pending(limit=1)
        assert "Plazo ya vencido" in client.get(f"/opportunities/{opp.id}").text
        client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "ignored", "reason": "plazo_vencido"},
        )
        assert "Plazo ya vencido</span>" in client.get("/?filter=discarded").text


class TestVencidas:
    """Las vencidas se apartan a su filtro, con el mismo criterio que el correo."""

    _alta = TestOrdenarPorPlazo._alta
    _titulos = staticmethod(TestOrdenarPorPlazo._titulos)
    HOY = TestOrdenarPorPlazo.HOY

    async def test_solo_salen_en_su_filtro(
        self, settings: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(settings.db_path)
        for fp, dias, origen, suelo, estado in (
            ("registro", -3, "registro", False, "pending"),
            ("a-mano", -3, "humano", False, "pending"),
            ("deducida", -3, "texto", False, "pending"),
            ("como-pronto", -3, "registro_texto", True, "pending"),
            ("como-pronto-hace-mucho", -40, "registro_texto", True, "pending"),
            ("cierra-hoy", 0, "registro", False, "pending"),
            ("en-preparacion", -3, "registro", False, "preparing"),
            ("descartada", -3, "registro", False, "ignored"),
        ):
            await repo.upsert(
                Opportunity(
                    fingerprint=fp, source="bdns", url=f"https://example.org/{fp}",
                    title=f"Ayuda {fp}", detected_at=datetime.now(UTC),
                    matches_ong_profile=True, deadline=self.HOY + timedelta(days=dias),
                    deadline_origin=origen, deadline_base_estimada=suelo,
                    triaging_status=estado,
                )
            )

        def ve(filtro: str) -> set[str]:
            return set(self._titulos(client.get(f"/?filter={filtro}").text))

        vencidas = {"registro", "a-mano", "deducida", "como-pronto-hace-mucho"}
        assert ve("expired") == vencidas
        abiertas = {"como-pronto", "cierra-hoy"}
        assert ve("pending") == ve("pending_all") == abiertas
        assert ve("all") == abiertas | {"en-preparacion", "descartada"}
        assert ve("preparing") == {"en-preparacion"}
        assert ve("discarded") == {"descartada"}
        html = client.get("/").text
        assert "2 pendiente(s)" in html and "4 vencidas" in html

    async def test_a_una_fecha_aproximada_no_se_le_puede_decir_que_si(
        self, settings: Settings, client: TestClient
    ) -> None:
        """La 950589: un «Sí» la dio por cerrada el 22/01, antes de publicarse."""
        firme = await self._alta(settings, "firme", 9)
        suelo = await self._alta(settings, "suelo", 9, deadline_base_estimada=True)

        assert 'value="correcto"' in client.get(f"/opportunities/{firme}").text
        html = client.get(f"/opportunities/{suelo}").text
        assert 'value="correcto"' not in html
        assert 'value="corregido"' in html


class TestEncajeColumn:
    """Columna de encaje: el % del veredicto del gate en el listado."""

    @staticmethod
    def _verdict(item_id: str, encaje: float) -> GateVerdict:
        return GateVerdict(
            item_id=item_id,
            tipo_pagina="convocatoria_abierta",
            elegible_entidades_sin_animo_lucro=True,
            territorio_aplica=True,
            plazo_vigente=True,
            encaje_perfil=encaje,
            titulo_limpio="Convocatoria IRPF 2026",
            deadline_iso=None,
            resumen_1_linea="Programas de interés general para infancia.",
        )

    async def test_shows_the_percentage(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        await GateVerdictRepo(populated_db.db_path).upsert(
            opp.id, self._verdict(opp.fingerprint, 0.72)
        )

        html = client.get("/?filter=all").text
        assert "Encaje" in html
        assert "72%" in html

    async def test_marks_the_unevaluated_instead_of_showing_zero(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        """Sin veredicto se pinta «—», no 0%: si el gate se cayó, un 0% haría
        descartar a mano justo lo que nadie ha llegado a valorar.

        Se comprueba por el `title` del hueco y no por «0% not in html`: el CSS
        de base.html trae `width: 100%`, que contiene «0%» como subcadena.
        """
        html = client.get("/?filter=all").text
        assert "todavía no la ha valorado" in html
        # Ninguna fila trae resumen del gate porque no hay veredictos.
        assert "Programas de interés general para infancia" not in html

    async def test_renders_the_percentage_of_every_row(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        verdict_repo = GateVerdictRepo(populated_db.db_path)
        buena = await repo.get_by_fingerprint("opp-match")
        mala = await repo.get_by_fingerprint("opp-no-match")
        await verdict_repo.upsert(buena.id, self._verdict(buena.fingerprint, 0.9))
        await verdict_repo.upsert(mala.id, self._verdict(mala.fingerprint, 0.1))

        html = client.get("/?filter=all").text
        assert "90%" in html
        assert "10%" in html
        # Ya no queda ninguna sin valorar.
        assert "todavía no la ha valorado" not in html


class TestOpportunityDetail:
    async def test_detail_shows_opportunity(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None
        response = client.get(f"/opportunities/{opp.id}")
        assert response.status_code == 200
        html = response.text
        assert "Convocatoria IRPF" in html
        assert "MINISTERIO DE DERECHOS SOCIALES" in html
        # Selector de base con candidatos del corpus
        assert "Paso 1" in html or "Generar starter" in html

    async def test_detail_404_unknown(self, client: TestClient) -> None:
        response = client.get("/opportunities/9999")
        assert response.status_code == 404


class TestTriageEndpoint:
    async def test_triage_marks_preparing(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None

        response = client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "preparing"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        # Verificar persistencia
        opp2 = await repo.get_by_id(opp.id)
        assert opp2 is not None
        assert opp2.triaging_status == "preparing"

    async def test_triage_invalid_status(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None
        response = client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "invalido"},
        )
        assert response.status_code == 400

    async def test_discard_persists_reason_and_note(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None

        response = client.post(
            f"/opportunities/{opp.id}/triage",
            data={
                "status": "ignored",
                "reason": "importe_bajo",
                "note": "Solo 800 euros por entidad",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

        opp2 = await repo.get_by_id(opp.id)
        assert opp2 is not None
        assert opp2.triaging_status == "ignored"
        assert opp2.triaging_reason == "importe_bajo"
        assert opp2.triaging_note == "Solo 800 euros por entidad"

    async def test_discard_without_reason_still_goes_through(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        """Fail-open deliberado: un fallo de telemetría no puede costarle a la
        usuaria el sitio en la lista en mitad de una tanda de revisión."""
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None

        response = client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "ignored"},
            follow_redirects=False,
        )
        assert response.status_code == 303

        opp2 = await repo.get_by_id(opp.id)
        assert opp2 is not None
        assert opp2.triaging_status == "ignored"
        assert opp2.triaging_reason is None

    async def test_discard_with_unknown_reason_still_goes_through(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None

        response = client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "ignored", "reason": "no_existe_este_motivo"},
            follow_redirects=False,
        )
        assert response.status_code == 303

        opp2 = await repo.get_by_id(opp.id)
        assert opp2 is not None
        assert opp2.triaging_status == "ignored"
        assert opp2.triaging_reason is None

    async def test_restore_clears_reason(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None

        client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "ignored", "reason": "ya_conocida", "note": "de 2025"},
        )
        client.post(f"/opportunities/{opp.id}/triage", data={"status": "pending"})

        opp2 = await repo.get_by_id(opp.id)
        assert opp2 is not None
        assert opp2.triaging_status == "pending"
        assert opp2.triaging_reason is None
        assert opp2.triaging_note is None

    async def test_triage_records_a_decision(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None

        client.post(
            f"/opportunities/{opp.id}/triage",
            data={"status": "ignored", "reason": "plazo_inviable"},
        )

        decisions = await TriageDecisionRepo(populated_db.db_path).list_by_opportunity(
            opp.id
        )
        assert len(decisions) == 1
        assert decisions[0]["reason"] == "plazo_inviable"

    async def test_list_renders_reason_menu(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        html = client.get("/?filter=pending_all").text
        assert "¿Por qué la descartas?" in html
        assert 'value="importe_bajo"' in html


class TestBuildStarterEndpoint:
    async def test_outline_mode_when_no_base(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None
        response = client.post(
            f"/opportunities/{opp.id}/build-starter",
            data={
                "base_document_id": "",
                "recurrent": "0",
                "sections": ["mision", "presupuesto"],
            },
            follow_redirects=False,
        )
        # 303 redirect a /starters/{id}/download
        assert response.status_code == 303
        assert "/starters/" in response.headers["location"]

    async def test_previous_analogous_with_base(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None
        from grant_radar.corpus.fts import CorpusRepo
        docs = await CorpusRepo(populated_db.db_path).list_documents()
        base_id = docs[0]["id"]

        response = client.post(
            f"/opportunities/{opp.id}/build-starter",
            data={
                "base_document_id": str(base_id),
                "recurrent": "0",
                "sections": ["mision"],
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

        # La opp ahora debería estar en "preparing"
        opp2 = await repo.get_by_id(opp.id)
        assert opp2.triaging_status == "preparing"


class TestDiscoveryButton:
    """El botón «Buscar nuevas convocatorias» del listado."""

    @pytest.fixture
    def no_op_discovery(self):
        """Sustituye el trabajo de fondo: los tests miran el guardián y la
        vista, no quieren salir a internet."""
        with patch(
            "grant_radar.api.routes.admin._run_discovery"
        ) as mock:
            yield mock

    def test_click_launches_discovery_and_returns_to_the_same_filter(
        self, populated_db: Settings, client: TestClient, no_op_discovery
    ) -> None:
        from grant_radar.discovery_status import discovery_tracker

        response = client.post(
            "/admin/run-discovery",
            data={"redirect_to": "/?filter=all"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/?filter=all"
        assert no_op_discovery.call_count == 1
        assert discovery_tracker().snapshot().running is True

    def test_second_click_does_not_launch_a_second_search(
        self, populated_db: Settings, client: TestClient, no_op_discovery
    ) -> None:
        """Doble clic duplicaría peticiones a Tavily/BOE y el correo."""
        client.post("/admin/run-discovery", follow_redirects=False)
        response = client.post("/admin/run-discovery", follow_redirects=False)

        # Ni error crudo en el navegador ni segunda búsqueda.
        assert response.status_code == 303
        assert no_op_discovery.call_count == 1

    def test_redirect_target_cannot_leave_the_site(
        self, populated_db: Settings, client: TestClient, no_op_discovery
    ) -> None:
        """`//malo.example` empieza por «/» pero el navegador lo resuelve fuera."""
        response = client.post(
            "/admin/run-discovery",
            data={"redirect_to": "//malo.example/"},
            follow_redirects=False,
        )
        assert response.headers["location"] == "/"

    def test_list_shows_the_button_when_idle(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        html = client.get("/").text
        assert "Buscar nuevas convocatorias" in html
        # Sin búsqueda en marcha no se consulta el estado en bucle.
        assert "hx-trigger" not in html

    def test_list_shows_progress_while_searching(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        from grant_radar.discovery_status import discovery_tracker

        discovery_tracker().try_claim("manual")
        html = client.get("/").text
        assert "Buscando convocatorias" in html
        # Y se refresca solo, que es lo que hace visible el progreso.
        assert 'hx-trigger="every 5s"' in html
        assert "Buscar nuevas convocatorias" not in html

    def test_list_shows_the_result_when_finished(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        from grant_radar.discovery_status import discovery_tracker

        tracker = discovery_tracker()
        tracker.try_claim("manual")
        tracker.finish_ok(discovered=9, new_in_db=2, notifiable=2)

        html = client.get("/").text
        assert "2 nueva(s)" in html
        assert "Ver las nuevas" in html
        # El polling ha parado.
        assert "hx-trigger" not in html

    def test_list_reports_a_failed_search(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        """Antes el fallo solo iba al log: la usuaria veía la página intacta."""
        from grant_radar.discovery_status import discovery_tracker

        tracker = discovery_tracker()
        tracker.try_claim("manual")
        tracker.finish_error("tavily 429 rate limit")

        html = client.get("/").text
        assert "La última búsqueda falló" in html
        assert "tavily 429" in html
        assert "Reintentar búsqueda" in html

    def test_panel_fragment_matches_the_list(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        """Lo que htmx inyecta debe ser lo mismo que se vería recargando."""
        from grant_radar.discovery_status import discovery_tracker

        discovery_tracker().try_claim("manual")
        fragment = client.get("/admin/discovery-panel?filter=all").text
        assert 'id="discovery-panel"' in fragment
        assert "Buscando convocatorias" in fragment
        assert "filter=all" in fragment

    def test_status_endpoint_reports_the_run(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        from grant_radar.discovery_status import discovery_tracker

        tracker = discovery_tracker()
        tracker.try_claim("scheduled")
        tracker.finish_ok(discovered=4, new_in_db=1, notifiable=1)

        body = client.get("/admin/discovery-status").json()
        assert body["running"] is False
        assert body["trigger"] == "scheduled"
        assert body["new_in_db"] == 1
        assert body["finished_at"] is not None

    async def test_background_run_records_the_outcome(
        self, settings: Settings
    ) -> None:
        """El resultado de `run_once` tiene que llegar al panel, no solo al log."""
        from grant_radar.api.routes.admin import _run_discovery
        from grant_radar.discovery_status import discovery_tracker
        from grant_radar.orchestrator import RunResult

        tracker = discovery_tracker()
        tracker.try_claim("manual")

        result = RunResult(
            discovered=7, matching_profile=3, new_in_db=2,
            notification_sent=True, notifiable=3,
        )
        with patch(
            "grant_radar.orchestrator.run_once", return_value=result
        ) as mock_run:
            await _run_discovery(settings)

        assert mock_run.await_count == 1
        snap = tracker.snapshot()
        assert snap.running is False
        assert (snap.discovered, snap.new_in_db, snap.notifiable) == (7, 2, 3)

    async def test_background_run_records_a_crash(self, settings: Settings) -> None:
        from grant_radar.api.routes.admin import _run_discovery
        from grant_radar.discovery_status import discovery_tracker

        tracker = discovery_tracker()
        tracker.try_claim("manual")

        with patch(
            "grant_radar.orchestrator.run_once",
            side_effect=RuntimeError("BOE 503"),
        ):
            await _run_discovery(settings)

        snap = tracker.snapshot()
        assert snap.running is False
        assert "BOE 503" in (snap.error or "")


class TestFeatureGates:
    """Con la generación de documentos apagada el panel lo dice y las rutas
    que producen documentos se cierran."""

    @pytest.fixture
    def features_off(self, populated_db: Settings) -> Settings:
        return Settings(
            smtp_user="", notify_to="", api_token="",
            db_path=populated_db.db_path,
            corpus_dir=populated_db.corpus_dir,
            starter_dir=populated_db.starter_dir,
            log_file=populated_db.log_file,
            starter_enabled=False,
            drafter_enabled=False,
        )

    @pytest.fixture
    def client_off(self, features_off: Settings) -> TestClient:
        return TestClient(build_app(features_off, enable_scheduler=False))

    async def test_detail_announces_the_feature_is_not_ready(
        self, features_off: Settings, client_off: TestClient
    ) -> None:
        repo = OpportunityRepo(features_off.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        html = client_off.get(f"/opportunities/{opp.id}").text

        assert "todavía no disponible" in html
        # Ningún botón que prometa lo que no hay.
        assert "Generar starter doc" not in html
        assert "Generar borrador" not in html
        assert "Memoria base para el borrador" not in html
        # Lo que sí funciona sigue ahí.
        assert "Preparar solicitud" in html
        assert "Descartar" in html

    async def test_build_starter_is_refused(
        self, features_off: Settings, client_off: TestClient
    ) -> None:
        """Ocultar el botón no basta: un formulario reenviado no debe generar."""
        repo = OpportunityRepo(features_off.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        response = client_off.post(
            f"/opportunities/{opp.id}/build-starter",
            data={"base_document_id": "", "recurrent": "0", "sections": ["mision"]},
        )
        assert response.status_code == 503

    async def test_draft_is_refused(
        self, features_off: Settings, client_off: TestClient
    ) -> None:
        repo = OpportunityRepo(features_off.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        response = client_off.post(f"/opportunities/{opp.id}/draft")
        assert response.status_code == 503

    def test_search_button_still_works(self, client_off: TestClient) -> None:
        """Los flags apagan la generación de documentos, no la búsqueda."""
        html = client_off.get("/").text
        assert "Buscar nuevas convocatorias" in html


class TestStarterDownload:
    async def test_download_returns_docx(
        self, populated_db: Settings, client: TestClient
    ) -> None:
        # Genera un starter primero
        repo = OpportunityRepo(populated_db.db_path)
        opp = await repo.get_by_fingerprint("opp-match")
        assert opp is not None
        response = client.post(
            f"/opportunities/{opp.id}/build-starter",
            data={"base_document_id": "", "recurrent": "0", "sections": ["mision"]},
            follow_redirects=False,
        )
        assert response.status_code == 303
        download_url = response.headers["location"]
        download_response = client.get(download_url)
        assert download_response.status_code == 200
        # Content-type docx
        ct = download_response.headers["content-type"]
        assert "wordprocessingml" in ct


class TestDeadlineFeedback:
    """El botón «¿estaba bien el plazo?» del panel."""

    @staticmethod
    async def _seed(settings: Settings, **kwargs) -> int:
        from datetime import date as date_cls

        base = {
            "fingerprint": "opp-plazo",
            "source": "bdns",
            "url": "https://example.org/c/1",
            "title": "Ayudas a entidades sociales",
            "detected_at": datetime.now(UTC),
            "deadline": date_cls(2026, 9, 30),
            "deadline_origin": "derivado",
            "deadline_confidence": 0.6,
            "deadline_evidence": "quince días hábiles desde la publicación",
        }
        base.update(kwargs)
        opp_id, _ = await OpportunityRepo(settings.db_path).upsert(Opportunity(**base))
        return opp_id

    async def test_correcto_promueve_a_humano(
        self, client: TestClient, settings: Settings
    ) -> None:
        from datetime import date as date_cls

        opp_id = await self._seed(settings)
        response = client.post(
            f"/opportunities/{opp_id}/deadline-feedback",
            data={"veredicto": "correcto"},
            follow_redirects=False,
        )
        assert response.status_code == 303

        stored = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert stored is not None
        assert stored.deadline_origin == "humano"
        assert stored.deadline == date_cls(2026, 9, 30)

    async def test_corregido_escribe_la_fecha_nueva(
        self, client: TestClient, settings: Settings
    ) -> None:
        from datetime import date as date_cls

        opp_id = await self._seed(settings)
        client.post(
            f"/opportunities/{opp_id}/deadline-feedback",
            data={"veredicto": "corregido", "fecha_real": "2026-10-15"},
            follow_redirects=False,
        )
        stored = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert stored is not None
        assert stored.deadline == date_cls(2026, 10, 15)
        assert stored.deadline_origin == "humano"

    async def test_incorrecto_sin_fecha_no_borra_el_plazo(
        self, client: TestClient, settings: Settings
    ) -> None:
        """Perder el dato no arregla nada: el correo ya lo enseña con su cita
        para que se pueda juzgar."""
        from datetime import date as date_cls

        opp_id = await self._seed(settings)
        client.post(
            f"/opportunities/{opp_id}/deadline-feedback",
            data={"veredicto": "incorrecto"},
            follow_redirects=False,
        )
        stored = await OpportunityRepo(settings.db_path).get_by_id(opp_id)
        assert stored is not None
        assert stored.deadline == date_cls(2026, 9, 30)
        assert stored.deadline_origin == "derivado"

    async def test_registra_el_origen_juzgado(
        self, client: TestClient, settings: Settings
    ) -> None:
        """La telemetría guarda lo que la persona vio, no lo que quedó."""
        from grant_radar.storage.repos import DeadlineFeedbackRepo

        opp_id = await self._seed(settings)
        client.post(
            f"/opportunities/{opp_id}/deadline-feedback",
            data={"veredicto": "correcto"},
            follow_redirects=False,
        )
        rows = await DeadlineFeedbackRepo(settings.db_path).list_for_opportunity(opp_id)
        assert len(rows) == 1
        assert rows[0]["origen_juzgado"] == "derivado"
        assert rows[0]["veredicto"] == "correcto"

    async def test_veredicto_desconocido_no_escribe(
        self, client: TestClient, settings: Settings
    ) -> None:
        from grant_radar.storage.repos import DeadlineFeedbackRepo

        opp_id = await self._seed(settings)
        response = client.post(
            f"/opportunities/{opp_id}/deadline-feedback",
            data={"veredicto": "quizá"},
            follow_redirects=False,
        )
        assert response.status_code == 400
        assert not await DeadlineFeedbackRepo(
            settings.db_path
        ).list_for_opportunity(opp_id)

    async def test_fecha_invalida_da_400(
        self, client: TestClient, settings: Settings
    ) -> None:
        opp_id = await self._seed(settings)
        response = client.post(
            f"/opportunities/{opp_id}/deadline-feedback",
            data={"veredicto": "corregido", "fecha_real": "32/13/2026"},
            follow_redirects=False,
        )
        assert response.status_code == 400

    async def test_el_formulario_aparece_tambien_sin_plazo(
        self, client: TestClient, settings: Settings
    ) -> None:
        """Es la vía manual para arreglar las que llegan sin fecha, que eran 24
        de las 28 del aviso que motivó todo esto."""
        opp_id = await self._seed(
            settings, deadline=None, deadline_origin="desconocido",
            deadline_confidence=None, deadline_evidence=None,
        )
        body = client.get(f"/opportunities/{opp_id}").text
        assert "deadline-feedback" in body
        assert "¿Sabes la fecha límite?" in body

    async def test_el_detalle_marca_lo_deducido(
        self, client: TestClient, settings: Settings
    ) -> None:
        opp_id = await self._seed(settings)
        body = client.get(f"/opportunities/{opp_id}").text
        assert "Estimada a partir del plazo publicado" in body
        assert "quince días hábiles desde la publicación" in body
