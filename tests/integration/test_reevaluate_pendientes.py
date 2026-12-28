"""`reevaluate --solo-pendientes`: recuperar lo que se quedó sin modelo.

Con el gate caído, lo de BDNS se guarda con un veredicto `determinista` y lo
demás sin ninguno, y nada de eso se vuelve a mirar: el rastreador salta lo ya
visto. Este comando es la vía de vuelta, y lo que se fija aquí es a quién NO
toca: lo que ya juzgó un modelo, lo que dio de alta una persona, lo decidido y
lo cerrado.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from grant_radar import cli
from grant_radar.config.settings import Settings
from grant_radar.crawler import bdns
from grant_radar.crawler.base import Opportunity
from grant_radar.enrichment.cascade import CascadeEnricher
from grant_radar.gate import cascade_builder
from grant_radar.gate.schema import GateVerdict
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo

HOY = datetime.now(UTC).date()
BENEFICIARIOS = "PERSONAS JURÍDICAS QUE NO DESARROLLAN ACTIVIDAD ECONÓMICA"


class Modelo:
    """Anota lo que se le pregunta y dice que nada encaja."""

    name, model = "stub", "modelo-nuevo"

    def __init__(self) -> None:
        self.preguntado: list[dict] = []

    async def complete(self, *, system: str, user: str, max_tokens: int = 600,
                       json_object: bool = True) -> str:
        datos = json.loads(user[user.index("[") :])
        self.preguntado.extend(datos)
        return json.dumps(
            {
                "veredictos": [
                    {"id": d["id"], "tipo_pagina": "convocatoria_abierta",
                     "elegible_entidades_sin_animo_lucro": True, "territorio_aplica": True,
                     "plazo_vigente": True, "encaje_perfil": 0.1}
                    for d in datos
                ]
            }
        )


def _veredicto(origen: str) -> GateVerdict:
    return GateVerdict(
        item_id="x", tipo_pagina="convocatoria_abierta",
        elegible_entidades_sin_animo_lucro=True, territorio_aplica=True,
        plazo_vigente=True, encaje_perfil=1.0, titulo_limpio="", deadline_iso=None,
        resumen_1_linea="", origen=origen,  # type: ignore[arg-type]
        modelo=None if origen == "determinista" else "modelo-viejo",
    )


@pytest.fixture
async def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "test.db"
    await init_db(db)
    ids: dict[str, int] = {}

    async def alta(fp: str, *, origen: str | None = None, plazo: date = HOY + timedelta(days=20),
                   source: str = "bdns", humano: bool = False, estado: str = "pending") -> None:
        ids[fp], _ = await OpportunityRepo(db).upsert(
            Opportunity(
                fingerprint=fp, source=source, url=f"https://www.infosubvenciones.es/{fp}",
                title=f"Subvenciones para la inclusión social y la discapacidad {fp}",
                deadline=plazo, deadline_origin="registro", detected_at=datetime.now(UTC),
                entry_origin="humano" if humano else "crawler", triaging_status=estado,
            )
        )
        if origen:
            await GateVerdictRepo(db).upsert(ids[fp], _veredicto(origen))

    await alta("determinista", origen="determinista")
    await alta("sin-veredicto", source="docm")
    await alta("de-un-modelo", origen="llm")
    await alta("a-mano", humano=True)
    await alta("a-mano-determinista", origen="determinista", humano=True)
    await alta("descartada", origen="determinista", estado="discarded")
    await alta("cerrada", origen="determinista", plazo=HOY - timedelta(days=60))

    modelo, refrescadas = Modelo(), []

    async def registro(opps: list[Opportunity], **_) -> int:
        assert modelo.preguntado == [], "el registro va antes que el modelo"
        for opp in opps:
            refrescadas.append(opp.fingerprint)
            opp.registry = {"tipos_beneficiarios": [BENEFICIARIOS]}
        return len(opps)

    monkeypatch.setattr(cli, "get_settings", lambda: Settings(db_path=db))
    monkeypatch.setattr(bdns, "refresh_registries", registro)
    monkeypatch.setattr(
        cascade_builder, "build_gate_cascade", lambda _: CascadeEnricher([modelo])
    )

    async def veredictos() -> dict[str, GateVerdict | None]:
        return {fp: await GateVerdictRepo(db).get(i) for fp, i in ids.items()}

    return modelo, refrescadas, veredictos


async def _reevalua(*, store: bool) -> None:
    await cli._reevaluate(
        limit=500, render_email=None, render_before=None, store=store,
        escalate=True, solo_pendientes=True,
    )


async def test_solo_pregunta_por_lo_que_no_ha_visto_un_modelo(base) -> None:
    modelo, refrescadas, _ = base
    await _reevalua(store=False)

    assert {d["id"] for d in modelo.preguntado} == {"determinista", "sin-veredicto"}
    assert set(refrescadas) == {"determinista", "sin-veredicto"}
    assert all(d["tipos_beneficiarios"] == [BENEFICIARIOS] for d in modelo.preguntado)


async def test_guarda_el_veredicto_nuevo_y_respeta_los_demas(base) -> None:
    _, _, veredictos = base
    antes = await veredictos()
    await _reevalua(store=True)
    ahora = await veredictos()

    for fp in ("determinista", "sin-veredicto"):
        assert (ahora[fp].origen, ahora[fp].modelo) == ("llm", "modelo-nuevo")
    intactas = set(antes) - {"determinista", "sin-veredicto"}
    assert {fp: ahora[fp] for fp in intactas} == {fp: antes[fp] for fp in intactas}


async def test_sin_store_no_escribe_nada_y_dice_que_pasaria(
    base, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, veredictos = base
    antes = await veredictos()
    await _reevalua(store=False)

    assert await veredictos() == antes
    salida = capsys.readouterr().out
    assert "1 sin veredicto y 1 con el determinista" in " ".join(salida.split())
    assert "fuera (encaje) · antes: determinista" in salida
