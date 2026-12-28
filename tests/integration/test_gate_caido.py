"""Una noche con los modelos caídos, el reintento de las 07:00 y la noche siguiente.

Lo que quedaba sin evaluar se perdía: el rastreador salta lo ya visto y nadie lo
volvía a mirar. Lo de BDNS se guardaba con un veredicto inventado, y el correo
avisaba de fallo aunque estuviera todo evaluado.

Corre el orquestador de verdad contra una base temporal. Son falsos los
rastreadores, el modelo, las descargas y el envío del correo.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.header import decode_header, make_header
from functools import partial
from pathlib import Path

import pytest

from grant_radar import orchestrator
from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import refresh, resolver
from grant_radar.discovery_status import discovery_tracker
from grant_radar.enrichment.base import ProviderError
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.notifier.smtp import SendResult, SMTPNotifier
from grant_radar.scheduler import jobs
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo

HOY = datetime.now(UTC).date()


def _opp(fp: str, source: str = "docm", **extra) -> Opportunity:
    return Opportunity(
        fingerprint=fp, source=source, url=f"https://www.infosubvenciones.es/{fp}",
        title=f"Subvenciones para la inclusión social y la discapacidad {fp}",
        detected_at=datetime.now(UTC),
        registry={"elegible_determinista": True} if source == "bdns" else {},
        **extra,
    )


class Modelo:
    """Contesta con el encaje que se le diga, o se cae a partir de una petición."""

    name, model = "stub", "modelo"

    def __init__(self) -> None:
        self.encaje: dict[str, float] = {}
        self.preguntado: list[list[str]] = []
        self.cae: Callable[[int], bool] = lambda _: False

    async def complete(self, *, system: str, user: str, max_tokens: int = 600,
                       json_object: bool = True) -> str:
        inicio = min(i for i in (user.find("["), user.find("{")) if i >= 0)
        datos = json.loads(user[inicio:])
        ids = [d["id"] for d in (datos if isinstance(datos, list) else [datos])]
        self.preguntado.append(ids)
        if self.cae(len(self.preguntado)):
            raise ProviderError("404")
        return json.dumps(
            {
                "veredictos": [
                    {"id": i, "tipo_pagina": "convocatoria_abierta",
                     "elegible_entidades_sin_animo_lucro": True, "territorio_aplica": True,
                     "plazo_vigente": True, "encaje_perfil": self.encaje.get(i, 0.1)}
                    for i in ids
                ]
            }
        )


@dataclass
class Correo:
    asunto: str
    texto: str


@dataclass
class Escena:
    settings: Settings
    modelo: Modelo
    correos: list[Correo] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)
    descubierto: list[Opportunity] = field(default_factory=list)
    bases: str = ""

    async def noche(self, *nuevas: Opportunity, **kwargs):
        self.descubierto = list(nuevas)
        return await orchestrator.run_once(self.settings, **kwargs)

    async def origen(self, fp: str) -> str | None:
        """Quién firma el veredicto guardado, si lo hay."""
        opp = await OpportunityRepo(self.settings.db_path).get_by_fingerprint(fp)
        assert opp is not None and opp.id is not None
        verdict = await GateVerdictRepo(self.settings.db_path).get(opp.id)
        return verdict.origen if verdict else None


@pytest.fixture
async def escena(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Escena:
    settings = Settings(
        db_path=tmp_path / "test.db", smtp_user="yo@example.org", smtp_password="x",
        notify_to="ella@example.org", ntfy_topic="",
    )
    await init_db(settings.db_path)
    e = Escena(settings, Modelo())
    discovery_tracker().reset()

    class Crawler:
        name = "falso"

        async def discover(self) -> list[Opportunity]:
            return e.descubierto

    async def rastreadores(*_, **__) -> list[Crawler]:
        return [Crawler()]

    async def registro(opps: list[Opportunity], **_) -> int:
        for opp in opps:
            if opp.source == "bdns":
                opp.registry = {"elegible_determinista": True}
        return len(opps)

    async def documentos(*_, **__) -> list[tuple[str, str]]:
        return [(e.bases, "https://example.org/bases.pdf")] if e.bases else []

    async def aviso(_: Settings, job: str, error: str) -> None:
        e.avisos.append(f"{job}: {error}")

    def enviar(_: SMTPNotifier, msg) -> SendResult:
        e.correos.append(
            Correo(
                str(make_header(decode_header(msg["Subject"]))),
                msg.get_payload()[0].get_payload(decode=True).decode("utf-8"),
            )
        )
        return SendResult(success=True)

    monkeypatch.setattr(orchestrator, "_select_crawlers", rastreadores)
    monkeypatch.setattr(orchestrator, "refresh_registries", registro)
    monkeypatch.setattr(refresh, "refresh_registries", registro)
    monkeypatch.setattr(
        orchestrator, "build_gate_cascade", lambda _: CascadeEnricher([e.modelo])  # type: ignore[list-item]
    )
    for fase in ("evaluate", "escalate_ambiguous"):
        sin_pausas = partial(getattr(orchestrator, fase), min_interval_seconds=0)
        monkeypatch.setattr(orchestrator, fase, sin_pausas)
    monkeypatch.setattr(resolver, "_document_text", documentos)
    monkeypatch.setattr(SMTPNotifier, "_send", enviar)
    monkeypatch.setattr(jobs, "_notify_job_failure", aviso)
    return e


def _caido(_: int) -> bool:
    return True


def _sano(_: int) -> bool:
    return False


class TestDeNoche:
    async def test_lo_de_bdns_sale_marcado_y_no_se_guarda_su_veredicto(
        self, escena: Escena
    ) -> None:
        escena.modelo.cae = _caido
        result = await escena.noche(_opp("de-bdns", "bdns"), _opp("del-docm"))

        assert result.gate_unavailable
        [correo] = escena.correos
        assert "2 convocatoria(s) quedan sin evaluar" in correo.texto
        assert "a las 07:00" in correo.texto
        assert "discapacidad de-bdns" in correo.texto
        assert "sin evaluación LLM)" in correo.texto
        assert "discapacidad del-docm" not in correo.texto
        assert await escena.origen("de-bdns") is None
        assert await escena.origen("del-docm") is None

    async def test_si_solo_falla_la_segunda_revision_no_hay_aviso(
        self, escena: Escena
    ) -> None:
        """Pasó 5 noches de 16: todo evaluado, y el correo decía que no."""
        escena.modelo.encaje = {"dudosa": 0.45}
        escena.modelo.cae = lambda n: n > 1
        result = await escena.noche(_opp("dudosa"))

        assert len(escena.modelo.preguntado) == 2, "tiene que haber segunda revisión"
        assert not result.gate_unavailable
        assert "no disponible" not in escena.correos[0].texto
        assert await escena.origen("dudosa") == "llm"

    async def test_dos_noches_caidas_seguidas_lo_de_bdns_sigue_saliendo(
        self, escena: Escena
    ) -> None:
        """Como ya no se guarda, la segunda noche desaparecería del correo."""
        escena.modelo.cae = _caido
        await escena.noche(_opp("de-bdns", "bdns"))
        await escena.noche()

        assert "discapacidad de-bdns" in escena.correos[1].texto

    @pytest.mark.parametrize("opciones", [{"only_source": "docm"}, {"dry_run": True}])
    async def test_un_run_parcial_no_repesca(self, escena: Escena, opciones: dict) -> None:
        escena.modelo.cae = _caido
        await escena.noche(_opp("pendiente"))
        escena.modelo.preguntado.clear()
        await escena.noche(_opp("nueva"), **opciones)

        assert escena.modelo.preguntado == [["nueva"]]


class TestALasSiete:
    async def test_se_guarda_todo_y_llega_solo_lo_que_encaja(self, escena: Escena) -> None:
        escena.modelo.cae = _caido
        await escena.noche(_opp("de-bdns", "bdns"), _opp("del-docm"))
        escena.modelo.cae = _sano
        escena.modelo.encaje = {"del-docm": 0.9}
        cierre = HOY + timedelta(days=30)
        escena.bases = (
            "Bases de la convocatoria de ayudas a entidades sociales. " * 5
            + f"El plazo de presentación de solicitudes finaliza el {cierre:%d/%m/%Y}."
        )
        await jobs.pending_retry(escena.settings)

        _, segundo = escena.correos
        assert segundo.asunto.endswith("· repaso de la mañana")
        assert "Ya se han revisado 2" in segundo.texto
        assert "discapacidad del-docm" in segundo.texto
        assert "discapacidad de-bdns" not in segundo.texto
        assert "no disponible" not in segundo.texto
        assert await escena.origen("de-bdns") == "llm"
        assert await escena.origen("del-docm") == "llm"
        assert escena.avisos == []

        # Y con fecha: lo repescado pasa también por la fase de plazos.
        guardada = await OpportunityRepo(escena.settings.db_path).get_by_fingerprint("del-docm")
        assert guardada is not None and guardada.deadline == cierre

    async def test_lo_de_bdns_que_encaja_se_repite_ya_confirmado(
        self, escena: Escena
    ) -> None:
        escena.modelo.cae = _caido
        await escena.noche(_opp("de-bdns", "bdns"))
        escena.modelo.cae = _sano
        escena.modelo.encaje = {"de-bdns": 0.9}
        await jobs.pending_retry(escena.settings)

        assert "discapacidad de-bdns" in escena.correos[1].texto
        assert "sin evaluación LLM)" not in escena.correos[1].texto

    async def test_si_nada_encaja_no_hay_segundo_correo(self, escena: Escena) -> None:
        escena.modelo.cae = _caido
        await escena.noche(_opp("de-bdns", "bdns"))
        escena.modelo.cae = _sano
        await jobs.pending_retry(escena.settings)

        assert len(escena.correos) == 1
        assert await escena.origen("de-bdns") == "llm"

    async def test_sin_pendientes_no_gasta_peticiones(self, escena: Escena) -> None:
        await escena.noche(_opp("evaluada"))
        escena.modelo.preguntado.clear()
        await jobs.pending_retry(escena.settings)

        assert escena.modelo.preguntado == []
        assert escena.avisos == []

    async def test_si_sigue_caido_avisa_y_vuelve_a_la_cola_esa_noche(
        self, escena: Escena
    ) -> None:
        escena.modelo.cae = _caido
        await escena.noche(_opp("del-docm"))
        antes = len(escena.correos)
        await jobs.pending_retry(escena.settings)

        assert len(escena.correos) == antes
        assert escena.avisos == [
            "pending_retry: gate LLM no disponible: siguen 1 sin evaluar, "
            "vuelven a la cola esta noche"
        ]

        escena.modelo.cae = _sano
        escena.modelo.encaje = {"del-docm": 0.9}
        escena.modelo.preguntado.clear()
        await escena.noche(_opp("nueva"))

        assert escena.modelo.preguntado == [["nueva", "del-docm"]], "lo nuevo, primero"
        assert escena.correos[-1].texto.count("discapacidad del-docm") == 1
        assert await escena.origen("del-docm") == "llm"

    async def test_no_toca_lo_dado_de_alta_a_mano_lo_decidido_ni_lo_cerrado(
        self, escena: Escena
    ) -> None:
        repo = OpportunityRepo(escena.settings.db_path)
        for opp in (
            _opp("a-mano", entry_origin="humano"),
            _opp("descartada", triaging_status="discarded"),
            _opp("cerrada", deadline=HOY - timedelta(days=60), deadline_origin="registro"),
            _opp("pendiente"),
        ):
            await repo.upsert(opp)
        await jobs.pending_retry(escena.settings)

        assert escena.modelo.preguntado == [["pendiente"]]


class TestElTurno:
    async def test_no_arranca_con_una_busqueda_en_marcha(self, escena: Escena) -> None:
        await OpportunityRepo(escena.settings.db_path).upsert(_opp("pendiente"))
        assert discovery_tracker().try_claim("manual")
        await jobs.pending_retry(escena.settings)

        assert escena.modelo.preguntado == []
        assert discovery_tracker().snapshot().running, "el turno sigue siendo de la otra"

    async def test_el_panel_conserva_el_resultado_de_la_noche(self, escena: Escena) -> None:
        tracker = discovery_tracker()
        tracker.try_claim("scheduled")
        tracker.finish_ok(discovered=60, new_in_db=3, notifiable=3)
        antes = tracker.snapshot()
        await OpportunityRepo(escena.settings.db_path).upsert(_opp("pendiente"))
        await jobs.pending_retry(escena.settings)

        assert escena.modelo.preguntado == [["pendiente"]]
        assert tracker.snapshot() == antes
