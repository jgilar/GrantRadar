"""El plazo de punta a punta: crawl → gate → persistencia → correo.

Reproduce las tres familias del problema real en una sola pasada:

1. Una BDNS con `fechaFinSolicitud` → plazo registral, como siempre.
2. Una que cuenta el plazo desde el DOCM → sin fecha en el registro, pero
   derivable del texto. Es la familia que dejaba 24 de 28 avisos sin plazo.
3. Una sin ninguna pista → se notifica igual, en su bloque «sin confirmar».

Lo que este test protege por encima de todo es que **ninguna desaparece**.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import respx

from grant_radar.config.settings import Settings
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline import resolver
from grant_radar.gate.schema import GateVerdict
from grant_radar.notifier.ordering import group_opportunities, subject_for
from grant_radar.notifier.smtp import opportunity_to_dict
from grant_radar.notifier.templates import (
    render_new_opportunities_html,
    render_new_opportunities_text,
)
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import OpportunityRepo

TODAY = date(2026, 8, 11)

TEXTO_DOCM = """DOCM Núm. 152 - 10 de agosto de 2026

Resolución de 05/08/2026, de la Fundación Asistencial de Castilla-La Mancha,
por la que se convocan ayudas para inversión en recursos de atención
social.

Artículo 8. Plazo de presentación de solicitudes.
El plazo de presentación de solicitudes será de quince días hábiles a contar
desde el día siguiente al de la publicación del extracto de esta resolución en
el Diario Oficial de Castilla-La Mancha.
"""


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    db = tmp_path / "pipeline.db"
    await init_db(db)
    return Settings(
        db_path=db,
        api_token="",
        smtp_user="",
        notify_to="",
        convocatorias_dir=tmp_path / "convocatorias",
        log_file=tmp_path / "test.log",
    )


def _opp(fingerprint: str, **kwargs: object) -> Opportunity:
    base: dict[str, object] = {
        "fingerprint": fingerprint,
        "source": "bdns",
        "url": f"https://www.infosubvenciones.es/bdnstrans/GE/es/convocatoria/{fingerprint}",
        "title": f"Convocatoria {fingerprint}",
        "detected_at": datetime(2026, 8, 11, tzinfo=UTC),
    }
    base.update(kwargs)
    return Opportunity(**base)  # type: ignore[arg-type]


def _verdict(fingerprint: str, encaje: float = 0.7) -> GateVerdict:
    return GateVerdict(
        item_id=fingerprint,
        tipo_pagina="convocatoria_abierta",
        elegible_entidades_sin_animo_lucro=True,
        territorio_aplica=True,
        plazo_vigente=True,
        encaje_perfil=encaje,
        titulo_limpio=f"Convocatoria {fingerprint}",
        deadline_iso=None,
        resumen_1_linea="Ayudas a entidades sin ánimo de lucro",
    )


@respx.mock
async def test_las_tres_familias_llegan_al_correo(settings: Settings) -> None:
    # La que no trae pistas intenta bajarse su convocatoria para leerla. Aquí el
    # registro contesta que no existe: el resultado es el mismo que con la ficha
    # real, que no dice nada, y el test no depende de que el registro responda.
    registro = respx.route(host="www.infosubvenciones.es").mock(
        return_value=httpx.Response(404)
    )
    repo = OpportunityRepo(settings.db_path)

    registral = _opp(
        "registral",
        registry={"fecha_fin": "2026-08-13"},
        deadline=date(2026, 8, 13),
        deadline_origin="registro",
        deadline_confidence=1.0,
    )
    # La del DOCM: el registro no da fecha de fin, pero sí la de recepción, que
    # es la base desde la que cuenta el plazo relativo del articulado.
    derivable = _opp(
        "derivable",
        registry={"fecha_recepcion": "2026-08-10"},
        raw_text=TEXTO_DOCM,
    )
    sin_pistas = _opp("sin_pistas", source="tavily:x", raw_text="Nada útil aquí.")

    opportunities = [registral, derivable, sin_pistas]
    verdicts = {o.fingerprint: _verdict(o.fingerprint) for o in opportunities}

    # Fase 2.5: resolución gratuita, antes del gate.
    for opp in opportunities:
        resolver.apply(opp, resolver.resolve_offline(opp, today=TODAY))

    for opp in opportunities:
        opp.id, _ = await repo.upsert(opp)

    # Fase 4.5: resolución completa sobre lo que va al correo. Sin cascada: el
    # respaldo LLM no debe hacer falta para el caso derivable.
    resolved, stats = await resolver.resolve_deadlines(
        opportunities, settings=settings, verdicts=verdicts, today=TODAY, cascade=None
    )
    for opp in opportunities:
        outcome = resolved[opp.fingerprint]
        if resolver.apply(opp, outcome) and opp.id is not None:
            await repo.update_deadline(opp.id, resolved=outcome)

    # --- Las tres siguen ahí, con procedencias distintas -------------------
    assert stats.total == 3
    assert len(resolved) == 3

    assert registral.deadline == date(2026, 8, 13)
    assert registral.deadline_origin == "registro"

    # 15 hábiles con la recepción del 10-ago como ancla: el día 1 es el 11.
    assert derivable.deadline == date(2026, 8, 31)
    assert derivable.deadline_origin == "derivado"
    assert "quince días hábiles" in (derivable.deadline_evidence or "")

    assert sin_pistas.deadline is None
    assert sin_pistas.deadline_origin == "desconocido"
    assert registro.called  # se intentó leer el documento antes de rendirse

    # --- Y el panel ve lo mismo que el correo ------------------------------
    for opp in opportunities:
        stored = await repo.get_by_fingerprint(opp.fingerprint)
        assert stored is not None
        assert stored.deadline == opp.deadline
        assert stored.deadline_origin == opp.deadline_origin

    # --- El correo: tres bloques, la urgente arriba ------------------------
    dicts = [
        opportunity_to_dict(o, verdicts[o.fingerprint], today=TODAY)
        for o in opportunities
    ]
    groups = group_opportunities(dicts, today=TODAY)
    assert groups.total == 3
    assert [o["title"] for o in groups.con_plazo] == [
        "Convocatoria registral",
        "Convocatoria derivable",
    ]
    assert len(groups.sin_plazo) == 1
    assert not groups.vencidas

    # La registral vence en 2 días: el asunto tiene que decirlo.
    assert "⏰" in subject_for(groups)

    html = render_new_opportunities_html(dicts, today=TODAY)
    text = render_new_opportunities_text(dicts, today=TODAY)
    for cuerpo in (html, text):
        for opp in opportunities:
            assert f"Convocatoria {opp.fingerprint}" in cuerpo
    assert "Plazo sin confirmar" in html
    assert "Estimada a partir del plazo publicado" in html


async def test_una_vencida_va_a_su_bloque_y_no_desaparece(
    settings: Settings,
) -> None:
    """El plazo deducido puede fallar, así que las vencidas se siguen listando
    — abajo y marcadas, pero listadas."""
    repo = OpportunityRepo(settings.db_path)
    vencida = _opp(
        "vencida",
        raw_text="Las solicitudes se presentarán hasta el 1 de julio de 2026.",
    )
    resolver.apply(vencida, resolver.resolve_offline(vencida, today=TODAY))
    vencida.id, _ = await repo.upsert(vencida)

    assert vencida.deadline == date(2026, 7, 1)
    assert vencida.deadline_origin == "texto"

    dicts = [opportunity_to_dict(vencida, _verdict("vencida"), today=TODAY)]
    groups = group_opportunities(dicts, today=TODAY)
    assert len(groups.vencidas) == 1
    assert groups.total == 1
    assert "Convocatoria vencida" in render_new_opportunities_html(dicts, today=TODAY)


async def test_el_gate_no_ve_los_plazos_deducidos(settings: Settings) -> None:
    """Un plazo que hemos calculado no puede hacer que el gate cierre una
    convocatoria: la regla del prompt es que sin plazo se asume vigente."""
    from grant_radar.gate.batch import item_from_opportunity

    derivable = _opp(
        "derivable",
        registry={"fecha_recepcion": "2026-08-10"},
        raw_text=TEXTO_DOCM,
    )
    resolver.apply(derivable, resolver.resolve_offline(derivable, today=TODAY))
    assert derivable.deadline is not None
    assert item_from_opportunity(derivable).plazo is None


class _FakeCrawler:
    """Crawler sin red: devuelve lo que se le da."""

    name = "bdns"

    def __init__(self, opportunities: list[Opportunity]) -> None:
        self._opportunities = opportunities

    async def discover(self) -> list[Opportunity]:
        return list(self._opportunities)


async def test_run_once_cablea_las_dos_fases(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """El orquestador completo, sin red ni modelo.

    Cubre el cableado que ningún test tocaba: la fase 2.5 antes del gate, la 4.5
    después de persistir, y que el plazo resuelto acaba en la BD.
    """
    from grant_radar import orchestrator

    # `elegible_determinista` es lo que hace notificable un veredicto sin gate
    # (ver `orchestrator._deterministic_verdict`); sin él nada llega al correo
    # y la fase 4.5 no tendría sobre qué correr.
    registral = _opp(
        "registral",
        registry={"fecha_fin": "2026-09-15", "elegible_determinista": True},
        deadline=date(2026, 9, 15),
        deadline_origin="registro",
        deadline_confidence=1.0,
        raw_text="Ayudas a entidades sociales sin ánimo de lucro de Castilla-La Mancha",
    )
    del_texto = _opp(
        "del_texto",
        registry={"codigo_bdns": "1", "elegible_determinista": True},
        raw_text=(
            "Ayudas a entidades sociales. Las solicitudes podrán presentarse "
            "hasta el 20 de octubre de 2026, inclusive."
        ),
    )
    sin_nada = _opp(
        "sin_nada",
        registry={"codigo_bdns": "2", "elegible_determinista": True},
        raw_text="Ayudas a entidades sociales sin más detalle.",
    )

    async def _fake_select(*args: object, **kwargs: object) -> list[object]:
        return [_FakeCrawler([registral, del_texto, sin_nada])]

    descargas: list[str] = []

    async def _no_network(opp: Opportunity, **kwargs: object) -> tuple[str, None]:
        descargas.append(opp.fingerprint)
        return "", None

    monkeypatch.setattr(orchestrator, "_select_crawlers", _fake_select)
    monkeypatch.setattr(resolver, "_document_text", _no_network)

    # Sin gate: los veredictos deterministas de BDNS bastan para notificar, y
    # así la fase 4.5 corre sin cascada de modelos.
    settings_sin_gate = settings.model_copy(update={"gate_enabled": False})
    result = await orchestrator.run_once(
        settings_sin_gate, persist=True, notify=False, dry_run=False
    )

    assert result.discovered == 3

    repo = OpportunityRepo(settings.db_path)
    almacenadas = {
        fp: await repo.get_by_fingerprint(fp)
        for fp in ("registral", "del_texto", "sin_nada")
    }
    assert all(o is not None for o in almacenadas.values())

    # La fase 2.5 resolvió la del texto ANTES del gate, sin tocar la red.
    assert almacenadas["registral"].deadline == date(2026, 9, 15)      # type: ignore[union-attr]
    assert almacenadas["registral"].deadline_origin == "registro"      # type: ignore[union-attr]
    assert almacenadas["del_texto"].deadline == date(2026, 10, 20)     # type: ignore[union-attr]
    assert almacenadas["del_texto"].deadline_origin == "texto"         # type: ignore[union-attr]
    assert almacenadas["sin_nada"].deadline is None                    # type: ignore[union-attr]

    # Solo la que no tenía ninguna pista llegó a intentar bajarse el documento:
    # las otras dos cortaron la escalera antes.
    assert descargas == ["sin_nada"]

    # Y la que se quedó sin fecha sigue contada, no descartada.
    assert result.deadlines_resolved + result.deadlines_unknown == result.notifiable
