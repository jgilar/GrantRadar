"""Un suelo rebasado NO sale de «abiertas», y una fecha firme sigue cerrando.

Reproduce el caso de producción del 17/08/2026: 16 convocatorias retiradas del
correo por una fecha que no era su cierre sino un límite inferior, las 16
todavía en `pending`. Cuatro de ellas (opps 56, 58, 63 y 64) habían «cerrado» el
10 y el 11 de agosto contando desde altas en BDNS del 20 y el 21 de julio.

Los dos lados se prueban juntos a propósito. Que las 16 vuelvan no vale de nada
si el arreglo también revive lo que sí cerró: la opp 54 cerró el 18/08/2026
contando desde la publicación REAL en el DOCM del 28/07 —que consta en nuestro
propio archivo del sumario—, y esa tiene que seguir cerrando el 18.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from grant_radar.config.settings import Settings, load_ong_profile
from grant_radar.crawler.base import Opportunity
from grant_radar.deadline.model import MARGEN_SUELO_DIAS
from grant_radar.gate.schema import GateVerdict
from grant_radar.notifier.open_set import collect_open_undecided
from grant_radar.notifier.ordering import group_open
from grant_radar.storage.db import init_db
from grant_radar.storage.repos import GateVerdictRepo, OpportunityRepo

TODAY = date(2026, 8, 17)

# Todo lo que se siembra aquí es de BDNS, que salta las cuatro reglas del
# pre-filtro: el perfil no decide nada en estos casos, pero la sección lo pide
# porque para el resto de fuentes sí reevalúa con él la regla 4.
PERFIL = load_ong_profile()


@pytest.fixture
async def settings(tmp_path: Path) -> Settings:
    db = tmp_path / "test.db"
    await init_db(db)
    return Settings(
        smtp_user="",
        notify_to="",
        api_token="",
        db_path=db,
        corpus_dir=tmp_path / "corpus",
        starter_dir=tmp_path / "starters",
        log_file=tmp_path / "test.log",
    )


def _verdict(item_id: str) -> GateVerdict:
    return GateVerdict(
        item_id=item_id,
        tipo_pagina="convocatoria_abierta",
        elegible_entidades_sin_animo_lucro=True,
        territorio_aplica=True,
        # Una foto del día en que se evaluó, y por eso da igual lo que diga:
        # la vigencia la recalcula la consulta contra `opportunities.deadline`.
        plazo_vigente=False,
        encaje_perfil=0.8,
        titulo_limpio="",
        deadline_iso=None,
        resumen_1_linea="Resumen de prueba",
    )


async def _seed(
    settings: Settings,
    *,
    fingerprint: str,
    title: str,
    deadline: date,
    base_estimada: bool,
    origen: str = "registro_texto",
) -> int:
    repo = OpportunityRepo(settings.db_path)
    opp_id, _ = await repo.upsert(
        Opportunity(
            fingerprint=fingerprint,
            source="bdns",
            url=f"https://example.test/{fingerprint}",
            title=title,
            deadline=deadline,
            deadline_origin=origen,  # type: ignore[arg-type]
            deadline_confidence=0.45 if base_estimada else 0.75,
            deadline_base_estimada=base_estimada,
            detected_at=datetime.now(UTC) - timedelta(days=20),
            matches_ong_profile=True,
        )
    )
    await GateVerdictRepo(settings.db_path).upsert(opp_id, _verdict(fingerprint))
    return opp_id


async def _titulos(settings: Settings) -> list[str]:
    items = await collect_open_undecided(settings.db_path, today=TODAY, profile=PERFIL)
    return [i["title"] for i in items]


class TestUnSueloNoCierra:
    async def test_las_cuatro_recientes_vuelven_a_abiertas(
        self, settings: Settings
    ) -> None:
        """Opps 56, 58, 63 y 64: fechas del 10 y el 11 de agosto, hoy es 17.

        Con la fecha tratada como cierre, las cuatro estaban fuera del correo.
        Con la fecha tratada por lo que es —un suelo contado desde el alta en
        BDNS— las cuatro siguen sobre la mesa.
        """
        for fp, titulo, cierre in (
            ("opp-56", "Actividades festivas — comisiones", date(2026, 8, 11)),
            ("opp-58", "Actividades festivas — festejos", date(2026, 8, 11)),
            ("opp-63", "Deportistas destacados", date(2026, 8, 10)),
            ("opp-64", "Explotaciones agrarias", date(2026, 8, 10)),
        ):
            await _seed(
                settings,
                fingerprint=fp,
                title=titulo,
                deadline=cierre,
                base_estimada=True,
            )

        assert sorted(await _titulos(settings)) == [
            "Actividades festivas — comisiones",
            "Actividades festivas — festejos",
            "Deportistas destacados",
            "Explotaciones agrarias",
        ]

    async def test_la_54_con_ancla_firme_sigue_cerrando(
        self, settings: Settings
    ) -> None:
        """El otro lado del arreglo, y el que puede romperlo todo.

        La opp 54 cuenta quince días hábiles desde la publicación en el DOCM del
        28/07/2026, que consta en el archivo del sumario: es un ancla FIRME. Su
        cierre es el 18/08 y el 19 tiene que estar fuera, igual que antes. Si
        esto pasa a quedarse abierto, el arreglo ha dejado de cerrar nada.
        """
        await _seed(
            settings,
            fingerprint="opp-54",
            title="Adquisición de bienes",
            deadline=date(2026, 8, 18),
            base_estimada=False,
        )
        assert await _titulos(settings) == ["Adquisición de bienes"]

        items = await collect_open_undecided(
            settings.db_path, today=date(2026, 8, 19), profile=PERFIL
        )
        assert items == []

    async def test_una_firme_vencida_sigue_cerrada(self, settings: Settings) -> None:
        """Ninguna con ancla firme cambia de estado. Es el criterio de aceptación."""
        await _seed(
            settings,
            fingerprint="firme-vencida",
            title="Cerró de verdad",
            deadline=date(2026, 8, 11),
            base_estimada=False,
        )
        assert await _titulos(settings) == []


class TestElSueloNoAguantaParaSiempre:
    async def test_el_ultimo_dia_del_margen_todavia_sale(
        self, settings: Settings
    ) -> None:
        suelo = TODAY - timedelta(days=MARGEN_SUELO_DIAS)
        await _seed(
            settings,
            fingerprint="al-limite",
            title="Justo en el margen",
            deadline=suelo,
            base_estimada=True,
        )
        assert await _titulos(settings) == ["Justo en el margen"]

    async def test_pasado_el_margen_se_retira(self, settings: Settings) -> None:
        """Si un suelo mantuviera algo abierto para siempre, la lista de
        abiertas dejaría de significar nada y volveríamos al ruido de fondo."""
        suelo = TODAY - timedelta(days=MARGEN_SUELO_DIAS + 1)
        await _seed(
            settings,
            fingerprint="pasado-de-margen",
            title="Ya no",
            deadline=suelo,
            base_estimada=True,
        )
        assert await _titulos(settings) == []


class TestComoSePresenta:
    async def test_se_dice_con_esas_palabras(self, settings: Settings) -> None:
        """«Cierra a partir del X, sin confirmar». No «cierra el X», que es falso,
        ni «vencida el X», que lo es más."""
        await _seed(
            settings,
            fingerprint="opp-56",
            title="Actividades festivas",
            deadline=date(2026, 8, 11),
            base_estimada=True,
        )
        items = await collect_open_undecided(settings.db_path, today=TODAY, profile=PERFIL)
        assert len(items) == 1
        item = items[0]

        assert item["deadline_es_suelo"] is True
        assert item["urgency_label"] == (
            "⚪ Cierra a partir del 11/08/2026 — sin confirmar"
        )
        assert "a partir del 2026-08-11, sin confirmar" in item["meta_line"]

    async def test_no_se_inventa_fecha_nueva(self, settings: Settings) -> None:
        """El criterio de aceptación: salen marcadas como suelo, con SU fecha.

        El margen decide cuánto tiempo se siguen enseñando, no qué fecha se
        enseña. Inventarles un cierre a 28 días vista sería cambiar una fecha
        falsa por otra.
        """
        await _seed(
            settings,
            fingerprint="opp-63",
            title="Deportistas destacados",
            deadline=date(2026, 8, 10),
            base_estimada=True,
        )
        item = (await collect_open_undecided(settings.db_path, today=TODAY, profile=PERFIL))[0]
        assert item["deadline"] == "2026-08-10"

    async def test_va_a_su_bloque_y_no_al_de_vencidas(
        self, settings: Settings
    ) -> None:
        await _seed(
            settings,
            fingerprint="opp-56",
            title="Puede que siga abierta",
            deadline=date(2026, 8, 11),
            base_estimada=True,
        )
        await _seed(
            settings,
            fingerprint="viva",
            title="Cierra el mes que viene",
            deadline=date(2026, 9, 30),
            base_estimada=False,
        )
        items = await collect_open_undecided(settings.db_path, today=TODAY, profile=PERFIL)
        groups = group_open(items, today=TODAY)

        assert [o["title"] for o in groups.suelo_rebasado] == [
            "Puede que siga abierta"
        ]
        assert [o["title"] for o in groups.holgadas] == ["Cierra el mes que viene"]
        assert groups.total == 2
